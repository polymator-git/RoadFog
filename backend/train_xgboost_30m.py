
from pathlib import Path
import gc
import json
import time

import numpy as np
import pandas as pd
import xgboost as xgb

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
# CONFIG
# ============================================================

BASE = Path(__file__).resolve().parent

DATA_PATH = BASE / "data/processed/training/fog_training_dataset.csv"
MODEL_DIR = BASE / "models/trained"
RESULT_DIR = BASE / "data/processed/final_results"

MODEL_DIR.mkdir(parents=True, exist_ok=True)
RESULT_DIR.mkdir(parents=True, exist_ok=True)

LOOKBACK = 12
INTERVAL_MINUTES = 30
MAX_STALENESS_MINUTES = 20

TRAIN_END = pd.Timestamp("2022-01-01", tz="UTC")
VALID_END = pd.Timestamp("2024-01-01", tz="UTC")

MAX_BOOST_ROUNDS = 1000
EARLY_STOPPING_ROUNDS = 30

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

SEED = 42


# ============================================================
# BUILD THE SAME SEQUENCES AS THE LSTM
# ============================================================

def build_sequences(df):

    print("\nConstructing fixed 30-minute timelines...")

    all_indices = []
    all_targets = []
    all_labels = []
    all_target_times = []
    all_persistence = []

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

        print(f"{station}: {n:,} observations")

        if n < LOOKBACK:
            global_offset += n
            continue

        # pandas may store timezone-aware datetimes at microsecond
        # resolution. Normalize explicitly because offsets below are ns.
        times = (
            group["observation_time"]
            .dt.as_unit("ns")
            .astype("int64")
            .to_numpy()
        )

        slot_times = (
            times[:, None] - offsets[None, :]
        )

        local_indices = (
            np.searchsorted(
                times,
                slot_times,
                side="right",
            ) - 1
        )

        valid_indices = np.all(
            local_indices >= 0,
            axis=1,
        )

        safe_indices = np.maximum(
            local_indices, 0
        )

        ages = (
            slot_times - times[safe_indices]
        )

        valid_age = np.all(
            (ages >= 0) &
            (ages <= max_age_ns),
            axis=1,
        )

        valid_windows = valid_indices & valid_age

        valid_windows[:LOOKBACK - 1] = False

        valid_ends = np.flatnonzero(
            valid_windows
        )

        if len(valid_ends) == 0:
            print("  Valid sequences: 0")
            global_offset += n
            continue

        selected_indices = (
            local_indices[valid_ends] + global_offset
        ).astype(np.int32)

        all_indices.append(selected_indices)

        all_targets.append(
            group["target_visibility_m"]
            .to_numpy(dtype=np.float32)[valid_ends]
        )

        all_labels.append(
            group["target_low_visibility"]
            .to_numpy(dtype=np.float32)[valid_ends]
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
                valid_ends
            ].reset_index(drop=True)
        )

        all_persistence.append(
            group["current_visibility_m"]
            .to_numpy(dtype=np.float32)[valid_ends]
        )

        print(
            f"  Valid sequences: {len(valid_ends):,}"
        )

        global_offset += n

    if not all_indices:
        raise ValueError("No valid sequences generated.")

    sequence_indices = np.concatenate(
        all_indices,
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

    return (
        sequence_indices,
        targets,
        labels,
        target_times,
        persistence,
    )


# ============================================================
# LOAD AND PREPARE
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

    print("Rows:", f"{len(df):,}")

    (
        sequence_indices,
        targets,
        labels,
        target_times,
        persistence,
    ) = build_sequences(df)

    train_mask = target_times < TRAIN_END

    val_mask = (
        (target_times >= TRAIN_END) &
        (target_times < VALID_END)
    )

    test_mask = target_times >= VALID_END

    print("\nCHRONOLOGICAL SPLIT")
    print("Train:", f"{train_mask.sum():,}")
    print("Validation:", f"{val_mask.sum():,}")
    print("Test:", f"{test_mask.sum():,}")

    if not train_mask.any() or not val_mask.any() or not test_mask.any():
        raise ValueError("A chronological split is empty.")

    # Impute using training-period statistics only.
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
            "Entirely missing training features: "
            + str(medians[medians.isna()].index.tolist())
        )

    numeric = (
        df[FEATURES]
        .replace([np.inf, -np.inf], np.nan)
        .fillna(medians)
    )

    # Trees do not need StandardScaler.
    X = numeric.to_numpy(
        dtype=np.float32
    )

    print("\nFeature matrix:", X.shape)
    print("Sequence count:", f"{len(sequence_indices):,}")

    return {
        "X": X,
        "indices": sequence_indices,
        "targets": targets,
        "labels": labels,
        "target_times": target_times,
        "persistence": persistence,
        "train_mask": train_mask,
        "val_mask": val_mask,
        "test_mask": test_mask,
        "medians": medians,
    }


# ============================================================
# CONVERT SEQUENCES INTO XGBOOST FEATURES
# ============================================================

def make_matrix(X, sequence_indices, mask, name):

    selected = sequence_indices[mask]

    print(
        f"\nBuilding {name} matrix: "
        f"{len(selected):,} samples..."
    )

    # Shape: samples x 12 x 15
    # Flatten to samples x 180.
    matrix = X[selected].reshape(
        len(selected),
        LOOKBACK * len(FEATURES),
    )

    print("Matrix shape:", matrix.shape)

    return np.ascontiguousarray(
        matrix,
        dtype=np.float32,
    )


# ============================================================
# METRICS
# ============================================================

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
# MAIN
# ============================================================

def main():

    print("\nFOGROUTE XGBOOST — 30 MINUTE FORECAST")
    print("=" * 65)

    data = prepare_data()

    X = data["X"]
    indices = data["indices"]

    train_mask = data["train_mask"]
    val_mask = data["val_mask"]
    test_mask = data["test_mask"]

    targets = data["targets"]
    labels = data["labels"]

    # Build training and validation matrices.
    X_train = make_matrix(
        X, indices, train_mask, "training"
    )

    X_val = make_matrix(
        X, indices, val_mask, "validation"
    )

    y_train_reg = np.log1p(
        np.maximum(targets[train_mask], 0)
    )

    y_val_reg = np.log1p(
        np.maximum(targets[val_mask], 0)
    )

    y_train_cls = labels[train_mask]
    y_val_cls = labels[val_mask]

    # ========================================================
    # REGRESSION MODEL
    # ========================================================

    print("\nTRAINING VISIBILITY REGRESSION MODEL")
    print("-" * 60)

    dtrain_reg = xgb.DMatrix(
        X_train,
        label=y_train_reg,
    )

    dval_reg = xgb.DMatrix(
        X_val,
        label=y_val_reg,
    )

    del X_train
    gc.collect()

    regression_params = {
        "objective": "reg:squarederror",
        "eval_metric": "mae",
        "tree_method": "hist",
        "max_depth": 6,
        "eta": 0.05,
        "subsample": 0.8,
        "colsample_bytree": 0.8,
        "min_child_weight": 10,
        "lambda": 5.0,
        "alpha": 0.1,
        "max_bin": 128,
        "seed": SEED,
        "nthread": 4,
    }

    start = time.time()

    regression_model = xgb.train(
        params=regression_params,
        dtrain=dtrain_reg,
        num_boost_round=MAX_BOOST_ROUNDS,
        evals=[
            (dtrain_reg, "train"),
            (dval_reg, "validation"),
        ],
        early_stopping_rounds=EARLY_STOPPING_ROUNDS,
        verbose_eval=25,
    )

    print(
        "\nRegression training time:",
        round(time.time() - start, 1),
        "seconds",
    )

    print(
        "Best regression iteration:",
        regression_model.best_iteration,
    )

    # ========================================================
    # CLASSIFICATION MODEL
    # ========================================================

    print("\nTRAINING LOW-VISIBILITY CLASSIFIER")
    print("-" * 60)

    dtrain_cls = xgb.DMatrix(
        dtrain_reg.get_data(),
        label=y_train_cls,
    )

    dval_cls = xgb.DMatrix(
        dval_reg.get_data(),
        label=y_val_cls,
    )

    # Use a class-weighted logistic objective.
    positives = y_train_cls.sum()
    negatives = len(y_train_cls) - positives

    scale_pos_weight = (
        negatives / max(positives, 1)
    )

    classification_params = {
        "objective": "binary:logistic",
        "eval_metric": "aucpr",
        "tree_method": "hist",
        "max_depth": 6,
        "eta": 0.05,
        "subsample": 0.8,
        "colsample_bytree": 0.8,
        "min_child_weight": 10,
        "lambda": 5.0,
        "alpha": 0.1,
        "max_bin": 128,
        "scale_pos_weight": scale_pos_weight,
        "seed": SEED,
        "nthread": 4,
    }

    start = time.time()

    classification_model = xgb.train(
        params=classification_params,
        dtrain=dtrain_cls,
        num_boost_round=MAX_BOOST_ROUNDS,
        evals=[
            (dtrain_cls, "train"),
            (dval_cls, "validation"),
        ],
        early_stopping_rounds=EARLY_STOPPING_ROUNDS,
        verbose_eval=25,
    )

    print(
        "\nClassification training time:",
        round(time.time() - start, 1),
        "seconds",
    )

    print(
        "Best classification iteration:",
        classification_model.best_iteration,
    )

    # ========================================================
    # TEST SET
    # ========================================================

    print("\nEVALUATING TEST SET")
    print("-" * 60)

    # Free training and validation matrices before building test.
    del dtrain_reg, dval_reg, dtrain_cls, dval_cls
    gc.collect()

    X_test = make_matrix(
        X, indices, test_mask, "test"
    )

    dtest = xgb.DMatrix(X_test)

    del X_test, X
    gc.collect()

    regression_pred_log = regression_model.predict(
        dtest,
        iteration_range=(
            0,
            regression_model.best_iteration + 1,
        ),
    )

    classification_prob = classification_model.predict(
        dtest,
        iteration_range=(
            0,
            classification_model.best_iteration + 1,
        ),
    )

    regression_pred = np.maximum(
        np.expm1(regression_pred_log),
        0,
    )

    actual = targets[test_mask]
    actual_labels = labels[test_mask]

    persistence = data["persistence"][test_mask]

    # ========================================================
    # RESULTS
    # ========================================================

    metrics = regression_metrics(
        actual,
        regression_pred,
    )

    metrics.update(
        regression_metrics(
            actual,
            persistence,
            prefix="persistence_",
        )
    )

    predicted_binary = (
        classification_prob >= 0.5
    ).astype(int)

    metrics.update({
        "classification_precision": precision_score(
            actual_labels,
            predicted_binary,
            zero_division=0,
        ),
        "classification_recall": recall_score(
            actual_labels,
            predicted_binary,
            zero_division=0,
        ),
        "classification_f1": f1_score(
            actual_labels,
            predicted_binary,
            zero_division=0,
        ),
        "classification_pr_auc": average_precision_score(
            actual_labels,
            classification_prob,
        ),
        "classification_roc_auc": roc_auc_score(
            actual_labels,
            classification_prob,
        ),
        "classification_brier": brier_score_loss(
            actual_labels,
            classification_prob,
        ),
        "test_sequences": len(actual),
        "lookback_hours": 6,
        "forecast_horizon_minutes": 30,
        "regression_best_iteration": regression_model.best_iteration,
        "classification_best_iteration": classification_model.best_iteration,
    })

    print("\nFINAL TEST RESULTS")
    print("=" * 60)

    for key, value in metrics.items():

        if isinstance(value, (float, np.floating)):
            print(f"{key}: {value:.5f}")
        else:
            print(f"{key}: {value}")

    # ========================================================
    # SAVE MODELS
    # ========================================================

    regression_path = (
        MODEL_DIR / "xgboost_30m_regression.json"
    )

    classification_path = (
        MODEL_DIR / "xgboost_30m_classification.json"
    )

    regression_model.save_model(
        str(regression_path)
    )

    classification_model.save_model(
        str(classification_path)
    )

    # ========================================================
    # SAVE METRICS AND TEST PREDICTIONS
    # ========================================================

    metrics_path = (
        RESULT_DIR / "xgboost_30m_test.csv"
    )

    pd.DataFrame([metrics]).to_csv(
        metrics_path,
        index=False,
    )

    predictions_path = (
        RESULT_DIR / "xgboost_30m_predictions.csv"
    )

    test_target_times = (
        data["target_times"][test_mask]
        .reset_index(drop=True)
    )

    pd.DataFrame({
        "target_time": test_target_times,
        "actual_visibility_m": actual,
        "xgboost_visibility_m": regression_pred,
        "persistence_visibility_m": persistence,
        "actual_low_visibility": actual_labels,
        "xgboost_low_visibility_score": classification_prob,
    }).to_csv(
        predictions_path,
        index=False,
    )

    print("\nSAVED")
    print("Regression model:", regression_path)
    print("Classification model:", classification_path)
    print("Metrics:", metrics_path)
    print("Predictions:", predictions_path)

    print("\nXGBOOST TRAINING COMPLETE.")


if __name__ == "__main__":
    main()
