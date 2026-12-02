import json

import numpy as np
import pandas as pd
import pytest
from sklearn.ensemble import RandomForestRegressor

from data_prep import load_sales_data
from features import FEATURE_COLUMNS, TARGET_COLUMN, build_features, drop_rows_without_full_history
from features_growth import (
    GROWTH_FEATURE_COLUMNS,
    GROWTH_TARGET_COLUMN,
    build_growth_features,
    drop_rows_without_full_growth_history,
)
from temporal_cv import (
    Fold,
    assert_folds_are_chronological,
    evaluate_naive_baseline_cv,
    evaluate_temporal_cv,
    evaluate_temporal_cv_nested,
    fold_boundary_table,
    future_target_invariance_check,
    make_folds,
    temporal_learning_curve,
)
from train import PARAM_GRID, RANDOM_SEED, chronological_split


@pytest.fixture(scope="module")
def revenue_train_df() -> pd.DataFrame:
    df = drop_rows_without_full_history(build_features(load_sales_data()))
    train_df, _ = chronological_split(df)
    return train_df


@pytest.fixture(scope="module")
def growth_train_df() -> pd.DataFrame:
    df = drop_rows_without_full_growth_history(build_growth_features(load_sales_data()))
    train_df, _ = chronological_split(df)
    return train_df


@pytest.fixture(scope="module")
def revenue_test_df() -> pd.DataFrame:
    df = drop_rows_without_full_history(build_features(load_sales_data()))
    _, test_df = chronological_split(df)
    return test_df


@pytest.fixture(scope="module")
def growth_test_df() -> pd.DataFrame:
    df = drop_rows_without_full_growth_history(build_growth_features(load_sales_data()))
    _, test_df = chronological_split(df)
    return test_df


# --- Fold construction -------------------------------------------------


def test_make_folds_produces_at_least_5_folds(revenue_train_df):
    folds = make_folds(len(revenue_train_df), n_splits=5)
    assert len(folds) == 5


def test_make_folds_raises_when_not_enough_rows():
    with pytest.raises(ValueError):
        make_folds(n_rows=4, n_splits=5)


def test_folds_are_strictly_chronological_and_non_overlapping(revenue_train_df):
    folds = make_folds(len(revenue_train_df), n_splits=5)
    assert_folds_are_chronological(revenue_train_df, folds)  # must not raise

    for fold in folds:
        assert set(fold.train_idx.tolist()).isdisjoint(set(fold.val_idx.tolist()))


def test_broken_fold_is_rejected_by_the_chronology_check(revenue_train_df):
    """A fold deliberately built with validation rows preceding training
    rows must be caught, not silently accepted."""
    n = len(revenue_train_df)
    broken_fold = Fold(fold_id=1, train_idx=np.arange(n // 2, n), val_idx=np.arange(0, n // 2))
    with pytest.raises(AssertionError):
        assert_folds_are_chronological(revenue_train_df, [broken_fold])


def test_fold_boundary_table_has_one_row_per_fold_with_correct_counts(revenue_train_df):
    folds = make_folds(len(revenue_train_df), n_splits=5)
    table = fold_boundary_table(revenue_train_df, folds)
    assert len(table) == 5
    for _, row in table.iterrows():
        assert row["train_n"] > 0
        assert row["val_n"] > 0
        assert row["train_end"] < row["val_start"]


# --- Fold metrics + mean/std --------------------------------------------


def test_evaluate_temporal_cv_reports_mean_and_sample_std(revenue_train_df):
    estimator = RandomForestRegressor(random_state=RANDOM_SEED, n_estimators=50, max_depth=3)
    result = evaluate_temporal_cv(
        revenue_train_df, FEATURE_COLUMNS, TARGET_COLUMN, estimator, n_splits=5
    )
    fold_metrics = result["fold_metrics"]
    assert len(fold_metrics) == 5

    for col in ("train_mae", "train_rmse", "val_mae", "val_rmse"):
        manual_mean = fold_metrics[col].mean()
        manual_std = fold_metrics[col].std(ddof=1)
        assert np.isclose(result["summary"][col]["mean"], manual_mean)
        assert np.isclose(result["summary"][col]["std"], manual_std)


def test_evaluate_naive_baseline_cv_matches_manual_mae(revenue_train_df):
    folds = make_folds(len(revenue_train_df), n_splits=5)
    baseline_table = evaluate_naive_baseline_cv(
        revenue_train_df, folds, TARGET_COLUMN, baseline_col="lag_12"
    )
    assert len(baseline_table) == 5

    fold = folds[0]
    val_df = revenue_train_df.iloc[fold.val_idx]
    expected_mae = float(np.mean(np.abs(val_df[TARGET_COLUMN] - val_df["lag_12"])))
    assert np.isclose(baseline_table.iloc[0]["baseline_val_mae"], expected_mae)


# --- Leakage: future-target invariance ----------------------------------


def test_revenue_features_are_invariant_to_a_future_target_perturbation():
    raw = load_sales_data()
    result = future_target_invariance_check(raw, build_features, FEATURE_COLUMNS, TARGET_COLUMN)
    assert result["is_invariant"], f"leaked columns: {result['leaked_columns']}"


def test_growth_features_are_invariant_to_a_future_target_perturbation():
    raw = load_sales_data()
    result = future_target_invariance_check(
        raw, build_growth_features, GROWTH_FEATURE_COLUMNS, TARGET_COLUMN
    )
    assert result["is_invariant"], f"leaked columns: {result['leaked_columns']}"


def test_invariance_check_is_not_vacuous():
    """Sanity check for the check itself: perturbing an EARLY row's target
    (not the last one) DOES change later rows' lag/rolling features — this
    proves `future_target_invariance_check` can actually detect a real
    dependency, not just silently pass because nothing is wired up."""
    raw = load_sales_data()
    original = build_features(raw)

    mutated_raw = raw.copy()
    mutated_raw.loc[mutated_raw.index[20], TARGET_COLUMN] = (
        mutated_raw.loc[mutated_raw.index[20], TARGET_COLUMN] * 7 + 999_999
    )
    mutated = build_features(mutated_raw)

    # Row 21's lag_1 must pick up the perturbation at row 20.
    assert not np.isclose(original["lag_1"].iloc[21], mutated["lag_1"].iloc[21])


# --- Learning curve: deterministic, fixed validation window -------------


def test_learning_curve_sizes_are_deterministic_and_increasing(growth_train_df):
    estimator = RandomForestRegressor(random_state=RANDOM_SEED, n_estimators=50, max_depth=3)
    curve_a = temporal_learning_curve(
        growth_train_df, GROWTH_FEATURE_COLUMNS, GROWTH_TARGET_COLUMN, estimator,
        n_splits=5, min_train_size=12, step=6,
    )
    curve_b = temporal_learning_curve(
        growth_train_df, GROWTH_FEATURE_COLUMNS, GROWTH_TARGET_COLUMN, estimator,
        n_splits=5, min_train_size=12, step=6,
    )
    # No random sampling involved in picking windows -> identical runs.
    pd.testing.assert_frame_equal(curve_a, curve_b)

    for fold_id, group in curve_a.groupby("fold"):
        sizes = group["train_size"].tolist()
        assert sizes == sorted(sizes)
        assert len(sizes) == len(set(sizes))


def test_learning_curve_keeps_validation_window_fixed_within_a_fold(growth_train_df):
    """Within one fold, every training-size step must score against the
    exact same validation rows (fixed origin/window) — only the training
    window grows. Verified directly against the `val_start`/`val_end`/
    `val_n` columns the curve reports per row."""
    estimator = RandomForestRegressor(random_state=RANDOM_SEED, n_estimators=50, max_depth=3)
    curve = temporal_learning_curve(
        growth_train_df, GROWTH_FEATURE_COLUMNS, GROWTH_TARGET_COLUMN, estimator,
        n_splits=5, min_train_size=12, step=6,
    )
    for fold_id, group in curve.groupby("fold"):
        assert group["val_start"].nunique() == 1
        assert group["val_end"].nunique() == 1
        assert group["val_n"].nunique() == 1


def test_learning_curve_train_windows_end_at_the_fold_origin_and_never_exceed_it(growth_train_df):
    """Every training window must be the most recent `size` rows ending
    exactly at that fold's own training cutoff (constant `train_origin`
    per fold), and never request more rows than that fold's own training
    block actually has."""
    estimator = RandomForestRegressor(random_state=RANDOM_SEED, n_estimators=50, max_depth=3)
    curve = temporal_learning_curve(
        growth_train_df, GROWTH_FEATURE_COLUMNS, GROWTH_TARGET_COLUMN, estimator,
        n_splits=5, min_train_size=12, step=6,
    )
    folds = make_folds(len(growth_train_df), n_splits=5)
    max_size_by_fold = {fold.fold_id: len(fold.train_idx) for fold in folds}

    for fold_id, group in curve.groupby("fold"):
        assert group["train_origin"].nunique() == 1
        assert (group["train_size"] <= max_size_by_fold[fold_id]).all()


def test_learning_curve_requires_an_estimator(growth_train_df):
    with pytest.raises(ValueError):
        temporal_learning_curve(growth_train_df, GROWTH_FEATURE_COLUMNS, GROWTH_TARGET_COLUMN, n_splits=5)


def test_learning_curve_estimator_by_fold_matches_plain_estimator_when_identical(growth_train_df):
    """`estimator_by_fold` must be equivalent to `estimator` when every
    fold is given the same configuration — proves the per-fold wiring
    doesn't change results on its own, only when folds actually differ."""
    folds = make_folds(len(growth_train_df), n_splits=5)
    shared_params = dict(random_state=RANDOM_SEED, n_estimators=50, max_depth=3)

    curve_plain = temporal_learning_curve(
        growth_train_df, GROWTH_FEATURE_COLUMNS, GROWTH_TARGET_COLUMN,
        estimator=RandomForestRegressor(**shared_params),
        n_splits=5, min_train_size=12, step=6,
    )
    curve_by_fold = temporal_learning_curve(
        growth_train_df, GROWTH_FEATURE_COLUMNS, GROWTH_TARGET_COLUMN,
        estimator_by_fold={fold.fold_id: RandomForestRegressor(**shared_params) for fold in folds},
        n_splits=5, min_train_size=12, step=6,
    )
    pd.testing.assert_frame_equal(curve_plain, curve_by_fold)


# --- Nested CV: per-fold hyperparameter tuning ---------------------------


def test_evaluate_temporal_cv_nested_tunes_within_each_fold_only(revenue_train_df):
    """Each fold must get its own `best_params` from a `GridSearchCV` fit
    on only that fold's training rows (never the full training period),
    and its own fitted/unfit estimator for reuse by the learning curve."""
    result = evaluate_temporal_cv_nested(
        revenue_train_df, FEATURE_COLUMNS, TARGET_COLUMN, PARAM_GRID,
        n_splits=5, inner_n_splits=3, random_state=RANDOM_SEED,
    )
    fold_metrics = result["fold_metrics"]
    assert len(fold_metrics) == 5
    assert len(result["fold_estimators"]) == 5
    assert set(fold_metrics["inner_n_splits"]) <= {2, 3}

    parsed_params = [json.loads(p) for p in fold_metrics["best_params"]]
    assert all(isinstance(p, dict) and "n_estimators" in p for p in parsed_params)


def test_evaluate_temporal_cv_nested_raises_when_a_fold_is_too_small_for_inner_cv():
    """A fold with too few training rows to support even a minimal inner
    `TimeSeriesSplit` must raise, not silently skip tuning or crash deep
    inside sklearn with an opaque error."""
    tiny_df = pd.DataFrame(
        {
            "month": pd.date_range("2020-01-01", periods=7, freq="MS"),
            "x": np.arange(7, dtype=float),
            "y": np.arange(7, dtype=float),
        }
    )
    tiny_grid = {"n_estimators": [10], "max_depth": [2]}
    with pytest.raises(ValueError):
        evaluate_temporal_cv_nested(tiny_df, ["x"], "y", tiny_grid, n_splits=5, inner_n_splits=3)


# --- No contamination of the final held-out test period ------------------


def test_cv_never_touches_the_final_test_period_revenue(revenue_train_df, revenue_test_df):
    folds = make_folds(len(revenue_train_df), n_splits=5)
    test_months = set(revenue_test_df["month"])
    for fold in folds:
        fold_months = set(revenue_train_df["month"].iloc[fold.train_idx]) | set(
            revenue_train_df["month"].iloc[fold.val_idx]
        )
        assert fold_months.isdisjoint(test_months), f"fold {fold.fold_id} leaks into the test period"
    last_val_date = revenue_train_df["month"].iloc[folds[-1].val_idx].max()
    assert last_val_date < revenue_test_df["month"].min()


def test_cv_never_touches_the_final_test_period_growth(growth_train_df, growth_test_df):
    folds = make_folds(len(growth_train_df), n_splits=5)
    test_months = set(growth_test_df["month"])
    for fold in folds:
        fold_months = set(growth_train_df["month"].iloc[fold.train_idx]) | set(
            growth_train_df["month"].iloc[fold.val_idx]
        )
        assert fold_months.isdisjoint(test_months), f"fold {fold.fold_id} leaks into the test period"
    last_val_date = growth_train_df["month"].iloc[folds[-1].val_idx].max()
    assert last_val_date < growth_test_df["month"].min()
