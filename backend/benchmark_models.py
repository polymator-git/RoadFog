
from pathlib import Path
import gc
import time
import warnings

import joblib
import numpy as np
import pandas as pd
import torch
from torch import nn
from torch.utils.data import DataLoader, TensorDataset

from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.ensemble import (
    HistGradientBoostingRegressor,
    RandomForestRegressor,
    ExtraTreesRegressor,
)
from sklearn.metrics import mean_absolute_error, mean_squared_error

from catboost import CatBoostRegressor
from lightgbm import LGBMRegressor

warnings.filterwarnings("ignore")

# ================= CONFIG =================

BASE = Path(__file__).resolve().parent

DATA = BASE / "data/processed/training/fog_training_dataset.csv"
MODELS = BASE / "models/benchmark"
RESULTS = BASE / "data/processed/benchmark_results"

MODELS.mkdir(parents=True, exist_ok=True)
RESULTS.mkdir(parents=True, exist_ok=True)

TRAIN_END = pd.Timestamp("2022-01-01", tz="UTC")
VALID_END = pd.Timestamp("2024-01-01", tz="UTC")

MAX_TRAIN_ROWS = 75_000
SEED = 42

# Run one model at a time:
# hist_gradient_boosting
# random_forest
# extra_trees
# catboost
# lightgbm
# mlp
# residual_mlp

MODEL_TO_RUN = "residual_mlp"

DEVICE = torch.device("cpu")

BATCH_SIZE = 256
EPOCHS = 30
PATIENCE = 5
LEARNING_RATE = 0.001

FEATURES = [
    "lat",
    "lon",
    "current_visibility_m",
    "temperature_c",
    "dewpoint_c",
    "dewpoint_depression_c",
    "relh",
    "wind_speed_ms",
    "wind_u",
    "wind_v",
    "p01i",
    "hour_sin",
    "hour_cos",
    "day_sin",
    "day_cos",
]

TARGET = "target_visibility_m"
CLASS_TARGET = "target_low_visibility"


# ================= NEURAL NETWORK =================

class MLPRegressorNet(nn.Module):

    def __init__(self, input_dim, residual=False):

        super().__init__()

        self.residual = residual

        self.input_layer = nn.Linear(input_dim, 128)

        self.block = nn.Sequential(
            nn.Linear(128, 128),
            nn.ReLU(),
            nn.Dropout(0.2),
            nn.Linear(128, 128),
        )

        self.head = nn.Sequential(
            nn.Linear(128, 64),
            nn.ReLU(),
            nn.Dropout(0.15),
            nn.Linear(64, 1),
        )

    def forward(self, x):

        x = torch.relu(self.input_layer(x))

        if self.residual:
            x = torch.relu(x + self.block(x))
        else:
            x = torch.relu(self.block(x))

        return self.head(x).squeeze(1)


# ================= LOAD DATA =================

def load_data():

    print("Loading dataset...")

    columns = [
        "station",
        "observation_time",
        "lead_minutes",
        TARGET,
        CLASS_TARGET,
        *FEATURES,
    ]

    df = pd.read_csv(DATA, usecols=columns)

    df["observation_time"] = pd.to_datetime(
        df["observation_time"], utc=True
    )

    df["target_time"] = (
        df["observation_time"]
        + pd.to_timedelta(df["lead_minutes"], unit="m")
    )

    # Keep only rows with valid regression targets.
    df = df.dropna(subset=[TARGET, CLASS_TARGET])

    train_mask = (
        (df["observation_time"] < TRAIN_END)
        & (df["target_time"] < TRAIN_END)
    )

    val_mask = (
        (df["observation_time"] >= TRAIN_END)
        & (df["observation_time"] < VALID_END)
        & (df["target_time"] < VALID_END)
    )

    test_count = int(
        (df["observation_time"] >= VALID_END).sum()
    )

    train = df.loc[train_mask].copy()
    val = df.loc[val_mask].copy()

    print(
        f"Full train: {len(train):,} | "
        f"validation: {len(val):,} | "
        f"untouched test: {test_count:,}"
    )

    # Same station/class-stratified sample across model runs.
    if len(train) > MAX_TRAIN_ROWS:

        train["_stratum"] = (
            train["station"].astype(str)
            + "_"
            + train[CLASS_TARGET].astype(str)
        )

        pieces = []

        for _, group in train.groupby("_stratum", sort=False):

            n = max(
                1,
                round(MAX_TRAIN_ROWS * len(group) / len(train))
            )

            pieces.append(
                group.sample(
                    n=min(n, len(group)),
                    random_state=SEED
                )
            )

        train = pd.concat(pieces)

        if len(train) > MAX_TRAIN_ROWS:
            train = train.sample(
                MAX_TRAIN_ROWS,
                random_state=SEED
            )

        train = train.drop(columns="_stratum")

    stations = sorted(
        df["station"].dropna().astype(str).unique()
    )

    def make_features(part):

        numeric = part[FEATURES].reset_index(drop=True)

        categorical = pd.Categorical(
            part["station"].astype(str),
            categories=stations
        )

        dummies = pd.get_dummies(
            categorical,
            prefix="station",
            dtype=np.float32
        )

        return pd.concat(
            [numeric, dummies.reset_index(drop=True)],
            axis=1
        )

    X_train = make_features(train)
    X_val = make_features(val)

    y_train = train[TARGET].astype(float).to_numpy()
    y_val = val[TARGET].astype(float).to_numpy()

    print(f"Sampled train: {len(X_train):,}")
    print(f"Train visibility mean: {y_train.mean():.1f} m")
    print(f"Validation visibility mean: {y_val.mean():.1f} m")

    feature_columns = list(X_train.columns)

    del df, train, val
    gc.collect()

    return X_train, X_val, y_train, y_val, feature_columns


# ================= METRICS =================

def calculate_metrics(name, y_true, predictions):

    predictions = np.maximum(predictions, 0)

    low = y_true < 1000
    dense = y_true < 500

    return {
        "model": name,
        "mae_metres": mean_absolute_error(
            y_true, predictions
        ),
        "rmse_metres": np.sqrt(
            mean_squared_error(y_true, predictions)
        ),
        "low_visibility_mae": (
            mean_absolute_error(
                y_true[low], predictions[low]
            ) if low.any() else np.nan
        ),
        "dense_visibility_mae": (
            mean_absolute_error(
                y_true[dense], predictions[dense]
            ) if dense.any() else np.nan
        ),
    }


# ================= TREE MODELS =================

def create_tree_model(name):

    if name == "hist_gradient_boosting":

        return Pipeline([
            ("imputer", SimpleImputer(strategy="median")),
            ("model", HistGradientBoostingRegressor(
                max_iter=250,
                max_leaf_nodes=31,
                learning_rate=0.08,
                l2_regularization=1,
                random_state=SEED
            )),
        ])

    if name == "random_forest":

        return Pipeline([
            ("imputer", SimpleImputer(strategy="median")),
            ("model", RandomForestRegressor(
                n_estimators=100,
                max_depth=18,
                min_samples_leaf=5,
                max_samples=0.7,
                n_jobs=2,
                random_state=SEED
            )),
        ])

    if name == "extra_trees":

        return Pipeline([
            ("imputer", SimpleImputer(strategy="median")),
            ("model", ExtraTreesRegressor(
                n_estimators=150,
                max_depth=20,
                min_samples_leaf=4,
                n_jobs=2,
                random_state=SEED
            )),
        ])

    if name == "catboost":

        return Pipeline([
            ("imputer", SimpleImputer(strategy="median")),
            ("model", CatBoostRegressor(
                iterations=350,
                depth=7,
                learning_rate=0.05,
                loss_function="RMSE",
                verbose=False,
                thread_count=2,
                random_seed=SEED
            )),
        ])

    if name == "lightgbm":

        return Pipeline([
            ("imputer", SimpleImputer(strategy="median")),
            ("model", LGBMRegressor(
                n_estimators=350,
                learning_rate=0.05,
                num_leaves=31,
                verbosity=-1,
                n_jobs=2,
                random_state=SEED
            )),
        ])

    raise ValueError(f"Unknown tree model: {name}")


# ================= NEURAL TRAINING =================

def train_neural(
    name,
    X_train_df,
    X_val_df,
    y_train,
    y_val,
    feature_columns
):

    print("\nPreprocessing features...")

    imputer = SimpleImputer(strategy="median")
    scaler = StandardScaler()

    X_train = scaler.fit_transform(
        imputer.fit_transform(X_train_df)
    ).astype(np.float32)

    X_val = scaler.transform(
        imputer.transform(X_val_df)
    ).astype(np.float32)

    # Scale the target to improve neural network optimisation.
    target_mean = float(y_train.mean())
    target_std = float(y_train.std() + 1e-6)

    y_train_scaled = (
        (y_train - target_mean) / target_std
    ).astype(np.float32)

    y_val_scaled = (
        (y_val - target_mean) / target_std
    ).astype(np.float32)

    dataset = TensorDataset(
        torch.from_numpy(X_train),
        torch.from_numpy(y_train_scaled)
    )

    loader = DataLoader(
        dataset,
        batch_size=BATCH_SIZE,
        shuffle=True,
        num_workers=0
    )

    model = MLPRegressorNet(
        input_dim=X_train.shape[1],
        residual=(name == "residual_mlp")
    ).to(DEVICE)

    loss_fn = nn.HuberLoss()

    optimizer = torch.optim.AdamW(
        model.parameters(),
        lr=LEARNING_RATE,
        weight_decay=0.0001
    )

    best_loss = float("inf")
    best_state = None
    patience_counter = 0

    start = time.time()

    for epoch in range(EPOCHS):

        model.train()
        total_loss = 0.0

        for xb, yb in loader:

            xb = xb.to(DEVICE)
            yb = yb.to(DEVICE)

            optimizer.zero_grad(set_to_none=True)

            predictions = model(xb)
            loss = loss_fn(predictions, yb)

            loss.backward()
            optimizer.step()

            total_loss += loss.item() * len(xb)

        train_loss = total_loss / len(dataset)

        model.eval()
        val_losses = []

        with torch.no_grad():

            for start_idx in range(0, len(X_val), BATCH_SIZE):

                end_idx = start_idx + BATCH_SIZE

                xb = torch.from_numpy(
                    X_val[start_idx:end_idx]
                ).to(DEVICE)

                yb = torch.from_numpy(
                    y_val_scaled[start_idx:end_idx]
                ).to(DEVICE)

                val_predictions = model(xb)
                val_losses.append(
                    loss_fn(val_predictions, yb).item()
                    * len(xb)
                )

        val_loss = sum(val_losses) / len(y_val_scaled)

        print(
            f"Epoch {epoch + 1:02d}/{EPOCHS} | "
            f"Train loss: {train_loss:.5f} | "
            f"Validation loss: {val_loss:.5f}"
        )

        if val_loss < best_loss:

            best_loss = val_loss
            patience_counter = 0

            best_state = {
                key: value.detach().cpu().clone()
                for key, value in model.state_dict().items()
            }

        else:

            patience_counter += 1

            if patience_counter >= PATIENCE:
                print("Early stopping.")
                break

    if best_state is not None:
        model.load_state_dict(best_state)

    model.eval()
    predictions = []

    with torch.no_grad():

        for start_idx in range(0, len(X_val), BATCH_SIZE):

            xb = torch.from_numpy(
                X_val[start_idx:start_idx + BATCH_SIZE]
            ).to(DEVICE)

            output = model(xb).cpu().numpy()
            predictions.append(output)

    predictions = np.concatenate(predictions)
    predictions = predictions * target_std + target_mean
    predictions = np.maximum(predictions, 0)

    elapsed = time.time() - start

    metrics = calculate_metrics(
        name.upper(),
        y_val,
        predictions
    )

    metrics["training_seconds"] = round(elapsed, 2)

    model_path = MODELS / f"{name}_regression.pt"

    torch.save(
        {
            "state_dict": model.state_dict(),
            "input_dim": X_train.shape[1],
            "residual": name == "residual_mlp",
            "imputer": imputer,
            "scaler": scaler,
            "target_mean": target_mean,
            "target_std": target_std,
            "feature_columns": feature_columns,
        },
        model_path
    )

    return metrics


# ================= MAIN =================

def main():

    name = MODEL_TO_RUN.lower()

    valid_models = [
        "hist_gradient_boosting",
        "random_forest",
        "extra_trees",
        "catboost",
        "lightgbm",
        "mlp",
        "residual_mlp",
    ]

    if name not in valid_models:
        raise ValueError(
            f"MODEL_TO_RUN must be one of: {valid_models}"
        )

    print(f"\nVISIBILITY REGRESSION: {name.upper()}")
    print("=" * 50)

    X_train, X_val, y_train, y_val, feature_columns = load_data()

    start = time.time()

    if name in ("mlp", "residual_mlp"):

        metrics = train_neural(
            name,
            X_train,
            X_val,
            y_train,
            y_val,
            feature_columns
        )

        model_path = MODELS / f"{name}_regression.pt"

    else:

        print(f"\nTraining {name}...")

        model = create_tree_model(name)

        model.fit(X_train, y_train)

        predictions = model.predict(X_val)

        metrics = calculate_metrics(
            name.upper(),
            y_val,
            predictions
        )

        metrics["training_seconds"] = round(
            time.time() - start, 2
        )

        model_path = MODELS / f"{name}_regression.pkl"

        joblib.dump(model, model_path)

        del model, predictions
        gc.collect()

    result_path = RESULTS / f"{name}_regression.csv"

    pd.DataFrame([metrics]).to_csv(
        result_path,
        index=False
    )

    print("\nFINAL RESULTS")
    print(pd.DataFrame([metrics]).to_string(index=False))

    print(f"\nModel saved: {model_path}")
    print(f"Metrics saved: {result_path}")

    del X_train, X_val, y_train, y_val
    gc.collect()

    print("\nTraining completed successfully.")


if __name__ == "__main__":
    main()
