"""Temporal cross-validation reporting for the revenue/growth forecasters.

This dataset has exactly one row per month (`market` is constant — see
`data_prep.py`), so there is no multi-entity grain to group by: a
`TimeSeriesSplit` over positional row order is already a `TimeSeriesSplit`
over calendar order, one-to-one. The "split by common dates across
entities" requirement in the task does not apply here for that reason.

Every fold below refits a *cloned* estimator on that fold's own training
slice only. No transformation in this pipeline (lags, rolling means,
calendar encoding) is fit on data — they are a fixed function of each row's
own past (see `features.py`/`features_growth.py`), so there is nothing
beyond the estimator itself that could leak across folds.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import numpy as np
import pandas as pd
from sklearn.base import clone
from sklearn.ensemble import RandomForestRegressor
from sklearn.metrics import mean_absolute_error, mean_squared_error
from sklearn.model_selection import GridSearchCV, TimeSeriesSplit


@dataclass(frozen=True)
class Fold:
    fold_id: int
    train_idx: np.ndarray
    val_idx: np.ndarray


def make_folds(n_rows: int, n_splits: int = 5) -> list[Fold]:
    """Builds `n_splits` chronological folds via `TimeSeriesSplit`.

    Raises `ValueError` (never silently returns fewer/invalid folds) if
    `n_rows` cannot support `n_splits` splits with at least one row per
    validation block.
    """
    min_rows_needed = n_splits + 1
    if n_rows < min_rows_needed:
        raise ValueError(
            f"Cannot build {n_splits} valid chronological folds from {n_rows} rows "
            f"(need at least {min_rows_needed}). Reduce n_splits or provide more data."
        )
    tscv = TimeSeriesSplit(n_splits=n_splits)
    return [
        Fold(fold_id=i, train_idx=train_idx, val_idx=val_idx)
        for i, (train_idx, val_idx) in enumerate(tscv.split(np.arange(n_rows)), start=1)
    ]


def fold_boundary_table(df: pd.DataFrame, folds: list[Fold], date_col: str = "month") -> pd.DataFrame:
    """One row per fold: train/val date ranges and observation counts —
    the explicit audit table the task requires."""
    rows = []
    for fold in folds:
        train_dates = df[date_col].iloc[fold.train_idx]
        val_dates = df[date_col].iloc[fold.val_idx]
        rows.append(
            {
                "fold": fold.fold_id,
                "train_start": train_dates.min().date().isoformat(),
                "train_end": train_dates.max().date().isoformat(),
                "train_n": len(fold.train_idx),
                "val_start": val_dates.min().date().isoformat(),
                "val_end": val_dates.max().date().isoformat(),
                "val_n": len(fold.val_idx),
            }
        )
    return pd.DataFrame(rows)


def assert_folds_are_chronological(df: pd.DataFrame, folds: list[Fold], date_col: str = "month") -> None:
    """Raises `AssertionError` if any fold's train/val indices overlap, or
    if any fold's training dates do not all strictly precede its
    validation dates."""
    for fold in folds:
        overlap = set(fold.train_idx.tolist()) & set(fold.val_idx.tolist())
        assert not overlap, f"fold {fold.fold_id}: train/val index overlap {overlap}"
        train_max = df[date_col].iloc[fold.train_idx].max()
        val_min = df[date_col].iloc[fold.val_idx].min()
        assert train_max < val_min, (
            f"fold {fold.fold_id}: train_end {train_max.date()} is not strictly "
            f"before val_start {val_min.date()}"
        )


def evaluate_temporal_cv(
    df: pd.DataFrame,
    feature_cols: list[str],
    target_col: str,
    estimator,
    n_splits: int = 5,
    date_col: str = "month",
) -> dict:
    """Refits a clone of `estimator` on each fold's own training rows,
    scores train and validation MAE/RMSE, and reports mean +/- sample
    standard deviation (`ddof=1`) across folds.

    `df` must already be the *training* period only (test is handled by
    `train.chronological_split` upstream and never reaches this function).
    """
    folds = make_folds(len(df), n_splits)
    assert_folds_are_chronological(df, folds, date_col)

    boundary = fold_boundary_table(df, folds, date_col)
    records = []
    for fold in folds:
        train_df = df.iloc[fold.train_idx]
        val_df = df.iloc[fold.val_idx]

        model = clone(estimator)
        model.fit(train_df[feature_cols], train_df[target_col])
        train_pred = model.predict(train_df[feature_cols])
        val_pred = model.predict(val_df[feature_cols])

        y_train = train_df[target_col].to_numpy()
        y_val = val_df[target_col].to_numpy()
        records.append(
            {
                "fold": fold.fold_id,
                "train_mae": mean_absolute_error(y_train, train_pred),
                "train_rmse": mean_squared_error(y_train, train_pred) ** 0.5,
                "val_mae": mean_absolute_error(y_val, val_pred),
                "val_rmse": mean_squared_error(y_val, val_pred) ** 0.5,
            }
        )

    fold_metrics = boundary.merge(pd.DataFrame(records), on="fold")
    summary = {
        col: {"mean": float(fold_metrics[col].mean()), "std": float(fold_metrics[col].std(ddof=1))}
        for col in ("train_mae", "train_rmse", "val_mae", "val_rmse")
    }
    return {"fold_metrics": fold_metrics, "summary": summary, "folds": folds}


def evaluate_temporal_cv_nested(
    df: pd.DataFrame,
    feature_cols: list[str],
    target_col: str,
    param_grid: dict,
    n_splits: int = 5,
    inner_n_splits: int = 3,
    estimator_cls=RandomForestRegressor,
    random_state: int = 42,
    date_col: str = "month",
) -> dict:
    """Like `evaluate_temporal_cv`, but tunes hyperparameters *inside* each
    outer fold instead of reusing one hyperparameter choice tuned on the
    full training period for every fold.

    Reusing a single, globally-tuned `best_params` across every outer fold
    is itself a mild cross-fold leak: the global search's internal CV
    splits span the *entire* training period, so the chosen hyperparameters
    for an early fold (e.g. fold 1, validating 2018-2019) are already
    influenced by later data (e.g. 2022-2023) that fold's own validation
    window is supposed to be held out from. This function closes that gap:
    for each outer fold, `GridSearchCV` with its own inner `TimeSeriesSplit`
    is fit on *only* that fold's own training rows, so no outer fold's
    hyperparameter choice ever sees data from outside its own training
    block.

    Trade-off, stated rather than hidden: the earliest folds have very few
    training rows (as few as ~12-14 here), so `inner_n_splits` inner folds
    carved out of that is a small, noisy basis for a hyperparameter choice
    — those early-fold `best_params` are far less reliable than later
    folds' own (larger) search. Reported per fold (`best_params` column in
    `fold_metrics`) rather than averaged away, so that instability stays
    visible instead of being hidden behind a single global number.
    """
    folds = make_folds(len(df), n_splits)
    assert_folds_are_chronological(df, folds, date_col)

    boundary = fold_boundary_table(df, folds, date_col)
    records = []
    fold_estimators: dict[int, object] = {}

    for fold in folds:
        train_df = df.iloc[fold.train_idx]
        val_df = df.iloc[fold.val_idx]

        inner_splits = min(inner_n_splits, len(train_df) - 1)
        if inner_splits < 2:
            raise ValueError(
                f"fold {fold.fold_id}: only {len(train_df)} training rows — not enough "
                f"for an inner TimeSeriesSplit (need at least 3 training rows)."
            )

        inner_cv = TimeSeriesSplit(n_splits=inner_splits)
        search = GridSearchCV(
            estimator_cls(random_state=random_state),
            param_grid,
            cv=inner_cv,
            scoring="neg_mean_absolute_error",
        )
        search.fit(train_df[feature_cols], train_df[target_col])
        best_params = search.best_params_

        model = estimator_cls(random_state=random_state, **best_params)
        model.fit(train_df[feature_cols], train_df[target_col])
        fold_estimators[fold.fold_id] = estimator_cls(random_state=random_state, **best_params)

        train_pred = model.predict(train_df[feature_cols])
        val_pred = model.predict(val_df[feature_cols])
        y_train = train_df[target_col].to_numpy()
        y_val = val_df[target_col].to_numpy()

        records.append(
            {
                "fold": fold.fold_id,
                "inner_n_splits": inner_splits,
                "best_params": json.dumps(best_params, sort_keys=True),
                "train_mae": mean_absolute_error(y_train, train_pred),
                "train_rmse": mean_squared_error(y_train, train_pred) ** 0.5,
                "val_mae": mean_absolute_error(y_val, val_pred),
                "val_rmse": mean_squared_error(y_val, val_pred) ** 0.5,
            }
        )

    fold_metrics = boundary.merge(pd.DataFrame(records), on="fold")
    summary = {
        col: {"mean": float(fold_metrics[col].mean()), "std": float(fold_metrics[col].std(ddof=1))}
        for col in ("train_mae", "train_rmse", "val_mae", "val_rmse")
    }
    return {
        "fold_metrics": fold_metrics,
        "summary": summary,
        "folds": folds,
        "fold_estimators": fold_estimators,
    }


def evaluate_naive_baseline_cv(
    df: pd.DataFrame, folds: list[Fold], target_col: str, baseline_col: str
) -> pd.DataFrame:
    """Scores the seasonal-naive baseline (`baseline_col`, e.g. `lag_12`)
    on the exact same folds/validation windows as the model, so the
    comparison in the fold table is apples-to-apples. The baseline has no
    "training" step (it is a fixed lookup, not fit on data), so only
    validation-window error is reported.
    """
    rows = []
    for fold in folds:
        val_df = df.iloc[fold.val_idx]
        y_val = val_df[target_col].to_numpy()
        baseline_pred = val_df[baseline_col].to_numpy()
        rows.append(
            {
                "fold": fold.fold_id,
                "baseline_val_mae": mean_absolute_error(y_val, baseline_pred),
                "baseline_val_rmse": mean_squared_error(y_val, baseline_pred) ** 0.5,
            }
        )
    return pd.DataFrame(rows)


def future_target_invariance_check(
    raw_df: pd.DataFrame,
    build_features_fn,
    feature_cols: list[str],
    target_col: str,
    perturb_last_n: int = 1,
) -> dict:
    """Leakage audit required by the task: mutate the target value of the
    last `perturb_last_n` rows and rebuild features, then verify every
    earlier row's feature columns are bit-for-bit unchanged.

    Returns `{"is_invariant": bool, "leaked_columns": [...]}` instead of
    asserting directly, so a test can report exactly which column (if any)
    regressed into seeing the future.
    """
    original_features = build_features_fn(raw_df)

    mutated_raw = raw_df.copy()
    tail_idx = mutated_raw.index[-perturb_last_n:]
    mutated_raw.loc[tail_idx, target_col] = mutated_raw.loc[tail_idx, target_col] * 7 + 999_999
    mutated_features = build_features_fn(mutated_raw)

    unaffected_idx = original_features.index[:-perturb_last_n]
    cols_to_check = [c for c in feature_cols if c in original_features.columns]

    before = original_features.loc[unaffected_idx, cols_to_check].to_numpy(dtype=float)
    after = mutated_features.loc[unaffected_idx, cols_to_check].to_numpy(dtype=float)
    diff_mask = ~np.isclose(before, after, equal_nan=True)
    leaked_columns = [cols_to_check[j] for j in np.where(diff_mask.any(axis=0))[0]]

    return {"is_invariant": len(leaked_columns) == 0, "leaked_columns": leaked_columns}


def temporal_learning_curve(
    df: pd.DataFrame,
    feature_cols: list[str],
    target_col: str,
    estimator=None,
    *,
    estimator_by_fold: dict[int, object] | None = None,
    n_splits: int = 5,
    min_train_size: int = 24,
    step: int = 6,
    date_col: str = "month",
) -> pd.DataFrame:
    """Temporal learning curve, computed within each fold.

    Within a fold, the validation window and prediction origin are fixed
    (the fold's own `val_idx`); only the training window grows, as a
    deterministic, increasing sequence of sizes
    `min_train_size, min_train_size + step, ...` up to that fold's full
    training size (always included as the last point). Each window is the
    most recent `size` rows ending exactly at the fold's origin — never a
    random subset.

    Pass either `estimator` (one fixed, already-tuned configuration cloned
    and refit at every size/fold — hyperparameters never vary with size,
    isolating the training-size effect) or `estimator_by_fold` (a
    `{fold_id: estimator}` mapping, e.g. from
    `evaluate_temporal_cv_nested`'s `fold_estimators`, so each fold reuses
    its *own* nested-CV-chosen hyperparameters at every size within that
    fold, rather than re-tuning at every point — re-tuning per size would
    inject hyperparameter-search noise into what is meant to isolate the
    effect of training-set size alone).

    Returns a long-format DataFrame (`fold`, `train_size`, `train_mae`,
    `train_rmse`, `val_mae`, `val_rmse`) for `aggregate_learning_curve` to
    summarize across folds.
    """
    if estimator is None and estimator_by_fold is None:
        raise ValueError("Provide either `estimator` or `estimator_by_fold`.")

    folds = make_folds(len(df), n_splits)
    assert_folds_are_chronological(df, folds, date_col)

    rows = []
    for fold in folds:
        val_df = df.iloc[fold.val_idx]
        y_val = val_df[target_col].to_numpy()
        val_start = val_df[date_col].min().date().isoformat()
        val_end = val_df[date_col].max().date().isoformat()
        max_size = len(fold.train_idx)
        if max_size < min_train_size:
            continue

        sizes = list(range(min_train_size, max_size, step))
        if not sizes or sizes[-1] != max_size:
            sizes.append(max_size)

        fold_base_estimator = estimator_by_fold[fold.fold_id] if estimator_by_fold is not None else estimator

        for size in sizes:
            window_idx = fold.train_idx[-size:]
            train_df = df.iloc[window_idx]
            origin = df[date_col].iloc[window_idx[-1]].date().isoformat()

            model = clone(fold_base_estimator)
            model.fit(train_df[feature_cols], train_df[target_col])
            train_pred = model.predict(train_df[feature_cols])
            val_pred = model.predict(val_df[feature_cols])

            y_train = train_df[target_col].to_numpy()
            rows.append(
                {
                    "fold": fold.fold_id,
                    "train_size": size,
                    "train_origin": origin,
                    "val_start": val_start,
                    "val_end": val_end,
                    "val_n": len(fold.val_idx),
                    "train_mae": mean_absolute_error(y_train, train_pred),
                    "train_rmse": mean_squared_error(y_train, train_pred) ** 0.5,
                    "val_mae": mean_absolute_error(y_val, val_pred),
                    "val_rmse": mean_squared_error(y_val, val_pred) ** 0.5,
                }
            )

    return pd.DataFrame(rows)


def aggregate_learning_curve(curve_df: pd.DataFrame, metric: str = "mae") -> pd.DataFrame:
    """Aggregates `temporal_learning_curve`'s long-format output across
    folds, grouped by `train_size`: mean/std + the number of folds that
    reached that size (`n_folds`). Larger sizes are reached by fewer, later
    folds, so `n_folds` drops as `train_size` grows — read the std at the
    largest sizes with that in mind, it is backed by fewer folds.
    """
    grouped = curve_df.groupby("train_size")
    return grouped.agg(
        n_folds=("fold", "nunique"),
        train_mean=(f"train_{metric}", "mean"),
        train_std=(f"train_{metric}", "std"),
        val_mean=(f"val_{metric}", "mean"),
        val_std=(f"val_{metric}", "std"),
    ).reset_index()
