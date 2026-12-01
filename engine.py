import warnings
import numpy as np
import pandas as pd
from xgboost import XGBRegressor

warnings.filterwarnings("ignore")


class InventoryBatchPredictor:
    """
    Forecasts next-month demand and calculates recommended replenishment quantities
    using historical order records, lag/calendar features, adaptive XGBRegressor
    depth for multi-year series, category/overall fallbacks, and safety-stock math.
    """

    def __init__(
        self,
        df_raw,
        lead_time_weeks=4,
        target_service_level=1.65,
        min_safety_stock=5.0,
        default_std=5.0,
        allow_negative_quantities=False,
        min_history_months=4,
        category_col="productMake",
        max_tree_depth=4,
    ):
        # Validate scalar parameters upfront
        for name, val in [
            ("lead_time_weeks", lead_time_weeks),
            ("target_service_level", target_service_level),
            ("min_safety_stock", min_safety_stock),
            ("default_std", default_std),
        ]:
            if val is None or isinstance(val, bool) or not np.isfinite(val) or val < 0:
                raise ValueError(f"{name} must be a non-negative finite number.")

        if (
            min_history_months is None
            or isinstance(min_history_months, bool)
            or not isinstance(min_history_months, (int, np.integer))
            or min_history_months < 1
        ):
            raise ValueError("min_history_months must be an integer >= 1.")

        if (
            max_tree_depth is None
            or isinstance(max_tree_depth, bool)
            or not isinstance(max_tree_depth, (int, np.integer))
            or max_tree_depth < 1
        ):
            raise ValueError("max_tree_depth must be an integer >= 1.")

        self.lead_time_weeks = float(lead_time_weeks)
        self.target_service_level = float(target_service_level)
        self.min_safety_stock = float(min_safety_stock)
        self.default_std = float(default_std)
        self.allow_negative_quantities = bool(allow_negative_quantities)
        self.min_history_months = int(min_history_months)
        self.category_col = str(category_col) if category_col else "productMake"
        self.max_tree_depth = int(max_tree_depth)
        self.lead_time_fraction = self.lead_time_weeks / 4.0

        base_cols = ["orderDate", "quantity", "productId", "productCode", "productMake"]
        if self.category_col not in base_cols:
            base_cols.append(self.category_col)

        if df_raw is None or not isinstance(df_raw, pd.DataFrame) or df_raw.empty:
            self.df_clean = pd.DataFrame(columns=base_cols)
            self.overall_monthly_mean = 0.0
            self.category_monthly_means = {}
            return

        required_cols = {"orderDate", "quantity", "productId", "productCode", self.category_col}
        missing = required_cols - set(df_raw.columns)
        if missing:
            raise ValueError(f"Missing required columns in df_raw: {sorted(missing)}")

        # Defensive copy to avoid mutating caller's DataFrame
        df = df_raw.copy()

        # Parse dates and drop invalid timestamps
        df["orderDate"] = pd.to_datetime(df["orderDate"], errors="coerce")
        df = df.dropna(subset=["orderDate"])

        # Sanitize quantities to finite floats
        df["quantity"] = pd.to_numeric(df["quantity"], errors="coerce").fillna(0.0).astype(float)
        df["quantity"] = np.where(np.isfinite(df["quantity"]), df["quantity"], 0.0)
        if not self.allow_negative_quantities:
            df["quantity"] = df["quantity"].clip(lower=0.0)

        # Normalize identifier and category columns without turning NaN/None into "nan"/"None"
        id_cols = {"productId", "productCode", "productMake", self.category_col}
        for col in id_cols:
            if col in df.columns:
                cleaned = df[col].fillna("").astype(str).str.strip()
                if col == "productId":
                    cleaned = cleaned.str.replace(r"\.0$", "", regex=True)
                cleaned = cleaned.where(~cleaned.str.lower().isin({"nan", "none", "<na>"}), "")
                df[col] = cleaned

        df = df.sort_values("orderDate").reset_index(drop=True)
        self.df_clean = df

        # Precompute monthly category and overall baselines once
        self._build_fallback_baselines()

    def _build_fallback_baselines(self):
        """Compute monthly average demand across the dataset and per category."""
        if self.df_clean.empty:
            self.overall_monthly_mean = 0.0
            self.category_monthly_means = {}
            return

        overall_series = (
            self.df_clean.set_index("orderDate")["quantity"]
            .resample("ME")
            .sum()
            .fillna(0.0)
            .astype(float)
        )
        overall_val = float(overall_series.mean()) if not overall_series.empty else 0.0
        self.overall_monthly_mean = max(0.0, overall_val) if np.isfinite(overall_val) else 0.0

        self.category_monthly_means = {}
        if self.category_col in self.df_clean.columns:
            valid_cats = self.df_clean[self.df_clean[self.category_col] != ""]
            for cat_key, grp in valid_cats.groupby(self.category_col, sort=False):
                cat_series = (
                    grp.set_index("orderDate")["quantity"]
                    .resample("ME")
                    .sum()
                    .fillna(0.0)
                    .astype(float)
                )
                cat_val = float(cat_series.mean()) if not cat_series.empty else self.overall_monthly_mean
                self.category_monthly_means[str(cat_key)] = (
                    max(0.0, cat_val) if np.isfinite(cat_val) else self.overall_monthly_mean
                )

    def _get_prior_demand(self, product_code, sub_df=None):
        """Resolve category monthly mean if available, falling back to overall monthly mean."""
        code_str = str(product_code).strip()
        if code_str in self.category_monthly_means:
            return self.category_monthly_means[code_str]

        if sub_df is not None and not sub_df.empty and self.category_col in sub_df.columns:
            cats = [c for c in sub_df[self.category_col].unique() if c]
            cat_vals = [
                self.category_monthly_means[c]
                for c in cats
                if c in self.category_monthly_means
            ]
            if cat_vals:
                return float(np.mean(cat_vals))

        return self.overall_monthly_mean

    def _get_monthly_series(self, target_code):
        """
        Match target_code across productId, productCode, or category_col,
        return (monthly_series, matched_sub_df) resampled to month-end ('ME').
        """
        if target_code is None or self.df_clean.empty:
            return None, None

        code_str = str(target_code).strip()
        if not code_str or code_str.lower() in {"nan", "none", "<na>"}:
            return None, None

        normalized_id = code_str.replace(".0", "") if code_str.endswith(".0") else code_str

        mask = (
            self.df_clean["productId"].eq(normalized_id)
            | self.df_clean["productCode"].eq(code_str)
            | self.df_clean[self.category_col].eq(code_str)
        )

        sub_df = self.df_clean.loc[mask]
        if sub_df.empty:
            return None, None

        # Avoid merging distinct productIds unless target_code explicitly matches a category
        if code_str not in self.category_monthly_means:
            unique_ids = {pid for pid in sub_df["productId"] if pid}
            if len(unique_ids) > 1:
                primary_id = (
                    normalized_id if normalized_id in unique_ids else sorted(unique_ids)[0]
                )
                sub_df = sub_df.loc[sub_df["productId"].eq(primary_id)]

        if sub_df.empty:
            return None, None

        monthly = (
            sub_df.set_index("orderDate")["quantity"]
            .resample("ME")
            .sum()
            .fillna(0.0)
            .astype(float)
        )
        monthly = pd.Series(
            np.where(np.isfinite(monthly.values), monthly.values, 0.0),
            index=monthly.index,
            dtype=float,
        )
        return monthly, sub_df

    def _get_model_params(self, history_months, num_training_rows):
        """
        Scale tree depth and estimator count with series length so multi-year
        histories can capture deeper interactions while short histories stay regularized.
        """
        if history_months >= 24:
            suggested_depth = 4
            n_estimators = 80
        elif history_months >= 12:
            suggested_depth = 3
            n_estimators = 50
        else:
            suggested_depth = 2
            n_estimators = 30

        # Prevent depth from exceeding what the sample size can support
        max_reasonable_depth = max(1, min(self.max_tree_depth, num_training_rows))
        depth = min(suggested_depth, max_reasonable_depth)
        return depth, n_estimators

    def _compute_safety_stock(self, std_demand):
        """Calculate safety stock scaled by lead-time fraction and target service level."""
        if std_demand is None or not np.isfinite(std_demand) or std_demand <= 0.0:
            effective_std = self.default_std
        else:
            effective_std = float(std_demand)

        if self.lead_time_fraction <= 0.0 or self.target_service_level == 0.0:
            raw_safety = 0.0
        else:
            raw_safety = (
                self.target_service_level
                * effective_std
                * np.sqrt(self.lead_time_fraction)
            )

        if not np.isfinite(raw_safety) or raw_safety < 0.0:
            raw_safety = 0.0

        if self.lead_time_fraction > 0.0:
            return max(self.min_safety_stock, float(raw_safety))
        return float(raw_safety)

    def _build_response(
        self, product_code, monthly_series, predicted_next_month, safety_stock, forecast_source
    ):
        """Format replenishment output with clean native Python types."""
        safe_pred = (
            0.0
            if (predicted_next_month is None or not np.isfinite(predicted_next_month))
            else max(0.0, float(predicted_next_month))
        )
        safe_safety = (
            0.0
            if (safety_stock is None or not np.isfinite(safety_stock))
            else max(0.0, float(safety_stock))
        )

        lead_time_demand = safe_pred * self.lead_time_fraction
        total_needed = lead_time_demand + safe_safety

        if not np.isfinite(total_needed) or total_needed <= 0.0:
            suggested_units = 0
        else:
            suggested_units = int(np.ceil(total_needed - 1e-9))

        return {
            "productCode": str(product_code),
            "historicalMonthsTracked": int(len(monthly_series)),
            "expectedNextMonthDemand": round(safe_pred, 2),
            "calculatedSafetyStock": round(safe_safety, 2),
            "leadTimeWeeks": int(round(self.lead_time_weeks)),
            "suggestedUnitsToBuy": max(0, suggested_units),
            "forecastSource": forecast_source,
        }

    def calculate_units_to_buy(self, product_code):
        """Forecast next-month demand and compute recommended units to order."""
        monthly_series, sub_df = self._get_monthly_series(product_code)

        if monthly_series is None or monthly_series.empty:
            return {
                "error": f"Product identifier '{product_code}' could not be matched anywhere in the dataset."
            }

        total_history_months = len(monthly_series)
        total_sales = float(monthly_series.sum())
        historical_max = float(monthly_series.max())

        raw_std = (
            float(monthly_series.std(ddof=1)) if total_history_months > 1 else self.default_std
        )
        if not np.isfinite(raw_std) or raw_std <= 0.0:
            raw_std = self.default_std

        safety_stock = self._compute_safety_stock(raw_std)

        # Sparse or zero-demand fallback using category/overall monthly prior + SKU mean
        if total_sales <= 0.0 or total_history_months < self.min_history_months:
            product_mean = float(monthly_series.mean()) if total_history_months > 0 else 0.0
            if not np.isfinite(product_mean) or product_mean < 0.0:
                product_mean = 0.0

            prior_mean = self._get_prior_demand(product_code, sub_df=sub_df)

            if total_sales <= 0.0:
                blended_demand = prior_mean
                source = "baseline_fallback"
            else:
                weight = min(1.0, max(0.0, total_history_months / self.min_history_months))
                blended_demand = weight * product_mean + (1.0 - weight) * prior_mean
                source = "blended_fallback"

            return self._build_response(
                product_code=product_code,
                monthly_series=monthly_series,
                predicted_next_month=blended_demand,
                safety_stock=safety_stock,
                forecast_source=source,
            )

        # Build past-only lag and calendar features
        df_ml = pd.DataFrame({"demand": monthly_series})
        past_demand = df_ml["demand"].shift(1)

        df_ml["lag_1"] = df_ml["demand"].shift(1)
        df_ml["lag_2"] = df_ml["demand"].shift(2)
        df_ml["rolling_mean_3"] = past_demand.rolling(window=3, min_periods=1).mean()
        df_ml["ewma_3"] = past_demand.ewm(span=3, adjust=False).mean()
        df_ml["month"] = df_ml.index.month.astype(int)
        df_ml["quarter"] = df_ml.index.quarter.astype(int)

        df_train = df_ml.dropna(subset=["lag_1", "lag_2"]).copy()
        feature_cols = ["lag_1", "lag_2", "rolling_mean_3", "ewma_3", "month", "quarter"]

        if len(df_train) < 2:
            predicted_next_month = max(0.0, float(monthly_series.iloc[-1]))
            source = "recent_fallback"
        else:
            X = df_train[feature_cols]
            y = df_train["demand"]

            if y.nunique(dropna=True) <= 1:
                predicted_next_month = max(0.0, float(y.iloc[-1]))
                source = "constant_fallback"
            else:
                depth, n_estimators = self._get_model_params(total_history_months, len(df_train))
                model = XGBRegressor(
                    n_estimators=n_estimators,
                    learning_rate=0.1,
                    max_depth=depth,
                    subsample=0.9,
                    colsample_bytree=0.9,
                    reg_alpha=0.2,
                    reg_lambda=1.5,
                    random_state=42,
                    n_jobs=1,
                    verbosity=0,
                )
                model.fit(X, y)

                last_date = monthly_series.index[-1]
                next_date = last_date + pd.DateOffset(months=1)

                recent_three = monthly_series.iloc[-3:]
                rolling_mean_val = float(recent_three.mean())
                ewma_val = float(monthly_series.ewm(span=3, adjust=False).mean().iloc[-1])

                X_future = pd.DataFrame(
                    [
                        [
                            float(monthly_series.iloc[-1]),
                            float(monthly_series.iloc[-2]),
                            rolling_mean_val,
                            ewma_val,
                            int(next_date.month),
                            int(next_date.quarter),
                        ]
                    ],
                    columns=feature_cols,
                )

                raw_prediction = float(model.predict(X_future)[0])
                recent_max = float(monthly_series.tail(3).max())
                upper_bound = max(historical_max * 1.5, recent_max * 1.2, 0.0)

                if not np.isfinite(raw_prediction):
                    predicted_next_month = max(0.0, float(monthly_series.iloc[-1]))
                else:
                    predicted_next_month = max(0.0, min(raw_prediction, upper_bound))
                source = "xgboost"

        return self._build_response(
            product_code=product_code,
            monthly_series=monthly_series,
            predicted_next_month=predicted_next_month,
            safety_stock=safety_stock,
            forecast_source=source,
        )
