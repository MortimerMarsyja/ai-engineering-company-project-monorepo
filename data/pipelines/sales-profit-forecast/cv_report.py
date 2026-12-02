"""Temporal cross-validation report: fold-date tables, per-fold train/val
MAE+RMSE (mean +/- std), leakage invariance checks, and the temporal
learning curve — written to `data/eval/` (tracked in git, unlike
`data/process/`, per that folder's own convention for evaluation
artifacts).

Run standalone: `.venv/bin/python cv_report.py` from this directory.

Scenario note: this evaluates the **walk-forward** regime (each fold's
validation rows use only already-realized, real past revenue for their
lag/rolling features — never a predicted value), matching `evaluate.py`'s
one-month-ahead test evaluation. The separate 12-month **recursive**
forecast (`forecast.py` / `pipeline.py`) is a materially different,
harder regime and is not what this report scores — see `README.md`.

Main metric: **MAE**, for two reasons specific to this project, documented
here since no company briefing exists for this pipeline's error costs
(the only briefing in this repo, `docs/company-briefing.md`, covers the
unrelated `weekly-location-performance` pipeline, not this one):
  1. It is the metric `evaluate_growth.select_best_model` already uses to
     pick among the three candidates — keeping the CV report's primary
     metric consistent with the metric that actually drives model
     selection in `pipeline.py`.
  2. No asymmetric cost of over- vs under-forecasting monthly revenue is
     stated anywhere in this repo, so there is no stated reason to prefer
     RMSE's extra penalty on large misses over MAE's robustness to them —
     both are reported in full for every fold either way.

Hyperparameters: tuned with **nested** CV — `evaluate_temporal_cv_nested`
re-runs `GridSearchCV` (with its own inner `TimeSeriesSplit`) *inside* each
of the 5 outer folds, using only that fold's own training rows, instead of
tuning once on the full training period and reusing one fixed
`best_params` for every fold (which would let an early fold's
hyperparameter choice be influenced by later data outside its own
training block — see `temporal_cv.evaluate_temporal_cv_nested`'s
docstring). Each fold's own `best_params` is kept in `fold_metrics`, not
averaged away.
"""

from __future__ import annotations

import json
from pathlib import Path

import _pathsetup  # noqa: F401

from data_prep import load_sales_data
from features import FEATURE_COLUMNS, TARGET_COLUMN, build_features, drop_rows_without_full_history
from features_growth import (
    GROWTH_FEATURE_COLUMNS,
    GROWTH_TARGET_COLUMN,
    build_growth_features,
    drop_rows_without_full_growth_history,
)
from temporal_cv import (
    aggregate_learning_curve,
    evaluate_naive_baseline_cv,
    evaluate_temporal_cv_nested,
    future_target_invariance_check,
    temporal_learning_curve,
)
from train import PARAM_GRID, RANDOM_SEED, chronological_split
from visualize import plot_temporal_learning_curve

REPO_ROOT = Path(__file__).resolve().parents[3]
EVAL_DIR = REPO_ROOT / "data" / "eval"
N_SPLITS = 5
INNER_N_SPLITS = 3


def run_cv_report() -> dict:
    raw = load_sales_data()

    revenue_df = drop_rows_without_full_history(build_features(raw))
    revenue_train, _ = chronological_split(revenue_df)
    revenue_cv = evaluate_temporal_cv_nested(
        revenue_train,
        FEATURE_COLUMNS,
        TARGET_COLUMN,
        PARAM_GRID,
        n_splits=N_SPLITS,
        inner_n_splits=INNER_N_SPLITS,
        random_state=RANDOM_SEED,
    )
    baseline_cv = evaluate_naive_baseline_cv(
        revenue_train, revenue_cv["folds"], TARGET_COLUMN, baseline_col="lag_12"
    )

    growth_df = drop_rows_without_full_growth_history(build_growth_features(raw))
    growth_train, _ = chronological_split(growth_df)
    growth_cv = evaluate_temporal_cv_nested(
        growth_train,
        GROWTH_FEATURE_COLUMNS,
        GROWTH_TARGET_COLUMN,
        PARAM_GRID,
        n_splits=N_SPLITS,
        inner_n_splits=INNER_N_SPLITS,
        random_state=RANDOM_SEED,
    )

    revenue_leak = future_target_invariance_check(raw, build_features, FEATURE_COLUMNS, TARGET_COLUMN)
    growth_leak = future_target_invariance_check(
        raw, build_growth_features, GROWTH_FEATURE_COLUMNS, TARGET_COLUMN
    )

    # Learning curve for the production/winning model (YoY-growth RandomForest
    # — see README "Second model: the growth model wins"). Each fold reuses
    # its OWN nested-CV-chosen hyperparameters at every training size within
    # that fold, rather than re-tuning per size (see `temporal_learning_curve`
    # docstring for why).
    curve_df = temporal_learning_curve(
        growth_train,
        GROWTH_FEATURE_COLUMNS,
        GROWTH_TARGET_COLUMN,
        estimator_by_fold=growth_cv["fold_estimators"],
        n_splits=N_SPLITS,
        min_train_size=24,
        step=6,
    )
    curve_agg = aggregate_learning_curve(curve_df, metric="mae")

    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    revenue_cv["fold_metrics"].to_csv(EVAL_DIR / "cv_fold_metrics_revenue.csv", index=False)
    growth_cv["fold_metrics"].to_csv(EVAL_DIR / "cv_fold_metrics_growth.csv", index=False)
    baseline_cv.to_csv(EVAL_DIR / "cv_fold_metrics_baseline.csv", index=False)
    curve_df.to_csv(EVAL_DIR / "learning_curve_values.csv", index=False)
    curve_agg.to_csv(EVAL_DIR / "learning_curve_aggregated.csv", index=False)

    summary = {
        "n_splits": N_SPLITS,
        "inner_n_splits": INNER_N_SPLITS,
        "hyperparameter_tuning": "nested (per-outer-fold GridSearchCV + inner TimeSeriesSplit)",
        "scenario": "walk_forward_one_month_ahead",
        "primary_metric": "mae",
        "std_definition": "sample standard deviation across folds (ddof=1)",
        "random_forest_revenue": {
            "best_params_by_fold": {
                int(fold): json.loads(params)
                for fold, params in zip(
                    revenue_cv["fold_metrics"]["fold"], revenue_cv["fold_metrics"]["best_params"]
                )
            },
            "cv_summary": revenue_cv["summary"],
            "leakage_check": revenue_leak,
        },
        "random_forest_growth": {
            "best_params_by_fold": {
                int(fold): json.loads(params)
                for fold, params in zip(
                    growth_cv["fold_metrics"]["fold"], growth_cv["fold_metrics"]["best_params"]
                )
            },
            "cv_summary": growth_cv["summary"],
            "leakage_check": growth_leak,
        },
        "seasonal_naive_baseline": {
            "val_mae": {
                "mean": float(baseline_cv["baseline_val_mae"].mean()),
                "std": float(baseline_cv["baseline_val_mae"].std(ddof=1)),
            },
            "val_rmse": {
                "mean": float(baseline_cv["baseline_val_rmse"].mean()),
                "std": float(baseline_cv["baseline_val_rmse"].std(ddof=1)),
            },
        },
        "learning_curve_model": "random_forest_growth",
    }
    (EVAL_DIR / "cv_summary.json").write_text(json.dumps(summary, indent=2))

    fig = plot_temporal_learning_curve(curve_agg, metric_label="MAE (YoY growth-rate ratio)", is_usd=False)
    fig.savefig(EVAL_DIR / "learning_curve.png", dpi=150)

    return {
        "revenue_cv": revenue_cv,
        "growth_cv": growth_cv,
        "baseline_cv": baseline_cv,
        "revenue_leak": revenue_leak,
        "growth_leak": growth_leak,
        "curve_df": curve_df,
        "curve_agg": curve_agg,
        "summary": summary,
    }


if __name__ == "__main__":
    results = run_cv_report()
    print("Revenue model CV fold table:")
    print(results["revenue_cv"]["fold_metrics"].to_string(index=False))
    print("\nGrowth model CV fold table:")
    print(results["growth_cv"]["fold_metrics"].to_string(index=False))
    print("\nBaseline CV fold table:")
    print(results["baseline_cv"].to_string(index=False))
    print("\nSummary (mean +/- std across folds, leakage checks):")
    print(json.dumps(results["summary"], indent=2))
    print(f"\nArtifacts written to {EVAL_DIR}")
