# `sales-profit-forecast`

Monthly revenue forecasting pipeline for Brasaland, trained on
`data/raw/sales/brasaland_sales.csv` (see that folder's README for dataset
provenance). Two `RandomForestRegressor` models are trained and compared
against a seasonal-naive baseline: one predicting absolute `revenue_usd`
directly, one predicting the year-over-year growth rate and reconstructing
revenue from it. The growth model wins the comparison — see "Second model"
below — and is what `pipeline.py` forecasts with by default.

## Scope correction: revenue, not profit

This pipeline forecasts **`revenue_usd`**, not profit. The source CSV has
no cost/margin column, and this repo has no sales/transactions domain at
all today — only inventory in/outbound costs and menu-item list prices
(`services/api/app/models/{inbound,outbound,menu_item}.py`), which are a
different granularity (per-event/per-local) than this monthly/consolidated
dataset and can't be joined to it without a business decision on how.
Computing real profit would require either a cost column added to this
CSV's source, or joining it against a monthly cost aggregate (the
`weekly-location-performance` pipeline computes something adjacent at
weekly/per-local grain, not monthly/consolidated) — not done here to avoid
fabricating a profit number from mismatched data.

## Layout

| File | Role |
| --- | --- |
| `data_prep.py` | Load + validate `brasaland_sales.csv` (types, duplicates, monthly continuity, negative values). Raises `DataValidationError` rather than silently fixing a structural problem. |
| `features.py` | Calendar + lag/rolling features, built so month `t`'s features only ever see months `< t`. Excludes `covers_served`/`avg_ticket_usd` (leakage — see below). |
| `baseline.py` | Seasonal-naive baseline (`lag_12` = same month last year). |
| `train.py` | Absolute-revenue `RandomForestRegressor`, hyperparameters tuned via `GridSearchCV` + `TimeSeriesSplit` on the training period only. Saves the fitted model. |
| `features_growth.py` | Feature engineering for the YoY-growth model: growth target definition, growth-lag/rolling features (all past-only), and `reconstruct_revenue()`. |
| `train_growth.py` | YoY-growth `RandomForestRegressor` — same algorithm/tuning approach as `train.py`, different target/feature set. |
| `metrics.py` | MSE/RMSE/MAE/R²/WAPE + regression-adapted Gini and PSI, each with an explicit stated definition (see "Metrics" below). `K2 Score` is deliberately NOT computed — see below. |
| `evaluate.py` | One-month-ahead test-set evaluation, absolute-revenue model vs. baseline. |
| `evaluate_growth.py` | Same evaluation for the growth model (reconstructed to revenue first) + `select_best_model()`, the 3-way comparison rule. |
| `forecast.py` | 12-month **recursive** forecast beyond the known data, using the absolute-revenue model — a materially different, harder regime than `evaluate.py`'s one-month-ahead test (see its docstring). |
| `visualize.py` | The 7 requested charts plus a 3-way model comparison chart, each returning a `Figure` (never calls `plt.show()`). |
| `pipeline.py` | End-to-end orchestration: trains both models, compares them, forecasts with whichever wins, writes all artifacts to `data/process/sales-profit-forecast/`. |
| `temporal_cv.py` | Reusable temporal cross-validation primitives: `TimeSeriesSplit`-based fold construction, fold-date audit tables, nested per-fold hyperparameter tuning + train/val MAE+RMSE (`evaluate_temporal_cv_nested`), the future-target leakage invariance check, and the temporal learning curve. |
| `cv_report.py` | Runs `temporal_cv.py` end to end for both models (5 outer folds, 3 inner folds each) + the baseline, and writes the fold tables, leakage-check results, and the learning curve to `data/eval/` — see "Temporal cross-validation" below. |
| `build_notebook.py` | Generates and executes `sales_forecast_analysis.ipynb` (the analysis notebook deliverable) from embedded cell source. |
| `tests/` | Leakage checks (both models), data validation checks, metric unit tests, reconstruction-correctness check, temporal-CV checks (`test_temporal_cv.py`: fold chronology, nested per-fold tuning, leakage invariance, no test-period contamination, deterministic learning curve) — no DB/network, pure functions. |

## Running it

```bash
cd data/pipelines/sales-profit-forecast
uv sync   # once, installs this pipeline's own venv (pandas, scikit-learn, matplotlib, nbformat/nbclient)

.venv/bin/python pipeline.py              # full run: train, evaluate, forecast, plots, metrics.json
.venv/bin/python cv_report.py             # temporal CV report: fold tables, leakage checks, learning curve -> data/eval/
.venv/bin/python build_notebook.py        # regenerates the executed notebook
.venv/bin/python -m pytest tests/ -v      # 34 tests
```

This pipeline is fully standalone (reads only a local CSV, no database) —
unlike `weekly-location-performance`, it does **not** need `services/api`'s
virtualenv or `app.*` package.

## Algorithm choice: RandomForestRegressor

- Dataset is small (108 usable monthly rows after feature lags) — a model
  with many hyperparameters would be more likely to overfit than to add
  value.
- Revenue growth + seasonality are nonlinear in the engineered
  calendar/lag features; trees capture that without manual interaction terms.
- `feature_importances_` gives free explainability.
- Needs little tuning to get a reasonable result, which matters given this
  task's time budget and this dataset's limited ability to support an
  expensive search.
- No feature scaling is applied: `RandomForestRegressor` splits each
  feature independently on raw thresholds, so it is invariant to
  monotonic rescaling — standardizing would not change a single split.

## Feature engineering and leakage

Target: `revenue_usd`. Features: `month_of_year`, `year`, `quarter`,
`month_sin`/`month_cos` (cyclical encoding), `lag_1`, `lag_12`,
`roll_mean_3`, `roll_mean_6` (all shifted to only see months `< t`).

`covers_served` and `avg_ticket_usd` are **excluded on purpose**, even
though they're columns in the raw CSV: `revenue_usd ≈ covers_served ×
avg_ticket_usd` almost exactly in this dataset, and neither is
independently forecast — using either as a contemporaneous feature would
leak the answer.

## Dataset split

Train: calendar 2016-2023. Test: 2024-2025. In practice, the first 12 raw
months (2016) are dropped before training because they lack a full
`lag_12`, so the *usable* train window is 2017-2023 (84 rows) and test is
2024-2025 (24 rows). The test set is never touched by `GridSearchCV`/
`TimeSeriesSplit` tuning or by `cv_report.py`'s fold reporting below — it
stays reserved for the final one-month-ahead evaluation in `evaluate.py`.

## Temporal cross-validation

`cv_report.py` (built on `temporal_cv.py`) validates and reports the
training-period CV in more depth than the `GridSearchCV` tuning step
alone. Artifacts land in `data/eval/` (tracked in git, regenerate with
`.venv/bin/python cv_report.py`):

- `cv_fold_metrics_revenue.csv` / `cv_fold_metrics_growth.csv` — one row
  per fold: `train_start/end`, `train_n`, `val_start/end`, `val_n`,
  `inner_n_splits`, `best_params` (that fold's own nested-CV choice, see
  below), `train_mae/rmse`, `val_mae/rmse`.
- `cv_fold_metrics_baseline.csv` — the seasonal-naive baseline scored on
  the *same* folds/validation windows as the revenue model, for context.
- `cv_summary.json` — mean ± standard deviation (sample std, `ddof=1`,
  across the 5 folds) for both MAE and RMSE, both models, each fold's
  `best_params_by_fold`, and the leakage-check result for each model.
- `learning_curve_values.csv` / `learning_curve_aggregated.csv` /
  `learning_curve.png` — see below.

**Folds**: 5 `TimeSeriesSplit` folds over the training period only (84
rows for the revenue model, 72 for the growth model — always ≥ `n_splits
+ 1`, so 5 valid folds are always achievable here; `make_folds` raises
rather than silently building fewer/invalid ones if that ever stops being
true). This dataset has exactly one row per month (`market` is constant),
so there is no multi-entity date-alignment step to do — a positional
`TimeSeriesSplit` is already a calendar-ordered split, 1:1. Every fold's
training dates end strictly before its validation dates start
(`assert_folds_are_chronological`); no gap beyond that is added, since
there is no stated reporting delay for `revenue_usd` (unlike, say, a
metric that needs a week to settle) — nothing in this dataset's monthly
close process requires withholding a buffer between train and val months.

**Hyperparameter tuning is nested** — tuned *inside* each outer fold,
not once on the full training period and reused everywhere:
`evaluate_temporal_cv_nested` runs `GridSearchCV` with its own inner
`TimeSeriesSplit` (`inner_n_splits=3`) on each fold's own training rows
only, before fitting that fold's model. Reusing one global `best_params`
across every fold (the earlier, simpler approach) is itself a mild
cross-fold leak: a global search's internal splits span the *entire*
training period, so an early fold's chosen hyperparameters would already
be influenced by later data its own validation window is supposed to be
held out from. Each fold's own `best_params` is kept in
`cv_fold_metrics_*.csv`/`cv_summary.json` rather than averaged away.

**Trade-off, stated rather than hidden**: the earliest folds have very
few training rows (12-14 here), so a 3-way inner `TimeSeriesSplit` over
that is a small, noisy basis for a hyperparameter choice — visibly so in
the fold table, where early-fold `best_params` jump around
(`max_depth`/`n_estimators` vary fold to fold) far more than a single
global search would ever show. This is the actual cost of closing the
cross-fold leak on this small a dataset, not a bug: it is reported, not
smoothed over.

**Scenario**: this CV, like `evaluate.py`, scores the **walk-forward**
regime — every validation row's lag/rolling features are built from
already-realized real revenue, never a value predicted earlier in the
same evaluation. The separate 12-month **recursive** forecast
(`forecast.py` / `pipeline.py`'s `_forecast_with_growth_model`) is a
different, harder regime and is intentionally not what this CV scores —
seasonal-naive and both RandomForest models are compared on identical
ground in both scenarios, just not mixed across them.

**Leakage audit**: `future_target_invariance_check` mutates the dataset's
last row's `revenue_usd` and rebuilds every feature, then asserts every
earlier row's feature columns are bit-for-bit unchanged — if any lag/
rolling/calendar feature ever looked forward, this would catch it.
`tests/test_temporal_cv.py::test_invariance_check_is_not_vacuous` confirms
the check isn't trivially passing: perturbing an *earlier* row's target
does change later rows' lag features, as expected. No imputation, scaling,
or feature selection is fit on data in this pipeline (see "No feature
scaling" above), so the only per-fold-fit things are the hyperparameter
search and the estimator itself — both refit fresh per fold by
`evaluate_temporal_cv_nested`, never shared across folds.

Also verified directly (`tests/test_temporal_cv.py::
test_cv_never_touches_the_final_test_period_revenue`/`_growth`): no fold's
train or validation rows ever intersect the final held-out test period
(2024-2025) — the CV only ever receives `chronological_split`'s train
half in the first place, and this test pins that invariant down instead
of relying on it staying true by construction alone.

**Learning curve** (`learning_curve.png`, YoY-growth model — the
production/winning model per "Second model" below): within each of the 5
folds, the validation window and prediction origin are held fixed, and
the training window grows as a deterministic sequence of historical sizes
(24, 30, 36, ... up to that fold's full training length, step 6,
never a random sample) ending exactly at that fold's origin. Each fold
reuses *its own* nested-CV `best_params` (from `evaluate_temporal_cv_
nested`'s `fold_estimators`) at every size within that fold, refit from
scratch each time — hyperparameters are not re-tuned at every size, which
would inject search noise into a curve meant to isolate the effect of
training-set size alone. Sizes across folds are aggregated by
`train_size` (mean ± std); larger sizes are reached by fewer, later folds
only (`n_folds` in `learning_curve_aggregated.csv` drops from 4 down to 1
at the largest size) — read the std at those sizes with that in mind.

Reading the curve: train MAE stays low and roughly flat (~0.020-0.024,
in growth-rate units) across all sizes, while validation MAE is both
higher (~0.04-0.06) and does not visibly shrink as training size grows.
Note the confound: because each `train_size` beyond ~36 is contributed by
progressively fewer, *later* folds, an increase at the largest sizes
partly reflects a *different, later validation period* rather than purely
"more data, same validation" — this curve does not cleanly isolate a
"more data would help" or "the model overfits" conclusion on its own; it
is read together with the per-fold table (`cv_fold_metrics_growth.csv`),
which is what actually isolates that confound away one fold at a time.

## Metrics — definitions, and what's deliberately not computed

- **MSE / RMSE / MAE / R²**: standard, via scikit-learn.
- **WAPE**: `sum(|error|) / sum(|actual|)` — scale-free, robust to any
  single near-zero actual (not an issue here, but the safer general choice
  over MAPE).
- **Gini (regression)**: NOT the classification Gini (`2*AUC-1`). This
  repo had no definition for "Gini appropriate for regression," so
  `metrics.gini_regression` implements and documents the specific
  normalized ranking/Lorenz-curve definition popularized in insurance and
  Kaggle regression competitions — it measures ranking quality, not
  pointwise accuracy, and is reported as that, explicitly, not as a
  drop-in replacement for MAE/RMSE.
- **PSI**: PSI is originally a classification/credit-scoring drift
  metric; there is no single accepted regression adaptation either.
  `metrics.population_stability_index` is applied here to the model's
  *predicted* revenue distribution (train-period predictions as the
  reference, test-period predictions as the comparison) — it flags
  distributional drift in what the model outputs, not forecast accuracy.
- **K2 Score: not computed.** It is not a recognized ML/statistics metric,
  and no document in this repo (`CONTEXT.md`, `CONTEXT.es.md`, `docs/*.md`)
  defines it — there is also no `CONTEXT-company.md` file in this repo to
  check against (confirmed by search). Per this task's own instruction to
  flag an undefined metric rather than invent a formula, it is left out.
  R² is reported separately, under its own name, in case "K2" was meant
  to refer to it.

**Why a low MSE alone is insufficient**: a model that always predicts last
year's same month (the seasonal-naive baseline) can score a low MSE on a
strongly seasonal series purely by exploiting that pattern, without
showing any real skill at the *change* from last year. The baseline
comparison, WAPE, Gini, and the error-over-time plot together are what
actually tell you whether the extra model complexity earned anything —
MSE in isolation can't.

## Finding: the seasonal-naive baseline wins here — and why

On the held-out test set, the seasonal-naive baseline (`lag_12`)
outperforms `RandomForestRegressor` on every error metric (lower
MAE/RMSE/WAPE, higher R²). Verified root cause, not a tuning artifact:
Brasaland's revenue has a strong, steady upward trend, and **tree-based
models cannot extrapolate beyond the target range seen during training**
— every leaf predicts an average of the training labels that landed in
it, so the model's maximum possible prediction is bounded by (and in
practice below) the training set's maximum revenue. Since every test-set
month's actual revenue exceeds that training maximum, the model
systematically underpredicts throughout 2024-2025. The seasonal-naive
baseline has no such ceiling — `lag_12` directly reuses a real prior value
that is itself already past that ceiling, implicitly riding the trend.
See `sales_forecast_analysis.ipynb` section 6 for the verifying numbers.

This also means the 12-month recursive forecast in `forecast.py` (see its
docstring for why it's a different, harder regime than the one-month-ahead
test above) is very likely a **conservative floor**: bounded close to the
historical maximum rather than continuing the real trend, and compounding
that underestimate recursively month over month.

## Second model: predicting YoY growth instead of absolute revenue

Direct fix for the specific cause found above: instead of predicting
`revenue_usd` directly, `train_growth.py` predicts the **year-over-year
growth rate** (`revenue_usd_t / revenue_usd_(t-12) - 1`), and
`features_growth.reconstruct_revenue()` turns that back into an absolute
number as `revenue_usd_(t-12) * (1 + predicted_growth)`. The anchor
(`revenue_usd_(t-12)`) is always real, already-past-the-ceiling historical
data, so the reconstructed revenue is **not** bounded by the training
set's revenue range the way predicting revenue directly is — only the
*rate* needs to stay within a range the model has seen, and growth rates
don't carry the same multi-year upward trend the absolute level does.

Same algorithm, tuning approach, and leakage discipline as the first
model (`train.py`'s "Algorithm choice" reasoning is unchanged — see
`train_growth.py`'s docstring); every growth feature is shifted to only
use growth rates realized strictly before month `t`
(`tests/test_features_growth.py`). The first 24 months (not 12) are
dropped before training, since `growth_lag_12` needs a growth rate
computed 12 months back, which itself needs revenue from 12 months
before *that* — usable train is 2018-2023 (72 rows), test is 2024-2025
(24 rows) — **the same 24 test months** as the first model, so all three
candidates are compared on identical ground truth.

### Result: the growth model wins

| Candidate | MAE (USD) | RMSE (USD) | R² | WAPE | Gini |
| --- | --- | --- | --- | --- | --- |
| RandomForest (YoY growth, reconstructed) | **23,736** | **27,473** | **0.861** | **0.031** | **0.864** |
| Seasonal naive | 37,576 | 44,340 | 0.639 | 0.049 | 0.737 |
| RandomForest (absolute revenue) | 45,875 | 57,262 | 0.398 | 0.059 | 0.732 |

The growth model beats **both** the original model and the baseline on
every metric — not a trade-off, a strict improvement. This confirms the
diagnosis above: the problem was the extrapolation ceiling on an
*absolute* revenue target specifically, not `RandomForestRegressor` as an
algorithm. `pipeline.py` now selects the best of the three (lowest test
MAE, via `evaluate_growth.select_best_model`) and forecasts with whichever
one wins, rather than always defaulting to the absolute-revenue model —
currently the growth model, which also means the 12-month forecast is no
longer artificially capped near the historical maximum (it now forecasts
past $1M for December 2026, vs. $856k from the original model).

## Open issues (unresolved, not silently worked around)

1. **This forecasts revenue, not profit** — no cost/profit data exists for
   this dataset's grain (see "Scope correction" above).
2. **`K2 Score` is undefined anywhere in this repo** — not computed; needs
   a stakeholder definition.
3. ~~RandomForestRegressor underperforms the seasonal-naive baseline~~ —
   **resolved** by the YoY-growth reframing above; the original
   absolute-revenue model is kept in the pipeline (not deleted) purely for
   the side-by-side comparison, per this task's "retain all existing
   evaluation results" instruction.
4. **`market` is constant** (`"consolidated"`) in the current dataset —
   neither feature module reads anything but `month`/`revenue_usd`, so no
   code change is needed if a real multi-market breakdown is added later.
5. **The growth model's forecast is still recursive** (section 11 of the
   notebook) — compounding error across the 12-month horizon remains an
   open risk even though the one-month-ahead evaluation above is strong.
   Not quantified further here (e.g. a backtested multi-step recursive
   error) due to time budget.

## Outputs (consumed by the existing Brasaland dashboard)

`pipeline.py` writes to `data/process/sales-profit-forecast/` (gitignored —
regenerable from the raw CSV):

- `model.joblib` / `model_growth.joblib` — the two fitted models.
- `metrics.json` — `{"random_forest_revenue": {...}, "random_forest_growth": {...}, "baseline": {...}, "best_model": {"winner": ..., "ranking": [...]}}`, plain JSON.
- `forecast.csv` — next 12 months, `month,revenue_usd`, from whichever model `best_model.winner` names.
- `plots/*.png` — the 7 requested charts plus the growth model's actual-vs-predicted, feature importance, and the 3-way comparison chart (10 total).
