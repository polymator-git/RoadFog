
from pathlib import Path
import time
import warnings

import joblib
import numpy as np
import pandas as pd

from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.linear_model import LogisticRegression
from sklearn.ensemble import (
    RandomForestClassifier,
    RandomForestRegressor,
    HistGradientBoostingClassifier,
    HistGradientBoostingRegressor,
)
from sklearn.metrics import (
    accuracy_score,
    precision_score,
    recall_score,
    f1_score,
    average_precision_score,
    roc_auc_score,
    brier_score_loss,
    mean_absolute_error,
    mean_squared_error,
)

from xgboost import XGBClassifier, XGBRegressor


warnings.filterwarnings("ignore", category=FutureWarning)


# ---------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent

DATA_FILE = (
    BASE_DIR / "data" / "processed" /
    "training" / "fog_training_dataset.csv"
)

MODEL_DIR = BASE_DIR / "models" / "trained"
MODEL_DIR.mkdir(parents=True, exist_ok=True)

METRICS_DIR = BASE_DIR / "data" / "processed" / "model_results"
METRICS_DIR.mkdir(parents=True, exist_ok=True)

TRAIN_END = pd.Timestamp("2022-01-01", tz="UTC")
VALIDATION_END = pd.Timestamp("2024-01-01", tz="UTC")


# Features available at prediction time.
# mslp is excluded because it is almost entirely missing.

NUMERIC_FEATURES = [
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

TARGET_CLASS = "target_low_visibility"
TARGET_REGRESSION = "target_visibility_m"


# ---------------------------------------------------------
# LOAD AND PREPARE DATA
# ---------------------------------------------------------

def load_dataset():

    print("Loading dataset...")

    df = pd.read_csv(DATA_FILE)

    df["observation_time"] = pd.to_datetime(
        df["observation_time"],
        utc=True,
    )

    df["target_time"] = (
        df["observation_time"]
        + pd.to_timedelta(df["lead_minutes"], unit="m")
    )

    # Encode station as categorical one-hot features.
    station_features = pd.get_dummies(
        df["station"],
        prefix="station",
        dtype=int,
    )

    X = pd.concat(
        [
            df[NUMERIC_FEATURES].reset_index(drop=True),
            station_features.reset_index(drop=True),
        ],
        axis=1,
    )

    y_class = df[TARGET_CLASS].astype(int)
    y_reg = df[TARGET_REGRESSION].astype(float)

    # Split using BOTH observation and target times.
    # This prevents a training label from crossing into
    # the validation period.

    train_mask = (
        (df["observation_time"] < TRAIN_END)
        & (df["target_time"] < TRAIN_END)
    )

    validation_mask = (
        (df["observation_time"] >= TRAIN_END)
        & (df["observation_time"] < VALIDATION_END)
        & (df["target_time"] < VALIDATION_END)
    )

    test_mask = (
        df["observation_time"] >= VALIDATION_END
    )

    splits = {
        "train": train_mask,
        "validation": validation_mask,
        "test": test_mask,
    }

    for name, mask in splits.items():
        print(f"{name}: {mask.sum():,} rows")

    return X, y_class, y_reg, splits


# ---------------------------------------------------------
# CLASSIFICATION METRICS
# ---------------------------------------------------------

def classification_metrics(name, y_true, probabilities):

    predictions = (probabilities >= 0.5).astype(int)

    return {
        "model": name,
        "accuracy": accuracy_score(y_true, predictions),
        "precision": precision_score(
            y_true, predictions, zero_division=0
        ),
        "recall": recall_score(
            y_true, predictions, zero_division=0
        ),
        "f1": f1_score(
            y_true, predictions, zero_division=0
        ),
        "pr_auc": average_precision_score(
            y_true, probabilities
        ),
        "roc_auc": roc_auc_score(
            y_true, probabilities
        ),
        "brier_score": brier_score_loss(
            y_true, probabilities
        ),
    }


# ---------------------------------------------------------
# REGRESSION METRICS
# ---------------------------------------------------------

def regression_metrics(name, y_true, predictions):

    return {
        "model": name,
        "mae_metres": mean_absolute_error(
            y_true, predictions
        ),
        "rmse_metres": np.sqrt(
            mean_squared_error(y_true, predictions)
        ),
    }


# ---------------------------------------------------------
# MODEL PIPELINES
# ---------------------------------------------------------

def make_logistic():

    return Pipeline([
        ("imputer", SimpleImputer(strategy="median")),
        ("scaler", StandardScaler()),
        ("model", LogisticRegression(
            max_iter=500,
            class_weight="balanced",
            solver="lbfgs",
        )),
    ])


def make_random_forest_classifier():

    return Pipeline([
        ("imputer", SimpleImputer(strategy="median")),
        ("model", RandomForestClassifier(
            n_estimators=120,
            max_depth=18,
            min_samples_leaf=5,
            max_samples=0.7,
            bootstrap=True,
            class_weight="balanced_subsample",
            n_jobs=-1,
            random_state=42,
        )),
    ])


def make_xgb_classifier(scale_pos_weight):

    return Pipeline([
        ("imputer", SimpleImputer(strategy="median")),
        ("model", XGBClassifier(
            n_estimators=350,
            max_depth=7,
            learning_rate=0.05,
            subsample=0.8,
            colsample_bytree=0.8,
            scale_pos_weight=scale_pos_weight,
            objective="binary:logistic",
            eval_metric="logloss",
            tree_method="hist",
            n_jobs=-1,
            random_state=42,
        )),
    ])


def make_hist_classifier():

    return Pipeline([
        ("imputer", SimpleImputer(strategy="median")),
        ("model", HistGradientBoostingClassifier(
            max_iter=250,
            max_leaf_nodes=31,
            learning_rate=0.08,
            l2_regularization=1.0,
            random_state=42,
        )),
    ])


def make_random_forest_regressor():

    return Pipeline([
        ("imputer", SimpleImputer(strategy="median")),
        ("model", RandomForestRegressor(
            n_estimators=120,
            max_depth=18,
            min_samples_leaf=5,
            max_samples=0.7,
            bootstrap=True,
            n_jobs=-1,
            random_state=42,
        )),
    ])


def make_xgb_regressor():

    return Pipeline([
        ("imputer", SimpleImputer(strategy="median")),
        ("model", XGBRegressor(
            n_estimators=350,
            max_depth=7,
            learning_rate=0.05,
            subsample=0.8,
            colsample_bytree=0.8,
            objective="reg:squarederror",
            tree_method="hist",
            n_jobs=-1,
            random_state=42,
        )),
    ])


def make_hist_regressor():

    return Pipeline([
        ("imputer", SimpleImputer(strategy="median")),
        ("model", HistGradientBoostingRegressor(
            max_iter=250,
            max_leaf_nodes=31,
            learning_rate=0.08,
            l2_regularization=1.0,
            random_state=42,
        )),
    ])


# ---------------------------------------------------------
# TRAIN AND EVALUATE CLASSIFIERS
# ---------------------------------------------------------

def train_classifiers(
    X_train, y_train, X_val, y_val
):

    print("\n===================================")
    print("CLASSIFICATION BENCHMARK")
    print("===================================")

    positive = int(y_train.sum())
    negative = len(y_train) - positive
    scale_pos_weight = negative / max(positive, 1)

    models = {
        "Logistic Regression": make_logistic(),
        "Random Forest": make_random_forest_classifier(),
        "XGBoost": make_xgb_classifier(scale_pos_weight),
        "HistGradientBoosting": make_hist_classifier(),
    }

    results = []

    for name, model in models.items():

        print(f"\nTraining {name}...")
        start = time.time()

        model.fit(X_train, y_train)

        elapsed = time.time() - start

        probabilities = model.predict_proba(X_val)[:, 1]

        metrics = classification_metrics(
            name, y_val, probabilities
        )

        metrics["training_seconds"] = round(elapsed, 2)
        results.append(metrics)

        joblib.dump(
            model,
            MODEL_DIR / f"{name.lower().replace(' ', '_')}_classifier.pkl",
        )

        print(
            f"F1: {metrics['f1']:.4f} | "
            f"PR-AUC: {metrics['pr_auc']:.4f} | "
            f"Recall: {metrics['recall']:.4f} | "
            f"Time: {elapsed:.1f}s"
        )

    # Persistence baseline:
    # Assume next-hour visibility equals current visibility.
    persistence_probabilities = (
        X_val["current_visibility_m"].values < 1000
    ).astype(float)

    persistence_metrics = classification_metrics(
        "Persistence Baseline",
        y_val,
        persistence_probabilities,
    )

    results.append(persistence_metrics)

    return pd.DataFrame(results)


# ---------------------------------------------------------
# TRAIN AND EVALUATE REGRESSORS
# ---------------------------------------------------------

def train_regressors(
    X_train, y_train, X_val, y_val
):

    print("\n===================================")
    print("REGRESSION BENCHMARK")
    print("===================================")

    models = {
        "Random Forest": make_random_forest_regressor(),
        "XGBoost": make_xgb_regressor(),
        "HistGradientBoosting": make_hist_regressor(),
    }

    results = []

    for name, model in models.items():

        print(f"\nTraining {name}...")
        start = time.time()

        model.fit(X_train, y_train)

        elapsed = time.time() - start

        predictions = model.predict(X_val)

        metrics = regression_metrics(
            name, y_val, predictions
        )

        metrics["training_seconds"] = round(elapsed, 2)
        results.append(metrics)

        joblib.dump(
            model,
            MODEL_DIR / f"{name.lower().replace(' ', '_')}_regressor.pkl",
        )

        print(
            f"MAE: {metrics['mae_metres']:.2f} m | "
            f"RMSE: {metrics['rmse_metres']:.2f} m | "
            f"Time: {elapsed:.1f}s"
        )

    # Persistence regression baseline.
    persistence_predictions = (
        X_val["current_visibility_m"].values
    )

    results.append(
        regression_metrics(
            "Persistence Baseline",
            y_val,
            persistence_predictions,
        )
    )

    return pd.DataFrame(results)


# ---------------------------------------------------------
# MAIN
# ---------------------------------------------------------

def main():

    X, y_class, y_reg, splits = load_dataset()

    train_mask = splits["train"]
    val_mask = splits["validation"]

    X_train = X.loc[train_mask]
    X_val = X.loc[val_mask]

    y_class_train = y_class.loc[train_mask]
    y_class_val = y_class.loc[val_mask]

    y_reg_train = y_reg.loc[train_mask]
    y_reg_val = y_reg.loc[val_mask]

    print("\nTraining examples:", len(X_train))
    print("Validation examples:", len(X_val))

    print(
        "Training low-visibility rate:",
        round(y_class_train.mean() * 100, 2), "%"
    )

    print(
        "Validation low-visibility rate:",
        round(y_class_val.mean() * 100, 2), "%"
    )

    classification_results = train_classifiers(
        X_train,
        y_class_train,
        X_val,
        y_class_val,
    )

    regression_results = train_regressors(
        X_train,
        y_reg_train,
        X_val,
        y_reg_val,
    )

    classification_results.to_csv(
        METRICS_DIR / "classification_results.csv",
        index=False,
    )

    regression_results.to_csv(
        METRICS_DIR / "regression_results.csv",
        index=False,
    )

    print("\n===================================")
    print("CLASSIFICATION RESULTS")
    print("===================================")

    print(
        classification_results
        .sort_values("pr_auc", ascending=False)
        .to_string(index=False)
    )

    print("\n===================================")
    print("REGRESSION RESULTS")
    print("===================================")

    print(
        regression_results
        .sort_values("mae_metres")
        .to_string(index=False)
    )

    print("\nModels saved to:", MODEL_DIR)
    print("Metrics saved to:", METRICS_DIR)


if __name__ == "__main__":
    main()
