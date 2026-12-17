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

Certified/long-term claims require: all history/status/terminal coverage gates,
total-return benchmark, clean action/return evidence, frozen pre-registration
evidence with committed `source_commit`, walk-forward/OOS roles, and
independent review. See `docs/STATUS.md` for current blockers.

## Output safety

The CLI prints a compact summary including `verdict`, `reason_codes`,
`selection_verified`, `walk_forward` and `oos_claimable`. `PARTIAL`/`FAIL` is
never rendered as success. Full per-cohort gates, per-stock annual-metric
provenance and audit metadata are in the output file.
