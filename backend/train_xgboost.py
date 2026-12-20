
from pathlib import Path
import gc
import json
import time
import warnings

import numpy as np
import pandas as pd
import xgboost as xgb

from sklearn.metrics import (
    accuracy_score, precision_score, recall_score, f1_score,
    average_precision_score, roc_auc_score, brier_score_loss,
    mean_absolute_error, mean_squared_error
)

warnings.filterwarnings("ignore")

BASE = Path(__file__).resolve().parent
DATA = BASE / "data/processed/training/fog_training_dataset.csv"
MODEL_DIR = BASE / "models/trained"
RESULT_DIR = BASE / "data/processed/final_results"

MODEL_DIR.mkdir(parents=True, exist_ok=True)
RESULT_DIR.mkdir(parents=True, exist_ok=True)

TRAIN_END = pd.Timestamp("2022-01-01", tz="UTC")
VALID_END = pd.Timestamp("2024-01-01", tz="UTC")
SEED = 42

FEATURES = [
    "lat", "lon", "current_visibility_m",
    "temperature_c", "dewpoint_c",
    "dewpoint_depression_c", "relh",
    "wind_speed_ms", "wind_u", "wind_v",
    "p01i", "hour_sin", "hour_cos",
    "day_sin", "day_cos"
]

CLASS_TARGET = "target_low_visibility"
REG_TARGET = "target_visibility_m"


def load_dataset():
    print("Loading dataset...")

    columns = [
        "station", "observation_time", "lead_minutes",
        CLASS_TARGET, REG_TARGET, *FEATURES
    ]

    df = pd.read_csv(DATA, usecols=columns)

    df["observation_time"] = pd.to_datetime(
        df["observation_time"], utc=True
    )

    df["target_time"] = (
        df["observation_time"]
        + pd.to_timedelta(df["lead_minutes"], unit="m")
    )

    stations = sorted(df["station"].dropna().astype(str).unique())

    train_mask = (
        (df["observation_time"] < TRAIN_END) &
        (df["target_time"] < TRAIN_END)
    )

    val_mask = (
        (df["observation_time"] >= TRAIN_END) &
        (df["observation_time"] < VALID_END) &
        (df["target_time"] < VALID_END)
    )

    test_mask = (
        (df["observation_time"] >= VALID_END) &
        df["target_time"].notna()
    )

    print(f"Training rows:   {train_mask.sum():,}")
    print(f"Validation rows: {val_mask.sum():,}")
    print(f"Test rows:       {test_mask.sum():,}")

    return df, stations, train_mask, val_mask, test_mask


def make_features(part, stations):
    numeric = part[FEATURES].reset_index(drop=True).astype(np.float32)

    categorical = pd.Categorical(
        part["station"].astype(str),
        categories=stations
    )

    dummies = pd.get_dummies(
        categorical,
        prefix="station",
        dtype=np.float32
    )

    result = pd.concat(
        [numeric, dummies.reset_index(drop=True)],
        axis=1
    )

    return result.astype(np.float32)


def classification_metrics(y, probabilities):
    predictions = (probabilities >= 0.5).astype(int)

    return {
        "accuracy": accuracy_score(y, predictions),
        "precision": precision_score(y, predictions, zero_division=0),
        "recall": recall_score(y, predictions, zero_division=0),
        "f1": f1_score(y, predictions, zero_division=0),
        "pr_auc": average_precision_score(y, probabilities),
        "roc_auc": roc_auc_score(y, probabilities),
        "brier_score": brier_score_loss(y, probabilities)
    }


def regression_metrics(y, predictions):
    predictions = np.maximum(predictions, 0)

    low = y < 1000
    dense = y < 500

    return {
        "mae_metres": mean_absolute_error(y, predictions),
        "rmse_metres": np.sqrt(mean_squared_error(y, predictions)),
        "low_visibility_mae": mean_absolute_error(
            y[low], predictions[low]
        ) if low.any() else np.nan,
        "dense_visibility_mae": mean_absolute_error(
            y[dense], predictions[dense]
        ) if dense.any() else np.nan
    }


def run_task(df, stations, train_mask, val_mask, test_mask, task):
    print(f"\n{'=' * 55}")
    print(f"TRAINING FINAL XGBOOST: {task.upper()}")
    print("=" * 55)

    target = CLASS_TARGET if task == "classification" else REG_TARGET

    valid_mask = df[target].notna()

    train = df.loc[train_mask & valid_mask]
    val = df.loc[val_mask & valid_mask]
    test = df.loc[test_mask & valid_mask]

    print("Preparing training features...")
    X_train = make_features(train, stations)
    y_train = train[target].to_numpy(dtype=np.float32)

    print("Preparing validation features...")
    X_val = make_features(val, stations)
    y_val = val[target].to_numpy(dtype=np.float32)

    feature_names = list(X_train.columns)

    dtrain = xgb.DMatrix(
        X_train, label=y_train,
        feature_names=feature_names, nthread=1
    )
    dval = xgb.DMatrix(
        X_val, label=y_val,
        feature_names=feature_names, nthread=1
    )

    del X_train, X_val
    gc.collect()

    params = {
        "tree_method": "hist",
        "device": "cpu",
        "max_bin": 128,
        "max_depth": 6,
        "eta": 0.05,
        "subsample": 0.8,
        "colsample_bytree": 0.8,
        "lambda": 1.0,
        "alpha": 0.0,
        "nthread": 1,
        "seed": SEED,
        "verbosity": 1
    }

    if task == "classification":
        params.update({
            "objective": "binary:logistic",
            "eval_metric": "logloss",
            "scale_pos_weight": (
                (len(y_train) - y_train.sum()) /
                max(y_train.sum(), 1)
            )
        })
    else:
        params.update({
            "objective": "reg:squarederror",
            "eval_metric": "rmse"
        })

    print("\nFinding best number of boosting rounds...")
    start = time.time()

    screening_model = xgb.train(
        params,
        dtrain,
        num_boost_round=300,
        evals=[(dval, "validation")],
        early_stopping_rounds=30,
        verbose_eval=25
    )

    best_rounds = screening_model.best_iteration + 1
    print(f"\nBest boosting rounds: {best_rounds}")

    del screening_model, dtrain, dval
    gc.collect()

    # Retrain using all data before the untouched test period.
    print("\nRetraining on full training + validation data...")

    trainval = df.loc[
        (train_mask | val_mask) & valid_mask
    ]

    X_trainval = make_features(trainval, stations)
    y_trainval = trainval[target].to_numpy(dtype=np.float32)

    dtrainval = xgb.DMatrix(
        X_trainval,
        label=y_trainval,
        feature_names=feature_names,
        nthread=1
    )

    del X_trainval, trainval
    gc.collect()

    start = time.time()

    final_model = xgb.train(
        params,
        dtrainval,
        num_boost_round=best_rounds,
        verbose_eval=False
    )

    print(f"Final training time: {time.time() - start:.1f}s")

    del dtrainval
    gc.collect()

    print("\nEvaluating on untouched test data...")

    X_test = make_features(test, stations)
    y_test = test[target].to_numpy(dtype=np.float32)

    dtest = xgb.DMatrix(
        X_test,
        feature_names=feature_names,
        nthread=1
    )

    predictions = final_model.predict(dtest)

    if task == "classification":
        metrics = classification_metrics(y_test, predictions)
    else:
        metrics = regression_metrics(y_test, predictions)

        # Compare against persistence: visibility stays unchanged.
        persistence = test["current_visibility_m"].to_numpy()
        persistence = np.maximum(persistence, 0)

        metrics["persistence_mae"] = mean_absolute_error(
            y_test, persistence
        )
        metrics["persistence_rmse"] = np.sqrt(
            mean_squared_error(y_test, persistence)
        )

    metrics["model"] = "XGBoost"
    metrics["task"] = task
    metrics["test_rows"] = len(y_test)
    metrics["best_rounds"] = best_rounds

    model_path = MODEL_DIR / f"xgboost_{task}.json"
    result_path = RESULT_DIR / f"xgboost_{task}_test.csv"

    final_model.save_model(str(model_path))

    pd.DataFrame([metrics]).to_csv(result_path, index=False)

    print("\nTEST RESULTS")
    for key, value in metrics.items():
        if isinstance(value, (float, np.floating)):
            print(f"{key}: {value:.5f}")
        else:
            print(f"{key}: {value}")

    print(f"\nSaved model: {model_path}")
    print(f"Saved metrics: {result_path}")

    del final_model, dtest, X_test, predictions
    gc.collect()


def main():
    print("FOGROUTE FINAL MODEL TRAINING")
    print("=" * 55)

    df, stations, train_mask, val_mask, test_mask = load_dataset()

    run_task(
        df, stations, train_mask, val_mask, test_mask,
        "classification"
    )

    gc.collect()

    run_task(
        df, stations, train_mask, val_mask, test_mask,
        "regression"
    )

    print("\nALL FINAL TRAINING COMPLETE.")


if __name__ == "__main__":
    main()
