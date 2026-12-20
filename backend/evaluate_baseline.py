
import pandas as pd
import numpy as np
from sklearn.metrics import mean_absolute_error, mean_squared_error

DATA_PATH = "data/processed/training/fog_training_dataset.csv"

print("Loading validation data...")
df = pd.read_csv(
    DATA_PATH,
    usecols=[
        "observation_time",
        "current_visibility_m",
        "target_visibility_m"
    ]
)

df["observation_time"] = pd.to_datetime(
    df["observation_time"], utc=True, errors="coerce"
)

df = df.dropna(
    subset=["observation_time", "current_visibility_m", "target_visibility_m"]
)

val = df[
    (df["observation_time"] >= "2022-01-01") &
    (df["observation_time"] < "2024-01-01")
].copy()

actual = val["target_visibility_m"].to_numpy()
pred = val["current_visibility_m"].to_numpy()

def report(name, mask):
    if mask.sum() == 0:
        return
    mae = mean_absolute_error(actual[mask], pred[mask])
    rmse = np.sqrt(mean_squared_error(actual[mask], pred[mask]))
    print(f"{name}: MAE={mae:.2f}m | RMSE={rmse:.2f}m | N={mask.sum():,}")

print(f"\nValidation rows: {len(val):,}")
report("Overall", np.ones(len(val), dtype=bool))
report("Low visibility (<1000m)", actual < 1000)
report("Dense visibility (<500m)", actual < 500)

print("\nBaseline evaluation complete.")
