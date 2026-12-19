
from pathlib import Path
import copy
import gc
import random
import time

import numpy as np
import pandas as pd
import torch
from torch import nn
from torch.utils.data import Dataset, DataLoader

from sklearn.preprocessing import StandardScaler
from sklearn.metrics import (
    mean_absolute_error,
    mean_squared_error,
    precision_score,
    recall_score,
    f1_score,
    average_precision_score,
    roc_auc_score,
    brier_score_loss,
)

# ============================================================
# CONFIGURATION
# ============================================================

BASE = Path(__file__).resolve().parent

DATA_PATH = BASE / "data/processed/training/fog_training_dataset.csv"
MODEL_DIR = BASE / "models/trained"
RESULT_DIR = BASE / "data/processed/final_results"

MODEL_DIR.mkdir(parents=True, exist_ok=True)
RESULT_DIR.mkdir(parents=True, exist_ok=True)

SEED = 42

LOOKBACK = 12
INTERVAL_MINUTES = 30
MAX_STALENESS_MINUTES = 20

HIDDEN_SIZE = 64
BATCH_SIZE = 128
EPOCHS = 25
PATIENCE = 5
LEARNING_RATE = 0.001

TRAIN_END = pd.Timestamp("2022-01-01", tz="UTC")
VALID_END = pd.Timestamp("2024-01-01", tz="UTC")

DEVICE = torch.device("cpu")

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

random.seed(SEED)
np.random.seed(SEED)
torch.manual_seed(SEED)


# ============================================================
# MODEL
# ============================================================

class FogLSTM(nn.Module):

    def __init__(self):

        super().__init__()

        self.lstm = nn.LSTM(
            input_size=len(FEATURES),
            hidden_size=HIDDEN_SIZE,
            num_layers=1,
            batch_first=True,
        )

        self.shared = nn.Sequential(
            nn.Linear(HIDDEN_SIZE, 32),
            nn.ReLU(),
            nn.Dropout(0.2),
        )

        self.visibility_head = nn.Linear(32, 1)
        self.classification_head = nn.Linear(32, 1)

    def forward(self, x):

        sequence, _ = self.lstm(x)

        representation = sequence[:, -1, :]

        shared = self.shared(representation)

        visibility = self.visibility_head(
            shared
        ).squeeze(-1)

        classification = self.classification_head(
            shared
        ).squeeze(-1)

        return visibility, classification


# ============================================================
# DATASET
# ============================================================

class SequenceDataset(Dataset):

    def __init__(
        self,
        features,
        sequence_indices,
        targets,
        labels,
    ):

        self.features = features
        self.sequence_indices = sequence_indices
        self.targets = targets
        self.labels = labels

    def __len__(self):
        return len(self.sequence_indices)

    def __getitem__(self, index):

        indices = self.sequence_indices[index]

        x = self.features[indices]

        return (
            torch.from_numpy(x),
            torch.tensor(
                self.targets[index],
                dtype=torch.float32,
            ),
            torch.tensor(
                self.labels[index],
                dtype=torch.float32,
            ),
        )


# ============================================================
# FIXED-TIMELINE SEQUENCE CONSTRUCTION
# ============================================================

def build_sequences(df):

    print("\nConstructing fixed 30-minute timelines...")
    print("History: 6 hours")
    print("Slots: 12")
    print("Maximum observation age per slot: 20 minutes")

    all_sequence_indices = []
    all_targets = []
    all_labels = []
    all_target_times = []
    all_persistence = []

    total_candidates = 0

    # Offsets: 330, 300, 270, ... 0 minutes before endpoint.
    offsets = (
        np.arange(LOOKBACK - 1, -1, -1)
        * INTERVAL_MINUTES
        * 60_000_000_000
    )

    max_age_ns = (
        MAX_STALENESS_MINUTES
        * 60_000_000_000
    )

    global_offset = 0

    for station, group in df.groupby("station", sort=False):

        group = (
            group.sort_values("observation_time")
            .reset_index(drop=True)
        )

        n = len(group)

        print(f"\nProcessing {station}: {n:,} observations")

        if n < LOOKBACK:
            global_offset += n
            continue

        times = (
            group["observation_time"]
            .astype("int64")
            .to_numpy()
        )

        # Every row is a candidate forecast endpoint.
        endpoint_times = times

        slot_times = (
            endpoint_times[:, None] - offsets[None, :]
        )

        # Find latest observation at or before each slot.
        local_indices = (
            np.searchsorted(
                times,
                slot_times,
                side="right",
            ) - 1
        )

        # A slot cannot use an observation before the
        # beginning of this station's available history.
        valid_indices = np.all(
            local_indices >= 0,
            axis=1,
        )

        # Clip temporarily to permit safe array indexing.
        safe_indices = np.maximum(local_indices, 0)

        ages = (
            slot_times - times[safe_indices]
        )

        valid_age = np.all(
            (ages >= 0) &
            (ages <= max_age_ns),
            axis=1,
        )

        valid_windows = valid_indices & valid_age

        # Exclude candidates with incomplete six-hour history.
        valid_windows[:LOOKBACK - 1] = False

        valid_local_ends = np.flatnonzero(
            valid_windows
        )

        total_candidates += len(valid_local_ends)

        if len(valid_local_ends) == 0:

            print("  Valid sequences: 0")
            global_offset += n
            continue

        selected_local_indices = local_indices[
            valid_local_ends
        ]

        selected_global_indices = (
            selected_local_indices + global_offset
        ).astype(np.int32)

        all_sequence_indices.append(
            selected_global_indices
        )

        all_targets.append(
            group["target_visibility_m"]
            .to_numpy(dtype=np.float32)[valid_local_ends]
        )

        all_labels.append(
            group["target_low_visibility"]
            .to_numpy(dtype=np.float32)[valid_local_ends]
        )

        target_times = (
            group["observation_time"]
            + pd.to_timedelta(
                group["lead_minutes"],
                unit="m",
            )
        )

        all_target_times.append(
            target_times.iloc[
                valid_local_ends
            ].reset_index(drop=True)
        )

        all_persistence.append(
            group["current_visibility_m"]
            .to_numpy(dtype=np.float32)[valid_local_ends]
        )

        print(
            f"  Valid sequences: {len(valid_local_ends):,}"
        )

        global_offset += n

    if not all_sequence_indices:
        raise ValueError(
            "No valid fixed-timeline sequences were generated. "
            "Check the observation coverage and staleness limit."
        )

    sequence_indices = np.concatenate(
        all_sequence_indices,
        axis=0,
    )

    targets = np.concatenate(all_targets)
    labels = np.concatenate(all_labels)
    persistence = np.concatenate(all_persistence)

    target_times = pd.to_datetime(
        pd.concat(
            all_target_times,
            ignore_index=True,
        ),
        utc=True,
    )

    print("\nSEQUENCE CONSTRUCTION COMPLETE")
    print("Valid sequences:", f"{len(sequence_indices):,}")
    print("Sequence shape:", sequence_indices.shape)

    return (
        sequence_indices,
        targets,
        labels,
        target_times,
        persistence,
    )


# ============================================================
# DATA PREPARATION
# ============================================================

def prepare_data():

    print("\nLoading dataset...")

    df = pd.read_csv(DATA_PATH)

    df["observation_time"] = pd.to_datetime(
        df["observation_time"],
        utc=True,
    )

    df = df.sort_values(
        ["station", "observation_time"]
    ).reset_index(drop=True)

    df = df.dropna(
        subset=[
            "observation_time",
            "current_visibility_m",
            "target_visibility_m",
            "target_low_visibility",
        ]
    ).reset_index(drop=True)

    print("Dataset rows:", f"{len(df):,}")

    (
        sequence_indices,
        target_visibility,
        labels,
        target_times,
        persistence,
    ) = build_sequences(df)

    # Chronological split using target time, not input time.
    train_mask = target_times < TRAIN_END

    val_mask = (
        (target_times >= TRAIN_END) &
        (target_times < VALID_END)
    )

    test_mask = target_times >= VALID_END

    print("\nCHRONOLOGICAL SPLIT")
    print("Training:", f"{train_mask.sum():,}")
    print("Validation:", f"{val_mask.sum():,}")
    print("Test:", f"{test_mask.sum():,}")

    if not train_mask.any() or not val_mask.any() or not test_mask.any():
        raise ValueError("One or more chronological splits are empty.")

    # Fit imputers using training-period observations only.
    training_rows = (
        df["observation_time"] < TRAIN_END
    )

    train_features = (
        df.loc[training_rows, FEATURES]
        .replace([np.inf, -np.inf], np.nan)
    )

    medians = train_features.median()

    if medians.isna().any():
        raise ValueError(
            "A feature is entirely missing in the training period: "
            + str(medians[medians.isna()].index.tolist())
        )

    numeric = (
        df[FEATURES]
        .replace([np.inf, -np.inf], np.nan)
        .fillna(medians)
    )

    scaler = StandardScaler()

    scaler.fit(
        numeric.loc[training_rows].to_numpy(
            dtype=np.float32
        )
    )

    X = scaler.transform(
        numeric.to_numpy(dtype=np.float32)
    ).astype(np.float32)

    # Scale log visibility using training targets only.
    log_targets = np.log1p(
        np.maximum(target_visibility, 0)
    )

    target_scaler = StandardScaler()

    target_scaler.fit(
        log_targets[train_mask].reshape(-1, 1)
    )

    scaled_targets = target_scaler.transform(
        log_targets.reshape(-1, 1)
    ).ravel().astype(np.float32)

    return {
        "df": df,
        "X": X,
        "sequence_indices": sequence_indices,
        "targets": target_visibility,
        "scaled_targets": scaled_targets,
        "labels": labels,
        "target_times": target_times,
        "persistence": persistence,
        "train_mask": train_mask,
        "val_mask": val_mask,
        "test_mask": test_mask,
        "feature_scaler": scaler,
        "target_scaler": target_scaler,
        "medians": medians,
    }


# ============================================================
# EVALUATION
# ============================================================

def evaluate(model, loader, target_scaler):

    model.eval()

    predicted_scaled = []
    predicted_probabilities = []
    actual_scaled = []
    actual_labels = []

    with torch.no_grad():

        for xb, yb, labels in loader:

            xb = xb.to(DEVICE)

            visibility_out, classification_out = model(xb)

            predicted_scaled.append(
                visibility_out.cpu().numpy()
            )

            predicted_probabilities.append(
                torch.sigmoid(
                    classification_out
                ).cpu().numpy()
            )

            actual_scaled.append(yb.numpy())
            actual_labels.append(labels.numpy())

    predicted_scaled = np.concatenate(
        predicted_scaled
    )

    probabilities = np.concatenate(
        predicted_probabilities
    )

    actual_scaled = np.concatenate(
        actual_scaled
    )

    actual_labels = np.concatenate(
        actual_labels
    )

    predicted_log = target_scaler.inverse_transform(
        predicted_scaled.reshape(-1, 1)
    ).ravel()

    actual_log = target_scaler.inverse_transform(
        actual_scaled.reshape(-1, 1)
    ).ravel()

    predicted_visibility = np.maximum(
        np.expm1(predicted_log),
        0,
    )

    actual_visibility = np.maximum(
        np.expm1(actual_log),
        0,
    )

    return (
        predicted_visibility,
        actual_visibility,
        probabilities,
        actual_labels,
    )


def regression_metrics(actual, predicted, prefix=""):

    low = actual < 1000
    dense = actual < 500

    return {
        prefix + "mae_m": mean_absolute_error(
            actual, predicted
        ),
        prefix + "rmse_m": np.sqrt(
            mean_squared_error(actual, predicted)
        ),
        prefix + "low_vis_mae_m": (
            mean_absolute_error(
                actual[low],
                predicted[low],
            ) if low.any() else np.nan
        ),
        prefix + "dense_mae_m": (
            mean_absolute_error(
                actual[dense],
                predicted[dense],
            ) if dense.any() else np.nan
        ),
    }


# ============================================================
# TRAINING
# ============================================================

def main():

    print("\nFOGROUTE MULTIVARIATE LSTM")
    print("=" * 60)

    data = prepare_data()

    X = data["X"]
    indices = data["sequence_indices"]
    targets = data["scaled_targets"]
    labels = data["labels"]

    train_mask = data["train_mask"]
    val_mask = data["val_mask"]
    test_mask = data["test_mask"]

    target_scaler = data["target_scaler"]

    train_dataset = SequenceDataset(
        X,
        indices[train_mask],
        targets[train_mask],
        labels[train_mask],
    )

    val_dataset = SequenceDataset(
        X,
        indices[val_mask],
        targets[val_mask],
        labels[val_mask],
    )

    test_dataset = SequenceDataset(
        X,
        indices[test_mask],
        targets[test_mask],
        labels[test_mask],
    )

    train_loader = DataLoader(
        train_dataset,
        batch_size=BATCH_SIZE,
        shuffle=True,
        num_workers=0,
    )

    val_loader = DataLoader(
        val_dataset,
        batch_size=BATCH_SIZE,
        shuffle=False,
        num_workers=0,
    )

    test_loader = DataLoader(
        test_dataset,
        batch_size=BATCH_SIZE,
        shuffle=False,
        num_workers=0,
    )

    model = FogLSTM().to(DEVICE)

    train_labels = labels[train_mask]

    positives = train_labels.sum()
    negatives = len(train_labels) - positives

    pos_weight = torch.tensor(
        [negatives / max(positives, 1)],
        dtype=torch.float32,
        device=DEVICE,
    )

    visibility_loss = nn.SmoothL1Loss()

    classification_loss = nn.BCEWithLogitsLoss(
        pos_weight=pos_weight
    )

    optimizer = torch.optim.AdamW(
        model.parameters(),
        lr=LEARNING_RATE,
        weight_decay=1e-4,
    )

    best_val_mae = float("inf")
    best_state = None
    patience_counter = 0

    print("\nTRAINING")
    print("Device:", DEVICE)
    print("Training sequences:", f"{len(train_dataset):,}")
    print("Batch size:", BATCH_SIZE)
    print("Positive-class weight:", round(pos_weight.item(), 3))

    for epoch in range(EPOCHS):

        model.train()

        total_loss = 0.0

        epoch_start = time.time()

        for xb, yb, label_batch in train_loader:

            xb = xb.to(DEVICE)
            yb = yb.to(DEVICE)
            label_batch = label_batch.to(DEVICE)

            optimizer.zero_grad()

            vis_out, cls_out = model(xb)

            loss_reg = visibility_loss(
                vis_out, yb
            )

            loss_cls = classification_loss(
                cls_out, label_batch
            )

            loss = loss_reg + loss_cls

            loss.backward()

            torch.nn.utils.clip_grad_norm_(
                model.parameters(),
                max_norm=1.0,
            )

            optimizer.step()

            total_loss += loss.item() * len(xb)

        train_loss = (
            total_loss / len(train_dataset)
        )

        (
            val_pred,
            val_actual,
            val_prob,
            val_labels,
        ) = evaluate(
            model,
            val_loader,
            target_scaler,
        )

        val_mae = mean_absolute_error(
            val_actual,
            val_pred,
        )

        elapsed = time.time() - epoch_start

        print(
            f"Epoch {epoch + 1:02d}/{EPOCHS} | "
            f"Loss: {train_loss:.5f} | "
            f"Validation MAE: {val_mae:.2f} m | "
            f"Time: {elapsed:.1f}s"
        )

        if val_mae < best_val_mae:

            best_val_mae = val_mae

            best_state = copy.deepcopy(
                model.state_dict()
            )

            patience_counter = 0

        else:

            patience_counter += 1

        if patience_counter >= PATIENCE:

            print("Early stopping.")
            break

    if best_state is None:
        raise RuntimeError("No valid model checkpoint was produced.")

    model.load_state_dict(best_state)

    # ========================================================
    # FINAL TEST
    # ========================================================

    print("\nEVALUATING TEST SET")

    (
        test_pred,
        test_actual,
        test_prob,
        test_labels,
    ) = evaluate(
        model,
        test_loader,
        target_scaler,
    )

    test_persistence = data["persistence"][test_mask]

    metrics = regression_metrics(
        test_actual,
        test_pred,
    )

    metrics.update(
        regression_metrics(
            test_actual,
            test_persistence,
            prefix="persistence_",
        )
    )

    test_binary = (
        test_prob >= 0.5
    ).astype(int)

    metrics.update({
        "classification_precision": precision_score(
            test_labels,
            test_binary,
            zero_division=0,
        ),
        "classification_recall": recall_score(
            test_labels,
            test_binary,
            zero_division=0,
        ),
        "classification_f1": f1_score(
            test_labels,
            test_binary,
            zero_division=0,
        ),
        "classification_pr_auc": average_precision_score(
            test_labels,
            test_prob,
        ),
        "classification_roc_auc": roc_auc_score(
            test_labels,
            test_prob,
        ),
        "classification_brier": brier_score_loss(
            test_labels,
            test_prob,
        ),
        "test_sequences": len(test_actual),
        "lookback_hours": 6,
        "forecast_horizon_minutes": 30,
    })

    print("\nFINAL TEST RESULTS")
    print("=" * 60)

    for key, value in metrics.items():

        if isinstance(value, (float, np.floating)):
            print(f"{key}: {value:.5f}")
        else:
            print(f"{key}: {value}")

    # ========================================================
    # SAVE MODEL AND PREPROCESSING
    # ========================================================

    model_path = (
        MODEL_DIR / "multivariate_lstm.pt"
    )

    torch.save({
        "model_state_dict": model.state_dict(),
        "features": FEATURES,
        "lookback": LOOKBACK,
        "interval_minutes": INTERVAL_MINUTES,
        "max_staleness_minutes": MAX_STALENESS_MINUTES,
        "hidden_size": HIDDEN_SIZE,
        "feature_mean": data["feature_scaler"].mean_,
        "feature_scale": data["feature_scaler"].scale_,
        "feature_medians": data["medians"].to_dict(),
        "target_mean": target_scaler.mean_,
        "target_scale": target_scaler.scale_,
    }, model_path)

    result_path = (
        RESULT_DIR / "multivariate_lstm_test.csv"
    )

    pd.DataFrame([metrics]).to_csv(
        result_path,
        index=False,
    )

    print("\nSAVED")
    print("Model:", model_path)
    print("Metrics:", result_path)

    print("\nFOGROUTE LSTM TRAINING COMPLETE.")

    del data, X, indices, model
    gc.collect()


if __name__ == "__main__":
    main()
