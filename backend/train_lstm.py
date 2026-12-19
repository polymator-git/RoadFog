
from pathlib import Path
import gc
import copy
import random

import numpy as np
import pandas as pd
import torch
from torch import nn
from torch.utils.data import TensorDataset, DataLoader
from sklearn.preprocessing import MinMaxScaler
from sklearn.metrics import mean_absolute_error, mean_squared_error

# ---------------- CONFIG ----------------

BASE = Path(__file__).resolve().parent
DATA = BASE / "data/processed/training/fog_training_dataset.csv"
MODEL_DIR = BASE / "models/trained"
RESULT_DIR = BASE / "data/processed/final_results"

MODEL_DIR.mkdir(parents=True, exist_ok=True)
RESULT_DIR.mkdir(parents=True, exist_ok=True)

SEED = 42
LOOKBACK = 12       # 6 hours of history, 30-min intervals
HORIZON = 6         # 3 hours ahead
BATCH_SIZE = 256
EPOCHS = 25
PATIENCE = 5
HIDDEN_SIZE = 32

random.seed(SEED)
np.random.seed(SEED)
torch.manual_seed(SEED)

DEVICE = torch.device("cpu")


# ---------------- MODEL ----------------

class VisibilityLSTM(nn.Module):
    def __init__(self):
        super().__init__()

        self.lstm = nn.LSTM(
            input_size=1,
            hidden_size=HIDDEN_SIZE,
            num_layers=1,
            batch_first=True
        )

        self.output = nn.Linear(HIDDEN_SIZE, 1)

    def forward(self, x):
        sequence, _ = self.lstm(x)
        last = sequence[:, -1, :]
        return self.output(last).squeeze(-1)


# ---------------- DATA PREPARATION ----------------

def build_sequences():

    print("Loading visibility observations...")

    df = pd.read_csv(
        DATA,
        usecols=["station", "observation_time", "current_visibility_m"]
    )

    df["observation_time"] = pd.to_datetime(
        df["observation_time"], utc=True, errors="coerce"
    )

    df = df.dropna(
        subset=["station", "observation_time", "current_visibility_m"]
    )

    df = df[
        (df["current_visibility_m"] >= 0) &
        (df["current_visibility_m"] <= 100000)
    ]

    all_sequences = []
    all_targets = []
    all_times = []
    all_persistence = []

    print("Resampling each station to 30-minute intervals...")

    for station, group in df.groupby("station"):

        group = group.sort_values("observation_time")

        series = (
            group.drop_duplicates("observation_time")
            .set_index("observation_time")["current_visibility_m"]
            .resample("30min")
            .mean()
        )

        # Interpolate only gaps up to 3 hours.
        series = series.interpolate(
            method="time",
            limit=6,
            limit_area="inside"
        )

        values = series.to_numpy(dtype=np.float32)
        times = series.index

        if len(values) <= LOOKBACK + HORIZON:
            continue

        # Build fixed-length historical windows.
        for i in range(LOOKBACK - 1, len(values) - HORIZON):

            window_start = i - LOOKBACK + 1
            window = values[window_start:i + 1]

            target_index = i + HORIZON
            target = values[target_index]

            if not np.isfinite(window).all():
                continue

            if not np.isfinite(target):
                continue

            target_time = times[target_index]

            # Match IITK winter focus.
            if target_time.month not in [11, 12, 1, 2]:
                continue

            all_sequences.append(window)
            all_targets.append(target)
            all_times.append(target_time)
            all_persistence.append(values[i])

    del df
    gc.collect()

    X = np.asarray(all_sequences, dtype=np.float32)
    y = np.asarray(all_targets, dtype=np.float32)
    timestamps = pd.DatetimeIndex(all_times)
    persistence = np.asarray(all_persistence, dtype=np.float32)

    print(f"Total sequences: {len(X):,}")

    train_mask = timestamps < pd.Timestamp("2022-01-01", tz="UTC")

    val_mask = (
        (timestamps >= pd.Timestamp("2022-01-01", tz="UTC")) &
        (timestamps < pd.Timestamp("2024-01-01", tz="UTC"))
    )

    test_mask = timestamps >= pd.Timestamp("2024-01-01", tz="UTC")

    print(f"Train: {train_mask.sum():,}")
    print(f"Validation: {val_mask.sum():,}")
    print(f"Test: {test_mask.sum():,}")

    # Fit scaler only on training observations.
    scaler = MinMaxScaler()
    scaler.fit(X[train_mask].reshape(-1, 1))

    X_scaled = scaler.transform(
        X.reshape(-1, 1)
    ).reshape(X.shape)

    y_scaled = scaler.transform(
        y.reshape(-1, 1)
    ).reshape(-1)

    return (
        X_scaled, y_scaled, y, timestamps,
        persistence, train_mask, val_mask, test_mask, scaler
    )


# ---------------- TRAINING ----------------

def main():

    print("\nFOGROUTE VANILLA LSTM")
    print("=" * 50)

    (
        X, y_scaled, y_actual, timestamps,
        persistence, train_mask, val_mask, test_mask, scaler
    ) = build_sequences()

    X_train = torch.tensor(X[train_mask, :, None], dtype=torch.float32)
    y_train = torch.tensor(y_scaled[train_mask], dtype=torch.float32)

    X_val = torch.tensor(X[val_mask, :, None], dtype=torch.float32)
    y_val = torch.tensor(y_scaled[val_mask], dtype=torch.float32)

    X_test = torch.tensor(X[test_mask, :, None], dtype=torch.float32)

    train_loader = DataLoader(
        TensorDataset(X_train, y_train),
        batch_size=BATCH_SIZE,
        shuffle=True,
        num_workers=0
    )

    model = VisibilityLSTM().to(DEVICE)

    optimizer = torch.optim.Adam(
        model.parameters(),
        lr=0.001
    )

    loss_fn = nn.L1Loss()

    best_val_mae = float("inf")
    best_state = None
    patience_counter = 0

    print("\nStarting training...")

    for epoch in range(EPOCHS):

        model.train()
        train_loss = 0.0

        for xb, yb in train_loader:

            xb = xb.to(DEVICE)
            yb = yb.to(DEVICE)

            optimizer.zero_grad()

            predictions = model(xb)
            loss = loss_fn(predictions, yb)

            loss.backward()
            optimizer.step()

            train_loss += loss.item() * len(xb)

        train_loss /= len(X_train)

        model.eval()

        with torch.no_grad():
            val_predictions = []

            for start in range(0, len(X_val), BATCH_SIZE):
                batch = X_val[start:start + BATCH_SIZE]
                val_predictions.extend(
                    model(batch).cpu().numpy()
                )

        val_predictions = np.asarray(val_predictions)

        val_predictions_m = scaler.inverse_transform(
            val_predictions.reshape(-1, 1)
        ).ravel()

        val_actual_m = y_actual[val_mask]

        val_mae = mean_absolute_error(
            val_actual_m,
            np.maximum(val_predictions_m, 0)
        )

        print(
            f"Epoch {epoch + 1:02d}/{EPOCHS} | "
            f"Train loss: {train_loss:.5f} | "
            f"Validation MAE: {val_mae:.2f} m"
        )

        if val_mae < best_val_mae:
            best_val_mae = val_mae
            best_state = copy.deepcopy(model.state_dict())
            patience_counter = 0
        else:
            patience_counter += 1

        if patience_counter >= PATIENCE:
            print("Early stopping.")
            break

    model.load_state_dict(best_state)

    print("\nEvaluating untouched test set...")

    model.eval()
    test_predictions = []

    with torch.no_grad():
        for start in range(0, len(X_test), BATCH_SIZE):
            batch = X_test[start:start + BATCH_SIZE]
            test_predictions.extend(
                model(batch).cpu().numpy()
            )

    test_predictions = np.asarray(test_predictions)

    test_predictions_m = scaler.inverse_transform(
        test_predictions.reshape(-1, 1)
    ).ravel()

    test_predictions_m = np.maximum(test_predictions_m, 0)

    actual = y_actual[test_mask]
    persistence_test = persistence[test_mask]

    lstm_mae = mean_absolute_error(actual, test_predictions_m)
    lstm_rmse = np.sqrt(
        mean_squared_error(actual, test_predictions_m)
    )

    persistence_mae = mean_absolute_error(actual, persistence_test)
    persistence_rmse = np.sqrt(
        mean_squared_error(actual, persistence_test)
    )

    low = actual < 1000
    dense = actual < 500

    print("\nFINAL TEST RESULTS")
    print("-" * 50)
    print(f"LSTM MAE: {lstm_mae:.2f} m")
    print(f"LSTM RMSE: {lstm_rmse:.2f} m")
    print(f"Persistence MAE: {persistence_mae:.2f} m")
    print(f"Persistence RMSE: {persistence_rmse:.2f} m")

    if low.any():
        print(
            f"LSTM low-vis MAE: "
            f"{mean_absolute_error(actual[low], test_predictions_m[low]):.2f} m"
        )

    if dense.any():
        print(
            f"LSTM dense MAE: "
            f"{mean_absolute_error(actual[dense], test_predictions_m[dense]):.2f} m"
        )

    print(f"Test sequences: {len(actual):,}")

    model_path = MODEL_DIR / "visibility_lstm.pt"

    torch.save({
        "model_state_dict": model.state_dict(),
        "scaler_min": float(scaler.data_min_[0]),
        "scaler_max": float(scaler.data_max_[0]),
        "lookback": LOOKBACK,
        "horizon": HORIZON,
        "hidden_size": HIDDEN_SIZE
    }, model_path)

    results = pd.DataFrame([{
        "model": "Vanilla LSTM",
        "horizon_hours": 3,
        "lookback_hours": 6,
        "test_sequences": len(actual),
        "mae_metres": lstm_mae,
        "rmse_metres": lstm_rmse,
        "persistence_mae": persistence_mae,
        "persistence_rmse": persistence_rmse
    }])

    results.to_csv(
        RESULT_DIR / "lstm_visibility_test.csv",
        index=False
    )

    print(f"\nModel saved: {model_path}")
    print("Results saved: lstm_visibility_test.csv")
    print("\nLSTM training complete.")


if __name__ == "__main__":
    main()
