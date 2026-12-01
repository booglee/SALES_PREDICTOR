from contextlib import asynccontextmanager
import os
from fastapi import FastAPI, HTTPException
import pandas as pd
from pydantic import BaseModel, Field
from engine import InventoryBatchPredictor

predictor_engine: InventoryBatchPredictor | None = None
CSV_FILE_PATH = os.getenv("SALES_CSV_PATH", "sales_records.csv")


@asynccontextmanager
async def lifespan(app: FastAPI):
  global predictor_engine

  if not os.path.exists(CSV_FILE_PATH):
    print(
        f"[WARNING] CSV file '{CSV_FILE_PATH}' not found at startup. "
        f"Ensure it is placed in: {os.getcwd()}"
    )
  else:
    print(f"[INFO] Loading sales dataset from {CSV_FILE_PATH}...")
    try:
      df_sales = pd.read_csv(CSV_FILE_PATH)
      predictor_engine = InventoryBatchPredictor(df_sales)
      print("[INFO] Inventory forecasting engine initialized successfully!")
    except Exception as e:
      predictor_engine = None
      print(f"[ERROR] Failed to parse startup CSV: {e}")

  yield
  predictor_engine = None


app = FastAPI(
    title="Vojas Inventory Forecasting Engine",
    description="XGBoost inventory forecasting microservice with in-memory dataset indexing.",
    version="2.0.0",
    lifespan=lifespan,
)


class QueryPayload(BaseModel):
  product_code: str = Field(..., min_length=1)
  lead_time_weeks: float = Field(default=4.0, ge=0.0, allow_inf_nan=False)
  service_level_coefficient: float = Field(
      default=1.65, ge=0.0, allow_inf_nan=False
  )


@app.get("/api/v1/analytics/status")
def get_service_status():
  file_exists = os.path.exists(CSV_FILE_PATH)
  engine_ready = predictor_engine is not None
  return {
      "status": "ONLINE" if engine_ready else "DEGRADED",
      "targetFileIsDetected": file_exists,
      "engineInMemoryReady": engine_ready,
      "activeDatasetSource": (
          os.path.abspath(CSV_FILE_PATH) if file_exists else "FILE_NOT_FOUND"
      ),
  }


@app.post("/api/v1/analytics/procure-units")
def predict_replenishment_units(payload: QueryPayload):
  if predictor_engine is None:
    raise HTTPException(
        status_code=503,
        detail=(
            "Forecasting engine not initialized. Verify that "
            f"'{CSV_FILE_PATH}' existed during server startup."
        ),
    )

  cleaned_code = payload.product_code.strip()
  if not cleaned_code:
    raise HTTPException(
        status_code=400, detail="product_code must not be blank."
    )

  # Update parameters safely if your InventoryBatchPredictor reads them per call,
  # or prefer passing request parameters directly into calculate_units_to_buy(...)
  predictor_engine.lead_time_weeks = float(payload.lead_time_weeks)
  predictor_engine.lead_time_fraction = float(payload.lead_time_weeks) / 4.0
  predictor_engine.target_service_level = float(
      payload.service_level_coefficient
  )

  result = predictor_engine.calculate_units_to_buy(product_code=cleaned_code)

  if "error" in result:
    raise HTTPException(status_code=404, detail=result["error"])

  return result


if __name__ == "__main__":
  import uvicorn

  uvicorn.run("app:app", host="127.0.0.1", port=8000, reload=True)
