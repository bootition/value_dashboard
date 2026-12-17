# Backtest CLI (research entry)

`vd backtest run` / `python -m app.cli.main backtest run` is the runnable entry
for the long-history backtest engine. It is a thin wrapper around
`app.core.backtest.run_backtest`; it does not relax any PIT, history, ST/halt,
total-return, industry-certification or verdict gate.

## Usage

```powershell
uv run --locked python -m app.cli.main backtest run `
  --definition app/resources/backtest/exploratory_quality_compounder_stock.json `
  --staging-dir <path-to>/backtest-staging `
  --stock-codes <path-to>/known_codes.json `
  --output <path-to>/ab-run.json
```

- `--definition` — research definition JSON (or a committed frozen rule definition).
- `--staging-dir` — directory containing `prices`, `securities`, `actions`,
  `terminals`, `industry`, `shares`, `benchmark` and `financial` parquet files.
- `--stock-codes` — optional JSON list; use only for subset/smoke runs, never to
  call the subset a representative full-market sample.
- `--date-from/--date-to` — research-formation overrides (also narrow the load window).
  **They change `formation.start/end`**; do not use them merely to tune loading.
- `--price-from/--price-to` — only change the price/status load window; formation
  dates stay exactly as in the definition.
- `--benchmark-id` — optional benchmark override recorded in the run.
- `--output` — full run record (definition, hashes, verdict, payload, audit).
- `--fail-on-not-certified` — exit code 3 for PARTIAL/FAIL/INSUFFICIENT_SAMPLE.

## What the bundled definition is / is not

`exploratory_quality_compounder_stock.json` is an **exploratory stock-only A/B
research definition** (ROE / OCF-to-net-profit / debt-ratio / net-margin from
the original material; no industry conditions, no ROIC). It has **no
walk_forward and no pre-registration**, so the engine must return `PARTIAL` and
`oos_claimable=False`; it is not alpha evidence, not an OOS result and not a
certified strategy.

`exploratory_quality_compounder_stock_long_2005_2024.json` is the same
exploratory rule over **formation years 2005–2024** (20 cohorts). It requires
the pre-2015 ST/halt status table (Baostock 1990–2014) and CSMAR 1990–2013
financial candidates; the price load window is derived automatically as
2004-01-01..2026-06-14. With the current data it returns `PARTIAL`: early years
have high unprovable returns (pre-2015 action/placeholder evidence and
2014–2016 suspension-at-exit), later years have financial U gaps, and there is
no walk-forward. Across all 20 cohorts the exploratory density lift is ~0.99
(no edge), so the shorter 2016–2024 lift ~1.37 does not generalise; neither
set is alpha or OOS evidence.

`exploratory_quality_compounder_stock_walkforward_2022_2024.json` is a
**historical walk-forward variant** (2016–2024, holding 200 trading days so
2022–2024 are clean OOS cohorts with no straddling/unassigned cohorts):
train 2016-01-01..2021-12-31, test_start 2022-05-05, test_end 2025-12-31.
It pins the committed freeze file
`app/core/backtest/frozen/exploratory_quality_compounder_stock_v1.json`
(commit `b296b65...`; file holds the `uncommitted` placeholder and the run
definition pins the commit hash; `source_commit_verified=True`). The freeze
document is a **historical backfill**, not a prospective pre-registration:
its thresholds are unchanged original-material values, but it was created
after the historical window had been examined. Results: 2016–2021 in-sample
6 PARTIAL, 2022–2024 OOS 2 cohort-level CERTIFIED +1 PARTIAL, overall
`PARTIAL`, `oos_claimable=false` because not all cohorts are certified and
in-sample has U/unprovable gates. OOS aggregate shows A density 41.88% vs
B 50.56%, median A −6.00% vs B +9.97%, lift ~0.83, A better in only 1/3
cohorts: **no out-of-sample edge (indeed reversed)**; cohort data-gate
CERTIFIED is not strategy/OOS certification.

Certified/long-term claims require: all history/status/terminal coverage gates,
total-return benchmark, clean action/return evidence, frozen pre-registration
evidence with committed `source_commit`, walk-forward/OOS roles, and
independent review. See `docs/STATUS.md` for current blockers.

## Output safety

The CLI prints a compact summary including `verdict`, `reason_codes`,
`selection_verified`, `walk_forward` and `oos_claimable`. `PARTIAL`/`FAIL` is
never rendered as success. Full per-cohort gates, per-stock annual-metric
provenance and audit metadata are in the output file.
