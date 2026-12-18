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

### Opt-in Baostock-original-derived annual supplement

An explicit alternate staging directory
`backtest-staging-supplemented-baostock/` adds `annual_metric_supplement.parquet`
(1,524 rows; sha256 `b65b629e…`; login-expiry retry of 166 failed records; derived from Baostock original-report ratios
with original `pubDate`; evidence in `.planning/.../baostock-supplement/`).
The engine fills only a missing target-year metric when supplement
`available_at <= cutoff`, never overwrites Alpha values, and records
`source_class=baostock_original_derived`, supplement file sha/policy and
`ANNUAL_METRIC_SUPPLEMENT_DERIVED_BAOSTOCK` warning. Canonical staging and its
snapshot remain unchanged (the canonical snapshot hash is not replaced).

With this opt-in staging (supplemented-retry), canonical 2016–2024 (holding 250)
gives U rates 0.00/0.00/0.00/0.00/1.60/0.00/0.00/0.00/0.00% and overall reasons only
`no_walk_forward_split + return_unprovable_ratio_above_threshold` (U gate now
passes; no CERTIFIED because no walk-forward). The 200d walk-forward variant with the supplement (retry version) has
selection_verified=True, roles 6 in-sample / 3 OOS, 3 cohort-level CERTIFIED
(2021 in-sample, 2022 and 2024 OOS), overall PARTIAL with only
unprovable-ratio, `oos_claimable=false`; OOS lift 0.832 with A density 41.87%
vs B 50.39% and median A −5.31% vs B +9.93% (A better in only 1/3):
**no out-of-sample edge, indeed reversed**. In-sample lift 1.412, density
A 36.62% vs B 29.62%, density/median win 4/6.

This is a **derived approximation**, not certified raw accounting data:
ROE/debt_ratio are exact on the 30-stock alignment set; positive-parent-NP
OCF/NP is exact; net_margin has median relative error ~1.8e-5, p90 3.21%,
max 5.93% (1/30 >5%) from Baostock `MBRevenue` vs total operating revenue.
Residual U is 54, all in the 2020 cohort and all genuinely late annual
reports (pubDate May–June 2020 after cutoff); 2016–19 and 2021–24 have U=0. Do not cite supplemented runs as raw-data
completion, certified financial statements, alpha or OOS evidence; independent
review (`review10`/`review11`/`review13`) is required and still overall PARTIAL.

### Opt-in CNINFO official dividend action overlay

A second opt-in staging `backtest-staging-supplemented-baostock-actions/`
adds official CNINFO dividend-implementation records (via AkShare
`stock_dividend_cninfo`; 3,353 rows for 232 of 318 action-unprovable codes;
86 empty -> fail-closed) as an **action overlay** on the strict staging
actions. Rules: sum official rows at the same ex-date; require implementation
announcement <= ex-date; skip events with `rights_ratio`; skip holder-sensitive
descriptions (限售/流通/无限售/大股东/中小股东/差异化); require nonzero official
values. 99 events overridden (88 value-identical + 11 official overrides; 5
holder-sensitive skipped); actions sha `17e2d738…`, manifest sha `cabce442…`;
audit exposes source/sha/counts and warning `OFFICIAL_CNINFO_DIVIDEND_ACTION_OVERLAY`.
The old `actions-return-staging/corporate_action_ledger.parquet` is a **stale
lenient ledger** and must not be used to resolve conflicts; strict
`backtest-staging/actions.parquet` is the current version.

With supplement + action overlay, the 200d walk-forward gives: overall PARTIAL
with only unprovable-ratio; 2023 OOS becomes CERTIFIED so **OOS 3/3 are
cohort-level CERTIFIED (2022, 2023, 2024)**; in-sample only 2021 CERTIFIED
(2016–2020 remain PARTIAL on group unprovable); `oos_claimable=false` because
not all 9 cohorts are certified. OOS aggregate remains reversed: lift 0.829,
A density 41.98% vs B 50.38%, median A −5.31% vs B +9.93%, A better in only
1/3. Residual unprovable is mostly complete events on suspended/no-price-bar
ex-dates (150), no-official/rights/placeholder events (149), price tails,
delist settlement, limit-up, missing bars: no alpha/OOS evidence.

### Opt-in suspension corporate-action bridge + entry deferral

`execution.suspension_action_policy` defaults to `fail_closed`. The opt-in
`bridge_to_next_tradable_bar` maps ONLY a `complete` event whose ex-date has no
price bar (typically suspended over ex-date) onto the next tradable bar in the
window, applying the same event factor to prior bar close -> resumption close:
`(close*(1+transfer+bonus)+cash)/prev_close` (hand test: 9*1.1+0.5 over 10 =
1.04). Fail-closed when no next tradable bar exists, multiple events map to one
bar, or the target bar already has an event. Late announcements are still
checked at original ex-date; provisional/quarantined/unresolved events are NEVER
bridged, and complete rights events (rights_ratio>0) are excluded too. All 150
v2 bridge dates were independently confirmed as true halt days
(tradestatus=0 in per-code status files; rights_nonnull=0). Audit records per-entry bridge count, total, policy and warning
`SUSPENSION_ACTION_BRIDGED_EVENTS`. `entry_defer_days=5` in the exec variant
only defers buys blocked at T+1 (e.g. limit-up sealed) by up to 5 trading
days; normal entries are unchanged, while a deferred entry's exit moves with
the same `shift(entry, holding_days-1)` rule (34 entries delayed by 1–4 days:
21/8/3/2 in v2); roles remain 6 in-sample / 3 OOS with no straddling.

`exploratory_quality_compounder_stock_walkforward_2022_2024_exec_bridge.json`
(same rule/thresholds/freeze evidence; exec-only variant) + supplement +
official action overlay + bridge yields: bridge total 150 (matches
complete-no-bar); **6/9 cohort CERTIFIED** (in-sample 2019, 2020, 2021;
OOS 2022, 2023, 2024); 2016–2018 remain PARTIAL on group unprovable
(A_u 6.09/4.32/1.79%, B_u 8.57/9.44/1.17%); overall PARTIAL with only
unprovable-ratio; `oos_claimable=false`; OOS lift 0.832, A density 41.98% vs
B 50.31%, median A −5.31% vs B +9.86%, A better 1/3; in-sample lift 1.417,
density A 36.86% vs B 29.52%, density 5/6, median 4/6. No alpha/OOS evidence.
The earlier exec-bridge run with bridge_total 166 (before enforcing
complete-only bridging; 5 provisional+11 quarantined extra) is superseded.
v2 (complete-only) and v3 (post rights_ratio restriction; independent rerun)
have identical run_id/snapshot/result and identical payload (only generated_at
differs), with 150 confirmed-halt bridge events; results below are v2/v3.

### Opt-in Sina Finance public-disclosure second overlay (dividends + rights; source corrected by review15)

The strict staging is further supplemented (opt-in) with Sina Finance
`vISSUE_ShareBonus` HTML public disclosure records via AkShare
`stock_history_dividend_detail` 分红/配股 (initially mislabeled as Eastmoney;
corrected by review15: AkShare's historical function name reads Sina Finance
HTML, not Eastmoney RPT; works for delisted codes where CNINFO is empty; 125 target codes,
2,170 dividend rows + 87 rights rows, 0 errors), applied ONLY to the 160 unique
noncomplete action-event keys inside v3 unprovable-entry windows (600989
holder-sensitive excluded). Rules: `进度=实施`, exact ex-date, announcement ≤
ex-date, per-10/10 units; rights use `配股方案/10` and `配股价格`, require an
official rights row; no official/late/no match -> fail-closed. 140 events
resolved (93 dividends + 47 rights; 13 identical + 127 official overrides; 20
no-official skipped). Examples: 300630 2018-05-22 official 转增5/派1.6 ->
cash .16, transfer .5, bonus 0 (staging had recorded transfer as bonus);
600380 2018-10-16 rights 2.4@4.70, bonus 0; 002466 2017-12-26 rights
1.5@11.06; 300121 2018-02-12 rights 3.0@6.96; 600837 cash .45 overriding
.405. New staging `backtest-staging-supplemented-baostock-actions-sina/`:
actions sha `c86b6ba6…`, merged manifest sha `da5ffd44…` (CNINFO 99 + Sina Finance
140 = 239 overrides; flags `sina_public_disclosure_verified`; manifest carries
provider_kind/endpoint/function/akshare version/raw hashes and a
`source_correction` note; audit exposes `sources`, `cninfo`, `sina` groups).
Sina Finance is a free public disclosure mirror, not the CNINFO official
endpoint; see planning `sina-disclosure/README.md`. The source was initially
mislabeled Eastmoney and corrected by independent review15 (AkShare's
`stock_history_dividend_detail` reads Sina's `vISSUE_ShareBonus` HTML). Audit
now carries `sources` with per-provider `provider_kind`, endpoint, function,
akshare version, rows/codes/events/hashes and a source-correction record;
report `bt-6a34b78e…` is the source-corrected run (economic results identical).

### Opt-in exit deferral on suspension

`exit_policy` defaults to `fixed` (close of 200th trading day after entry).
The opt-in `next_tradable_on_suspension` applies only when the fixed exit
returned `price_tail_missing` (suspension at exit): it finds the next
**tradable** bar within `exit_defer_max_days=250` trading days, capped at the
walk-forward role boundary (in-sample new exit < test_start; OOS new exit ≤
test_end), and adopts it ONLY if the extended interval is PROVABLE (else keeps
the original fail-closed tail). Benchmark window follows the deferred exit;
annualization uses actual holding days; entries record `exit_date_original` /
`exit_defer_days`; audit records policy/total; warning
`EXIT_DEFERRED_ON_SUSPENSION`, plus `max_exit_defer_days_observed` and
`max_effective_holding_days_observed`. Before the delisting-classification fix
(commit `460afaa`) 339 entries were deferred; in the final run **396** entries
were deferred (57 more, from future-delisting stocks suspended at exit), all
396 had original exit day confirmed `tradestatus=0` / no price bar in per-code
status and a tradable new exit bar; max 231 trading days deferred, total
holding span up to **431 trading days** = 200 + 231 (e.g. 600733), roles remain
6 in-sample / 3 OOS with zero straddling. This is an explicit opt-in execution
assumption (variable holding period, not the fixed-200d study), not default
truth/execution proof.

**Delisting classification fix (commit `460afaa`) and first 9/9 run.** The
previous run (`bt-6a34b78e…`, 7/9) misclassified **65** future-delisting stocks
(61 with a next tradable bar within 600 calendar days, 4 without) suspended at
exit as `delist_settlement_missing`: old `delisted_during` was
`(delisting_date<=exit) or (last_bar<exit and terminal is not None)`, so a
stock whose real `out_date` was years later (e.g. 000046 out 2024-02-07, exit
2018-02-23; 000540 out 2023-06-30; 002411 out 2023-07-12) was treated as
already delisted. Now `delisted_during` requires `delisting_date<=exit` (or an
unknown delisting date + terminal + missing tail is conservatively treated as
delisted). Of the 89 old delist-missing entries: **24 are true delistings
(out_date<=exit)**, 61 future-delisting with a next tradable bar within 600
calendar days, 4 future with no resumption. 57 previously blocked future-delist
entries now pass via exit deferral; 32 remain unresolved from the old delist
set (24 true delistings + 8 future price tails). The `delisted_during` flag was
corrected for **67** entries in total: 57 now PROVABLE via deferral + 8 remain
price_tail + 2 old `action_events_unresolved_or_skipped` entries
(000916/002147) whose flag became False and reason `price_tail_missing` (still
UNPROVABLE); among the 8 future residual price tails, 3 have new-window
provisional actions (002464/000540/300038), 300028's next bar is offset 320 >
the 250-day deferral cap, and the remaining 4 (002013/002002/600225/600837)
have no resumption within 600 calendar days. Final source-corrected run
(`…-sina-exitdefer-delistfix.json`, run `bt-63747a3a5e0fb5f5`, snapshot
`57781174…`): **9/9 cohort CERTIFIED**, overall **CERTIFIED**, reason_codes=[],
`oos_claimable=true` at the engine's **data/sample gate** (all 9 cohorts pass;
6 in-sample + 3 OOS, no straddling). 2016 is now CERTIFIED with A0/B_u 0.449%
(10 unresolved = 3 true delist + 4 tail + 2 missing + 1 action); 2017 A0/B_u
0.208% (5 = 3 tail + 1 missing + 1 action). Residual unresolved (all inside
the 1% allowance, 70 total): **24 true delist settlements missing + 15 price
tails + 12 missing bars + 13 action_unresolved + 5 action_partial + 1 late
announcement**. Source totals and audit in the run show 396 exit deferrals and
203 bridges. The current-run bridge evidence is the new sidecar
`suspension_bridge_evidence_delistfix.json` (201 entries / 203 events; all
complete, original ex-date no bar, rights=None, per-code halt=0; vs the prior
run it removed 002013 2022-06-09 and added 300367 2017-05-26, retaining 202 of
203; the prior `suspension_bridge_evidence_eastmoney_exitdefer.json` is
historical, not current). Overlay 239 (CNINFO 99 + Sina 140) with actions
`c86b6ba6…`/manifest `da5ffd44…`.

**Claim boundary:** this is the first engine-level data/sample CERTIFIED run
(9/9, `oos_claimable=true`), **not strategy alpha, not strategy
certification, not prospective OOS, not live-tradable evidence**. The rule was
historically backfilled and pinned
(`pinned_commit_placeholder=True`, selected_on 2021-12-31; the 2022–2024 split
is not a truly prospective pre-registration). OOS aggregate remains reversed:
lift **0.83268**<1, A density **41.98%** vs B **50.37%**, median A **−5.31%**
vs B **+9.93%**, A better only 1/3; in-sample lift 1.408, density A 37.85% vs
B 29.47%, density 5/6, median 4/6. Research opt-ins (bridge, entry defer 5,
exit deferral to next tradable) remain non-default execution assumptions;
24 true delisting settlements are still unresolved (within allowed residual),
plus 20 Sina unmatched, holder-sensitive 600989, subscribe-rights and derived
supplement approximation.

### Current run (Sina overlay v3 + delist audit fields; supersedes 70/203/396 numbers above)

The Sina public-disclosure pass was extended from 160 to **163** target keys
(**127 codes**) by adding the three new-window events that blocked
future-delisting exit deferrals: 002464 2017-05-25 (ann 2017-05-18, 转增6 ->
transfer .6), 000540 2018-05-17 (ann 2018-05-10, 转增5派.5 -> cash .05/transfer
.5) and 300038 2018-04-27 (ann 2018-04-20, 转增18派1.5 -> cash .15/transfer
1.8); 000540/300038 were freshly fetched (37 dividend rows +1 rights row added,
now 2,207 dividends / 88 rights / 127 codes). **143/160→163 resolved**
(13 same +130 override; 20 unmatched remain), total overlay 242 (CNINFO 99 +
Sina 143); new staging `backtest-staging-supplemented-baostock-actions-sina2/`
actions sha `d677136c…`, manifest sha `bb6e7b16…`, raw hashes
`0ec9b5de…`/`41bd349f…`; flags `sina_public_disclosure_verified`.

Latest run `…-sina2-exitdefer-delistfix.json` (run `bt-d321569cb0d5b9e7`,
snapshot `d779c65d…`, result `d321569c…`): still **9/9 cohort CERTIFIED**,
overall CERTIFIED, reason_codes=[], `oos_claimable=true` at the engine
data/sample gate (claim boundary below unchanged). The three target events now
become PROVABLE via exit deferral (002464 defer 101, 000540 defer 210, 300038
defer 52); **unresolved falls 70→67** (2016 B 9/2229=0.404%, 2017 B
3/2404=0.125%, other cohorts unchanged; A/B/U counts unchanged). Residual 67 =
**24 true delist settlements + 12 price tails + 12 missing bars + 13
action_unresolved + 5 action_partial + 1 late announcement**. exit_deferred
total **399** (399/399 original exit per-code halt=0/no bar and new exit
tradable=1, `exit_deferral_sina2_evidence.json`); bridge total **206**
(204 entries/206 events, all complete/no-bar/rights=None/halt=0, new sidecar
`suspension_bridge_evidence_sina2_delistfix.json`; adds the same three events
to the prior 203, all 203 retained). Audit now explicitly carries
`delist_classification_policy`, `delisted_entries=24`,
`delist_settlement_unresolved_entries=24` and warning
`DELIST_SETTLEMENT_UNRESOLVED_ENTRIES`. OOS/IS aggregate unchanged (OOS lift
0.83268<1, A density 41.98% vs B 50.37%, median A −5.31% vs B +9.93%, A better
1/3; IS lift 1.408, density A37.85 vs B29.47, density 5/6, median 4/6).

Independent flash review17 passed this v3/audit stage (the only required fix was the STATUS header wording; an explicit audit-field test was added).

**Delisting settlement research (public announcements, not yet integrated):**
of the 24 true delistings, 7 are absorption mergers with final announcement
terms (000748 1.8437→000066; 600005 0.56→600019; 600270 3.8225→601598;
000418 1.15144821→000333; 600317 1.503→601880; 600068 4.4337→601868;
600723 0.3058→600859), 1 is active-delisting cash option (000666 9.24 yuan,
conditional on valid exercise), and **16 have no cash compensation** (face/
financial/major-violation delistings moving to the NEEQ delisting board; no
public cash settlement price — do not fill 0 or last price; still UNPROVABLE).
The 7 merger terms still require a successor_price policy (announced
successor swap price vs market close on settlement date) and 000666 an
explicit valid-exercise assumption; integration is for a later reviewed stage,
so the 24 true delistings remain the dominant residual now.

### Terminal settlement overlay: 8/24 true delistings settled, 16 remain unsettled (earlier run; settled counts still current)

New opt-in staging `backtest-staging-supplemented-baostock-actions-sina2-terminals/`
(hardlinks of sina2 + updated `terminals.parquet` + `terminal_settlements_manifest.json`;
terminals sha `ebc255f4…`, manifest sha `4d8eb68b…`) settles **8 of the 24 true
delistings** from public final announcements (`delist-settlement-research-flash.md`,
`delist-settlement-candidates.json`, PDFs in `agent-1-raw/`):

- **7 swap mergers at FIXED ANNOUNCED consideration**: `successor_price` = the
  successor's announced swap/issue price (000748 13.04, 600005 4.60, 600270
  5.24, 000418 40.74, 600317 1.69, 600068 1.96, 600723 33.39) with the announced
  target->successor ratios (1.8437, 0.56, 3.8225, 1.15144821, 1.503, 4.4337,
  0.3058); per-old-share value = ratio*successor_price (24.041848, 2.576,
  20.0299, 46.91, 2.54007, 8.690052, 10.210662), matching the announced target
  swap prices (rounding); `cash_per_old_share=0`, dissenters' cash option not
  added. Market-close sensitivity at the first tradable successor date after
  out_date is disclosed separately (`terminal_settlement_sensitivity.json`;
  e.g. 000418 60.00 vs fixed 46.91, 600068 12.19 vs fixed 8.69, 000748 19.03
  vs fixed 24.04) but is NOT used by the engine.
- **1 cash offer**: 000666 经纬纺机 9.24 yuan/share under the explicit
  assumption of valid exercise in 2023-10-13..19 (non-automatic; 279,188,175
  valid exercises; non-exercising holders get no cash).
- **16 no-cash-compensation delistings remain `delist_settlement_missing`**
  (never filled with 0 or last price; no public cash settlement price): 600656,
  000979, 300090, 600074, 002450, 000585, 000835, 002260, 603157, 603996,
  300330, 000861, 000982, 002505, 600297, 600321.

Run `…-sina2-terminals-exitdefer-delistfix.json` (run `bt-4f0ba835…`, snapshot
`939a1afd…`, result `4f0ba835…`): still **9/9 CERTIFIED**, overall CERTIFIED,
reason_codes=[], `oos_claimable=true` at the data/sample gate. **Unresolved
falls 67→59** (2016 B 7/2229=0.314%; 2017 B 3/2404=0.125%; 2018 13=.476%;
2019 5=.159%; 2020 4=.129%; 2021 3=.091%; 2022 8=.198%; 2023 4=.095%; 2024
12=.253%); residual 59 = **16 delist settlements + 12 price tails + 12 missing
bars + 13 action_unresolved + 5 action_partial + 1 late announcement**. The 8
settled entries become PROVABLE with gross returns 000748 +19.499%, 600005
−22.175%, 600270 +9.319%, 000418 −13.673%, 600317 +20.829%, 600068 +21.931%,
600723 +23.168%, 000666 −1.24% (including holding-period distributions).
exit_deferred_total 399 / bridge 206 / overlay 242 unchanged. Audit now carries
`terminal_settlements` (policy, shas, counts, per-code settled list with source
URLs/dates/assumptions), `delisted_entries=24`,
`delist_settlement_unresolved_entries=16`,
`delisted_settlements_settled_entries=8`, warnings
`TERMINAL_SETTLEMENT_OVERLAY` and `DELIST_SETTLEMENT_UNRESOLVED_ENTRIES`.
OOS aggregate remains reversed and unchanged (lift 0.832679<1, A 41.98% vs B
50.37%, median A −5.31% vs B +9.93%, A better 1/3); IS lift 1.40776, density
A 37.85% vs B 29.48%, density 5/6, median 4/6. Claim boundary unchanged: not
strategy alpha/prospective OOS/live evidence; fixed merger consideration is
contractual value, not bank cash; 000666 is assumption-based; 16 true
delistings remain unresolved and within the 1% allowance.

Independent flash review18 passed this terminal-settlement stage (all 8 gross returns recalculated from raw prices and in-window distributions with diff=0; 16 no-compensation rows remain NULL/unsettled). Its P2 (audit copied manifest-reported terminals hash/counts) was **closed in the next stage (commit 3a8c401)**: staging now recomputes the actual `terminals.parquet` and `actions.parquet` SHA-256 plus actual terminal row/status/type/code counts and raises `DataContractError` on any mismatch; audit carries `hash_verified`/`counts_verified` and actual values (verified in the latest run).

### Entry suspension deferral (opt-in 90 trading days) — 11 more missing-bar entries provable

The earlier `entry_defer_days=5` only deferred limit-up-blocked T+1 buys and
could not enter stocks suspended on T+1 (12 `missing_bar` entries). The new
execution definition `…_exec_bridge_exitdefer_entrysusp.json` adds opt-in
`entry_suspension_defer_days=90`: for `missing_bar`/`suspended` T+1 blocks,
scan forward (within 90 trading days) to the first buyable bar; limit-up
deferral remains 5 days; any delay that would push the exit across the frozen
WF role boundary falls back to strict no-deferral (roles unchanged); default
`0` preserves legacy behavior. Audit records `entry_suspension_defer_days=90`,
extended `entry_policy`, and warning `ENTRY_SUSPENSION_DEFERRED_UP_TO_90_DAYS`.
New staging is the same terminal-overlay data (`sina2-terminals`; snapshot
`939a1afd…` unchanged). Run `…-sina2-terminals-entrysusp90-exitdefer-delistfix.json`
(run `bt-f7a94f2f…`, result `f7a94f2f…`): still **9/9 CERTIFIED**, overall
CERTIFIED, reason_codes=[], `oos_claimable=true` at the data/sample gate.
**Unresolved falls 59→48**: 2016 B 5/2229=0.224%; 2017 B 2/2404=0.083%; 2018 B
9/2733=.329%; 2019 B 3=.095%; 2020 B 4=.129% (U54); 2021 B 2=.061%; 2022 B8;
2023 B4; 2024 A_u=1 (600989, .446%) and B_u=10/4520=.221% (cohort total 11); residual 48 = **16 delist settlements + 12 price
tails + 1 missing bar + 13 action_unresolved + 5 action_partial + 1 late
announcement**. The 11 newly entered entries: 300185 (2016B, entry
2016-05-25, delay15, +25.94%), 603518 (2016B, 2016-05-11, delay5, +19.51%),
600614 (2017B, 2017-05-05, delay2, −12.88%), 000633 (2018B, 2018-05-17,
delay10, −25.57%), 002270 (2018B, 2018-07-03, delay42, −0.77%), 002716 (2018B,
2018-08-31, delay85, −13.75%), 600724 (2018B, 2018-08-24, delay80, +27.88%),
000803 (2019B, 2019-05-13, delay4, −7.21%), 600277 (2019B, 2019-05-21,
delay10, −43.12%), 603518 (2021B, 2021-05-12, delay3, −30.21%), 300641 (2024B,
2024-05-14, delay5, +2.77%); 11/11 entry_date is the first tradable bar after
formation; exit base = shift(entry,199) and roles preserved — 600614's base exit 2018-02-27 is then exit-deferred +40 trading days to 2018-04-26, so exit_deferred_total is 400 (not 399); see `entry_suspension_deferral_evidence.json`.
Only 002071 (2021B) has no tradable bar after formation and remains
`missing_bar`. exit_deferred_total **400** (399+1), bridge **206**, overlay
242, terminal 8 settled unchanged; audit actions overlay `hash_verified=True` (SHA only; no counts_verified),
and terminal overlay `hash_verified=True` **and** `counts_verified=True`
(actual SHA/count/type/settled-code checks passed). OOS aggregate:
lift 0.832679<1, A 41.98% vs B 50.35%, median A −5.31% vs B +9.90%, A better
1/3; IS lift 1.40819, density A37.85% vs B29.47%, 5/6, median 4/6. Claim
boundary unchanged: engine data/sample gate only; historical backfill, opt-in
variable holding period (exit deferral up to 431 trading days) and entry
deferral to first tradable bar; not alpha/prospective OOS/live; 16 true
delistings unresolved within tolerance.

### Conservative holder-class dividends (restriction-based only) + resumption-window Sina v4b — earlier run (unprov 44; holder policy still current)

Current staging `backtest-staging-supplemented-baostock-actions-sina3b-terminals/`
(hardlinks of sina2-terminals; updated actions + actions manifest; terminals and
terminal manifest unchanged) adds:

1. **Restriction-based public tranche for 600989 only (3 official CNINFO events).**
   For 2020-06-04, 2022-05-12 and 2022-12-27 the official implementation rows
   give 限售股 vs 流通股/无限售股 rates. The cash right attaches to the
   **unrestricted share** (流通/无限售档), so the public-share rate is used:
   .32091 (ann 2020-05-29), .321 (ann 2022-05-05), .1841 (ann 2022-12-21);
   限售 rates and weighted `派息比例` are not used. Two provisional events become
   complete; the previously complete 2020-06-04 .28 is overridden to .32091.
   **Identity-based classes (大股东 vs 中小股东) are NOT used as primary:**
   2024-07-24, 2025-05-13 and 2026-04-28 remain **fail-closed** `provisional
   alpha_cash_conflict` at original staging cash .28/.41/.42. Their official
   major/small/weighted alternatives are disclosed only as sensitivity
   (2024: .265/.3158/.28; 2025: .3891/.4598/.41; 2026: .3906/.4921/.42). Thus
   the policy is a **share-restriction** basis, not an investor-identity
   assumption; `holder_class_dividends` audit carries
   `identity_based_fail_closed=3` and the sensitivity table (outcome: 2024A
   600989 stays UNPROVABLE under fail-closed; 2022A still resolves from the
   restriction-based rates).
2. **Sina v4 target extension (3 resumption-window rights events).** Resolved:
   002017 2019-02-28 配股3.0@4.04 (ann 2019-02-15), 600459 2019-03-01
   3.0@10.38 (ann 2019-02-18), 000901 2020-03-06 2.1@6.97 (ann 2020-02-24);
   old mis-added bonus fields become 0 and rights ratio/price stay official.
   Codes 129 / target keys 166; **146 resolved** (13 same +133 override, 20
   unmatched); raw dividends/rights 2,255/92; total overlay **248** (CNINFO 99
   + Sina 146 + holder 3; same 101, override 147; `holder_skips=3` = remaining
   identity-based events fail-closed, while `cninfo.holder_skips=5` is the
   historical first-pass skip count). Actions sha `7c1eb8ea…`, manifest sha
   `93587ba3…` (hash_verified=True; terminal 706/8/698 hash+counts verified).

Latest run `…-sina3b-terminals-entrysusp90-exitdefer-delistfix.json` (run
`bt-bb634eb1…`, snapshot `95812a31…`, result `bb634eb1…`): still **9/9
CERTIFIED**, overall CERTIFIED, reason_codes=[], `oos_claimable=true` at the
data/sample gate. **Unresolved falls 48→44** (not 43): 2016 B5/2229=.224%;
2017 B2/2404=.083%; 2018 B7/2733=.256%; 2019 B2/3148=.064%; 2020 B4=.129%
(U54); 2021 B2=.061%; 2022 A0/B7=.187%; 2023 B4=.095%; **2024 A_u=1/224=.446%
(600989 fail-closed) and B_u=10/4520=.221% (cohort total 11)**; residual 44 =
**16 delist settlements + 9 price tails + 1 missing bar (002071) + 13
action_unresolved + 4 action_partial + 1 late announcement**. Relative to the
entrysusp baseline exactly four entries change: 002017 tail→PROVABLE
(+61.6495%, exit 2019-02-28 defer2); 600459 (+6.0161%, exit 2019-03-01 defer3);
000901 (+2.5176%, exit 2020-03-06 defer5); 600989 2022A (+15.9596%, restriction
tranche). 2024A fails closed and stays partial, i.e. unchanged from the
baseline; relative to overlay v4 exactly one entry differs (2024A 600989). exit_deferred_total **403**, bridge 206,
terminal 8 settled/16 missing unchanged; max exit defer 231/effective holding
431. OOS aggregate: lift **0.834084**<1, A density 41.98% vs B 50.35%, median A
−5.3098% vs B +9.899%, A better 1/3; IS lift 1.40702, A37.85 vs B29.49, density
5/6, median 4/6. No alpha. Claim boundary unchanged: engine data/sample gate
only, historical backfill, opt-ins (entry susp90, exit deferral to 431 trading
days, bridge), restriction-based tranche only / identity-based holder dividends
fail-closed, 16 true delistings unsettled within tolerance.

### Placeholder/provisional dedup + suspended-day complete-event bridge — earlier run (unprov 26; dedup/suspended bridge still current)

Current staging `backtest-staging-supplemented-baostock-actions-sina4-terminals/`
(hardlinks of sina3b-terminals; updated actions + manifest; terminals unchanged;
actions sha `734557d0…`, manifest sha `f7d59b92…`, hash_verified) makes two
changes:

1. **Drop 20 stale duplicate rows** (17 `placeholder_ex_date` + 3 stale
   `alpha_only` provisional) whose cash is fully accounted for by actual
   complete/provisional events already in the non-target ledger: priority
   exact single (≤1e-5, nearest) > exact sum of two actual dividends (≤1e-5,
   nearest pair) > rounded-to-cent single (≤0.005, same cent, nearest). No new
   date or amount is invented and no actual event is modified. Actions rows
   65,178 → 65,158; `placeholder_dedup` in manifest/audit lists all 20 removed
   rows + matched actual event(s)/dates/days. Examples: 600175 .015 = .005
   (2016-10-31, in window) + .01 (2017-06-09, after exit); 600705 2017 .07 =
   .015 (2017-11-20) + .055 (2018-07-26, after exit); 2018 .039 = 2018-12-28;
   2019 .036 = 2019-12-18; 2020 .217 = .105 (2020-10-23) + .112 (2021-08-05,
   after exit); 000418 two 4.0 placeholders = 2019-04-23 4.0 (after exit);
   000627 .03×2 = 2018-10-12; 2019 .03 = 2019-09-26; .13 = .03 + .10
   (2020-05-20, after exit); 600090 .2 = 2018-12-26; 600837 .53 = .28
   (2020-11-27) + .25 (2021-07-29, after exit); 601028 .099 = .064
   (2022-11-11) + .035 (2023-06-30, after exit); 601059 .037 = 2024-10-25;
   601198 .054 = 2024-10-15; 002147 .5 = 2017-09-18 (cash .5 + transfer .3);
   002129 .10 stale provisional = 2023-06-16 (.10 + transfer .25); 300042 .05
   = 2023-06-16; 600157 .00555 ≈ 2024-11-15 .00556. Full rows:
   `placeholder_dedup_evidence.json`. Overlay counts unchanged (overrides 248 /
   same 101 / override 147; holder 3 with identity 3 fail-closed; Sina 146;
   terminal 8/16).
2. **Opt-in suspended-day complete-event bridge** (`bridge_suspended_day_events:
   true` in the new execution definition `…_exec_bridge_exitdefer_entrysusp_dedup_suspbridge.json`):
   a complete, rights-0 event whose ex-date falls on a **suspended bar**
   (bar exists, tradestatus=0) is bridged to the next tradable bar with the
   same fail-closed checks as the missing-bar bridge (unique target, no target
   event, target after ex-date; default false and legacy bridge policy alone
   do NOT bridge it). Only 3 such events exist in 2015+ staging (000016
   2015-07-20; 600122 2016-05-20/2018-06-25); currently only 600122 2018
   matters. `bridged_from` records missing_bar vs suspended_bar; audit
   `suspended_day_bridged_total=1`, bridge total **207** (206+1), warning
   `SUSPENDED_DAY_COMPLETE_EVENTS_BRIDGED`. 600122 (entry 2018-05-03, event
   2018-06-25 on suspended bar, next tradable 2018-11-02 at 6.66, prior 7.40)
   becomes PROVABLE with gross **−48.516%** (bridge 1, suspended 1). 000916
   still fails closed: in the exit-deferral candidate window (entry →
   2017-06-28) its two complete events map to the same target 2017-06-28
   (multi-event uniqueness rule), so the candidate is rejected and the
   original exit 2017-02-28 / tail is retained as UNPROVABLE.
   Also fixed `is_ignorable_decline_rights_price`: empty flags with partial=True
   are no longer treated as ignorable; only exactly `{"rights_price_missing"}`
   may be ignored (synthetic suspended fixture exposed the old PROVABLE bug;
   tests added).

Run `…-sina4-terminals-entrysusp90-suspbridge-exitdefer-delistfix.json` (run
`bt-2f93c3ef…`, snapshot `b448653b…`, result `2f93c3ef…`): still **9/9
CERTIFIED**, overall CERTIFIED, reason_codes=[], `oos_claimable=true`. **Unprov
falls 44→26**; residual 26 = **16 delist settlements (16 no-compensation missing; the 8
settled fixed-deal entries are PROVABLE) + 8 price tails (000029, 000916,
002075, 300028, 002013, 002002, 600225, 600837) + 1 missing bar (002071) + 1
action_partial (600989 2024A identity-based holder dividend fail-closed)**. Cohort counts:
2016 B4/2229=.179%; 2017 B0; 2018 B2/2733=.073%; 2019 B0; 2020 B2/3101=.064%
(U54); 2021 B2/3295=.061%; 2022 B6/3734=.161%; 2023 B2/4189=.048%; 2024
A_u=1/224=.446% + B_u=7/4520=.155% (cohort total 8). **18 entries become newly
PROVABLE** (only changes vs v4b): 600175 −2.044%; 600705 2017 −11.337%, 2018
+13.731%, 2019 −18.718%, 2020 +5.259%; 002147 tail +20.457% (exit 2018-11-01,
defer168); 000418 −16.666%; 000627 2018 −7.428%, 2019 −7.199%; 600090 −28.518%;
600122 −48.516% (bridge); 600837 −4.793%; 601028 −31.803%; 002129 −58.828%;
300042 +18.31%; 600157 +11.428%; 601059 +3.168%; 601198 +34.421%. exit
deferred total **404** (403+1; 002147), max defer 231/effective holding 431;
bridge 207. OOS: lift **0.834290**<1, A density 41.98% vs B50.37%, median A
−5.3098% vs B+9.925%, A better 1/3; IS lift1.407676, A37.85 vs B29.47, 5/6,
median4/6; overall lift1.281119, A40.87 vs B35.04, 6/9, median5/9. Still
reversed, no alpha. Claim boundary unchanged: data/sample gate only; historical
backfill; opt-in entry susp90 / exit deferral (to 431 trading days) / bridges;
holder restriction-only with identity fail-closed; 16 true delistings unsettled
within 1% tolerance; 20 Sina unmatched; subscribe rights not modelled; derived
annual supplement approximation; not live/prospective strategy evidence.

Independent flash review22 passed this stage: dedup 20/20 rows independently verified as stale duplicates (14 exact single + 6 exact sum of two actual events; all matched actual events still present; no actual modified); 18/18 new gross returns independently recomputed diff=0; 600122/002147/000916 outcomes and the empty-flags partial bug fix confirmed; no other entries changed.

### Extended exit deferral (500 trading days) — earlier run (unprov 24; exit_defer_max500 still current)

New execution definition `…_exec_bridge_exitdefer_entrysusp_dedup_suspbridge_exitdefer500.json`
changes only `exit_defer_max_days: 250 → 500` (entrysusp90 + suspended-day
bridge + dedup v4c unchanged; no code change; validation already allows
0..500). Rationale: two remaining long-suspension tails resumed within 500
trading days of the fixed exit; one long suspension (000029; next tradable is 900 trading days after exit) remains outside
the bound and its two complete events map to the same target anyway; 000916
still fails multi-event uniqueness; four merger/no-resumption tails are not
covered by exit deferral (see tail research, not yet integrated).

Run `…-sina4-terminals-entrysusp90-suspbridge-exitdefer500-delistfix.json` (run
`bt-199356ee…`, snapshot `b448653b…` same data, result `199356ee…`): still
**9/9 CERTIFIED**, overall CERTIFIED, reason_codes=[], `oos_claimable=true`.
**Unprov falls 26→24**, residual 24 = **16 no-compensation delist settlements
+ 6 price tails (000029, 000916, 002013, 002002, 600225, 600837) + 1 missing bar
(002071) + 1 action_partial (600989 2024A identity fail-closed)**. Only **two
entries change**: 002075 (2016B) tail→PROVABLE gross **+41.838%**, benchmark
+8.38%, exit 2018-11-16 (orig 2017-02-28), defer **421**, bridge1, good true;
300028 (2018B) tail→PROVABLE gross **−83.413%**, benchmark +13.38%, exit
2020-06-18 (orig 2019-02-26), defer **320**, good false. Cohort counts: 2016
B3/2229=.135%; 2017 B0; 2018 B1/2733=.037%; 2019 B0; 2020 B2=.064% (U54); 2021
B2=.061%; 2022 B6=.161%; 2023 B2=.048%; 2024 A_u=1=.446% + B_u=7=.155% (total
8); A/B/U counts unchanged. exit_deferred_total **406** (404+2), max observed
defer **421**, max effective holding **621** trading days (200+421; opt-in
variable-holding assumption), bridge **208** (207+1 from 002075's bridged
2018-09-10 event), suspended-day bridge1, terminal 8/16, overlay248, dedup20
unchanged. Warning set unchanged (EXIT_DEFERRED_ON_SUSPENSION; audit field
`exit_defer_max_days=500` and exit_policy state the 500-day bound).
OOS aggregate identical to v4c: lift **0.834290**<1, A41.98% vs B50.37%, median
A −5.3098% vs B+9.925%, A better 1/3; IS lift1.407899, A37.85 vs B29.470, 5/6,
median4/6; overall lift1.281119, A40.87 vs B35.038, 6/9, median5/9. Still
reversed, no alpha. Claim boundary unchanged: data/sample gate only, historical
backfill, opt-in execution (entry susp90, exit deferral up to 500 trading days /
effective holding up to 621 days, bridges), holder restriction-only with
identity fail-closed; 16 true delistings unsettled within 1% tolerance; 20 Sina
unmatched; subscribe rights not modelled; derived annual supplement
approximation; not live/prospective strategy evidence. Parallel public-announcement
research found 002013 (中航机电→600372 换股 ratio .6647 successor 18.94) and
600837 (海通证券→601211 ratio .62 successor 13.83) are merger tails with fully
public fixed consideration; they are NOT yet integrated (next stage requires a
new suspended-through-delisting terminal policy); 002002/600225 are
no-compensation forced delistings; 002071 was delisted 2021-05-07 with
formation day as last trading day (cannot be bought); 000029 is long suspension
2016-09-14..2020-11-08 (next tradable 2020-11-09, offset 900 trading days after exit).

Independent flash review23 passed this stage: only 002075 and 300028 changed (all other 31,304 entries unchanged); gross/benchmark independently recomputed diff=0; 6 tails stay fail-closed; exit406/max defer421/effective holding621/bridge208; OOS identical to v4c, IS slightly changed. P2 note: a dedicated warning for exit deferral beyond 250 days is recommended for a future version (audit fields already state the 500-day bound; no data/rerun needed).

### Suspended-through-delisting terminal settlement (002013/600837) — primary current run (unprov 22)

New narrow opt-in execution flag `settle_suspended_through_delisting: true` in
`…_exec_bridge_exitdefer_entrysusp_dedup_suspbridge_exitdefer500_settlethroughdelisting.json`
(other flags unchanged: exitdefer500 + entrysusp90 + suspended-day bridge +
dedup v4c). Policy, fail-closed: only a fixed-exit `price_tail_missing` with
**delisting_date > exit_date**, **no tradable bar from after exit through
out_date** (suspended through delisting), **within the frozen WF role boundary**,
and a **settled swap_merger terminal** with positive ratio/successor_price,
`cash_per_old_share=0`; then exit is extended to out_date and settled at fixed
announced swap consideration. No-cash/missing terminal, cash_offer, any tradable
bar after exit, out_date<=exit or role-boundary breach are rejected; original
fixed-exit classification is kept in `fixed_exit_delisted_entries`.

Terminal overlay v5 staging `backtest-staging-supplemented-baostock-actions-sina5-terminals/`
(hardlinks of v4c; actions 734557d0/manifest f7d59b92/dedup20/overlay248/holder3
unchanged; new terminals + terminal manifest): **706 = 10 settled (9 swap + 1
cash) / 696 missing**; terminals sha `a1fe17b9…`, manifest sha `e277af39…`,
hash+counts verified. Added settled swap mergers (public final announcements;
Eastmoney notice mirror + PDFs; 14 source URLs each; see
`PLAN/tail-merger-research-flash.md` + `tail-merger-candidates.json`):
- **002013 中航机电 → 600372 中航电子**: ratio **0.6647** (adjusted from
  0.6605), successor swap price **18.94** (adjusted from 19.06; target 12.59),
  per-old **12.589418**; cash option 10.33 dissenters-only, **0 exercised**,
  not added; out_date **2023-03-17**; fixed exit 2023-02-28; last bar 2023-02-07
  close 10.78; no bars exit..out; exit extended +13 trading days (+17 calendar days) /
  extension holding **213** trading days.
- **600837 海通证券 → 601211 国泰君安**: ratio **0.62**, successor **13.83**
  (adjusted from 13.98; target 8.57), per-old **8.5746**; A-share cash option
  9.28 dissenters-only, **0 exercised**, not added; out_date **2025-03-04**;
  fixed exit 2025-03-03; last bar 2025-02-05 close 10.41; no bars exit..out;
  extension holding **201** trading days.
- Market sensitivity (not engine; `terminal_settlement_sensitivity_v5.json`):
  successor first close on/after out_date 600372 17.93 → per-old 11.918 vs fixed
  12.589; 601211 18.34 → per-old 11.371 vs fixed 8.575 (600837 fixed
  consideration is materially below immediate successor market value (per-old
  8.5746 vs 11.3708, about 24.6% lower; fixed-basis gross +3.75% versus roughly
  +37% under the market sensitivity; fixed-basis good_outcome=False would flip
  to True on a market basis); same fixed-announced-consideration policy as the
  earlier 7 swap settlements, disclosed here. All OOS aggregates are fixed-basis,
  not market-realized returns; 16 no-cash delistings remain missing, never
  0/last price).

Run `…-sina5-terminals-entrysusp90-suspbridge-exitdefer500-settlethroughdelist-delistfix.json`
(run `bt-0d4a1b28…`, snapshot `3d3edc27…`, result `0d4a1b28…`): still **9/9
CERTIFIED**, overall CERTIFIED, reason_codes=[], `oos_claimable=true`. **Unprov
falls 24→22**; residual 22 = **16 no-compensation delist settlements + 4 price
tails (000029, 000916, 002002, 600225) + 1 missing bar (002071) + 1
action_partial (600989 2024A identity fail-closed)**. Only **two entries
change**: 002013 (2022B) tail→PROVABLE, delisted True, gross **+24.426%**,
benchmark +3.02%, exit **2023-03-17** (orig 2023-02-28), extension holding 213,
bridge1 (2022-06-09 .10 bridged to 2022-06-13), good **True**, settled True;
600837 (2024B) gross **+3.750%**, benchmark +9.65%, exit **2025-03-04** (orig
2025-03-03), extension holding 201, good **False**, settled True. Counts: 2016
B3=.135%; 2017 B0; 2018 B1=.037%; 2019 B0; 2020 B2=.064% (U54); 2021 B2=.061%;
2022 B**5/3734=.134%**; 2023 B2=.048%; 2024 **A_u1=.446% + B_u6/4520=.133%
(cohort total7)**; A/B/U counts unchanged. Audit: **delisted_entries 26** (10
settled +16 unresolved), `fixed_exit_delisted_entries=24` (8 settled +16
unresolved), `suspended_through_delisting_settled_entries=2`; exit_deferred
406/max421/max effective621; max terminal extension holding **213**; bridge
**209** (208+1); suspended-day1; warning
`SUSPENDED_THROUGH_DELISTING_TERMINAL_SETTLEMENT` added. OOS: lift
**0.834230**<1, A41.98% vs B50.354%, median A −5.3098% vs B+9.899%, A better
1/3; IS same as v4d (lift1.407899, A37.85 vs B29.470, 5/6, median4/6); overall
lift1.281119, A40.87 vs B35.038, 6/9, median5/9. Still reversed, no alpha.
Claim boundary: data/sample gate only; historical backfill; opt-in execution
(exit deferral to 500 trading days/effective 621; terminal extension 2 entries
to out_date, max213; entrysusp90; bridges209/dedup20); fixed announced
consideration is contractual value, not market liquidation (600837 sensitivity
disclosed); holder restriction-only/identity fail-closed; 16 no-compensation
delistings unresolved within 1% tolerance; 4 tails/1 missing/1 partial; 20 Sina
unmatched; subscribe rights not modelled; derived annual supplement approximate;
not live/prospective strategy evidence.

Independent flash review24 passed this stage: helper conditions and 17 targeted tests; only 002013/600837 changed (other 31,304 entries unchanged); gross/benchmark independently recomputed diff=0; bridge209 adds only the 002013 2022-06-09 event; audit delisted26 vs fixed_exit24 and extension2 confirmed; unprov22/OOS-IS/claim boundary confirmed. P2 notes (not blocking): helper allows cash_per_old_share=None (both real entries explicitly 0.0; future tighten/test); 600837 fixed-basis good_outcome=False would flip under market sensitivity (fixed announced consideration remains the primary policy; OOS aggregates are fixed-basis and NOT market-realized returns).

### Extended holdout 2016–2025 (post-selection, exploratory) — v6 overlay current, 10/10 data-gate CERTIFIED

Separate exploratory definition `…_extendedholdout2025_exec_bridge_exitdefer_entrysusp_dedup_suspbridge_exitdefer500_settlethroughdelisting.json`
(same rule/thresholds/rule_selection/source_commit/freeze as the primary):
`formation.end` 2024-12-31 → **2025-12-31** (adds the 2025-05-06 formation
only), `walk_forward.test_end` 2025-12-31 → **2026-12-31** (so the 2025 cohort
and its 2026-03/04 exits are inside the OOS window). The freeze verifier only
uses `selected_on <= train_end/test_start`, so the pinned evidence still
verifies (freeze/source_commit/rule_hash verified=True). **This is a
post-selection extension, NOT a pre-registered prospective OOS**: test_end was
moved after rule selection/backfill and the 2025 overlay was added after
seeing 2025 results; exploratory/sensitivity only; it does not replace the
primary 2016-2024 9-cohort definition (`research.design_note` /
`extended_holdout_2025` record the caveat).

**Overlay v6 (2025 target extension, Sina public disclosures; no code change):**
all 19 blockers in the 2025 cohort were new events outside the previous 166
targets. Fetched 19 codes from Sina (div +210 / rights +3 rows, 0 errors; raw
div 2,465 / rights 95; targets 166→**185**, codes 129→**148**). **18 events
resolved** to complete with official ex-date/announcement/cash/bonus/transfer
(ann≤ex; xdxr updated; Sina announcement used): 600873 .42597 (ann updated to
2025-05-19); 688208 .50+transfer .49; 000623 .30; 002706 .22; 003001
.28149+transfer .399277; 300695 .21+transfer .45; 300708 transfer .45;
300953 .21+transfer .4; 301012 .142+transfer .4; 301160 1.0+transfer .45;
301353 .5+transfer .3; 301379 .4+transfer .4; 601799 .2; 601989 .018;
603056 .144; 603150 .15; 688592 .12+transfer .3; 688625 .25+transfer .4.
**600989 2025-05-13 identity-based holder dividend remains fail-closed**
(大股东/中小股东 tranche; Sina 4.598→.4598 small-holder rate NOT used;
staging .41 preserved). 603056's event resolves but its exit still has no
bar/next tradable so its `price_tail_missing` remains. New staging
`…-sina6-terminals` (hardlinks of sina5; actions+manifest new; terminals
a1fe17b9…/e277af39… unchanged): actions sha **97d2da72…**, manifest
**5e92652d…**, hash_verified; Sina resolved **164**=13 same+151 override,
skipped20, holder_identity_failclosed1; flat overrides **266** (99+164+3) /
same101 / override165; dedup20 unchanged (`overlay_v6_2025_evidence.json`,
`v6_fetch_log.json`, `action_overlay_manifest_v6.json`).

Current extended run `…-2025holdout-…-sina6-terminals-…-delistfix.json` (run
`bt-cd9c40e0…`, snapshot `a5462158…`, result `cd9c40e0…`): **overall
CERTIFIED, reason_codes=[], oos_claimable=true (structural data/sample gate)**;
**10/10 cohorts CERTIFIED**; roles6/4 no straddling. **2016–2024 nine cohorts
remain identical to the primary: 31,306 entries, 0 changed**. The **2025
CERTIFIED** cohort: A174 / B4614 / U58 / E300; unprov **3** (.0627%),
**A_u=1/174=.5747% ≤1%**, **B_u=2/4614=.0433% ≤1%**: 600989 A
action_events_partial (identity fail-closed), **601989 B
delist_settlement_missing** (its 2025-06-18 .018 event resolved, but it is
delisted True with a missing terminal → reason moves from action_partial to
delist settlement missing; still UNPROVABLE), **603056 B
price_tail_missing**. Relative to the prior extended run **17 entries change**:
**16 newly PROVABLE** — A: 600873 +6.626% (good False), 688208 +21.549%
(False); B: 000623 +17.279% (False), 002706 +30.348% (True), 003001 −36.507%
(False), 300695 +32.206% (True), 300708 +29.898% (True), 300953 +30.441%
(True), 301012 +52.764% (True), 301160 −11.306% (False), 301353 +24.14%
(True), 301379 +21.462% (False), 601799 +9.898% (False), 603150 +85.955%
(True), 688592 +46.924% (True), 688625 +94.344% (True); benchmark +23.75% for
the 16 newly PROVABLE entries (all exit 2026-03-03); other 2025 exits
2026-03-04..04-27 have benchmark +22.68%..+26.93% (e.g. 600735 exit 2026-04-27
benchmark +26.93%); plus 601989's reason-only change (still UNPROVABLE).
Audit (10 windows): delisted_entries **27**; **delist_settlement_unresolved
17** (16 prior+601989); settled10; fixed_exit_delisted **25 = 8 settled +17
unresolved**; extensions2; 27=25+2ext=10 settled+17 unresolved; exit_deferred
414 / max defer421 / effective holding621 / max terminal extension213; bridge
212 (209+3); terminal 10 settled/696 missing unchanged. Aggregates
(fixed-basis): OOS 4 windows **lift 0.8154949<1**, A density **39.198%** vs B
**48.204%**, median A **+3.89%** vs B **+15.16%**, A better density/median
**1/4**; IS identical to primary (lift1.407899, A37.85 vs B29.470, 5/6,
median4/6); overall 10 windows lift1.172682, A38.64 vs B36.66, median A
−0.43% vs B+3.67%, A better density 6/10, median 5/10. **OOS still reversed;
no alpha.** The 10/10 data/sample gate does NOT make this a pre-registered
prospective OOS or strategy certification: extended is exploratory
post-selection, test_end moved after selection, overlay v6 added after seeing
2025; it does not replace primary (9/9 CERTIFIED, unprov22, 2016–2024). Each
cohort is only a data/sample gate; mandatory opt-in execution assumptions
(exit deferral up to 500 trading days/effective 621, terminal extension2/max
213, entrysusp90, bridges212, dedup20, fixed announced consideration incl.
600837 below-market sensitivity, holder identity fail-closed) remain, and
unresolved 2025 entries (600989/601989/603056) are disclosed.

P2 notes from review26 (no data/rerun change): (a) the free-text `rule` field in the v6 manifest still carries legacy Sina v3 163/127 wording, while the structured v6 fields (185 targets/148 codes/164 resolved) are authoritative and match audit/raw; edit only in a future manifest version since changing the manifest changes its hash; (b) audit/result do not carry an explicit exploratory flag: verdict CERTIFIED and oos_claimable=true are structural for the 10/10 extended data/sample gate, and the post-selection/non-prospective caveat lives in definition.research + this documentation. Do not read extended CERTIFIED/oos_claimable as prospective OOS or strategy/alpha certification; primary remains 9/9/22.

### Real industry panel runs (as_of 2025-05-06, capco L1): P FAIL (0 rows / all unknown); L descriptive PARTIAL; ROIC all null — industry quant panel not yet usable/trusted

Two real-staging `industry_panel` definitions were added (no engine code
change): `P_reject_zero_certified_labels_20250506.json` (panel mode **P**,
capco_association L1, as_of 2025-05-06, lookback 5, hurdle .08 after-tax) and
`L_latest_restated_descriptive_only_20250506.json` (same, panel mode **L**).

- **P (PIT / certified_only)**: run `bt-0ab19714d150692c`, verdict **FAIL**,
  reason `no_industry_panel_rows`; audit pit_only=true, latest_restated_used=
  false; 5,146 listed as-of, **5,146 industry_unknown, 0 rows**, warning
  `industry_unknown:5146`. All industry-v2 labels are `certified=False`, so the
  P panel has no certified labels; FAIL is the correct honest result, not
  fabricated.
- **L (latest restored descriptive)**: run `bt-df33438ccf98bdca`, verdict
  **PARTIAL**, reasons `latest_restated_descriptive_only`, `backtest_eligible=
  false`; audit pit_only=false, latest_restated_used=true, backtest_eligible=
  false; 5,146 listed, unknown0, **19 industry rows summing to 5,146 stocks**
  (C制造业3462, I419, F191, D142, J123, G111, M106, E103 …); annual-report /
  annual-period-eligible / price-and-shares coverage generally high (e.g.
  C .9957/.9942, not all 1.0); CR3/CR5/HHI, PE/PB, profit-loss-year-count and
  valuation/concentration metrics are partly computable (e.g. hhi 19/19,
  cr3 18/19, pe_median 18/19, profit_growth_volatility 13/19). **But all ROIC
  metrics are null in all 19 industries**: roic_nopat_median 19/19
  `no_effective_roic_nopat` (n_effective 0); roic_nopat_median_5y and
  roic_operating_median_5y 19/19 `missing_periods:2020,2021,2022,2023,2024`;
  roic_hurdle_share 19/19 `no_effective_roic`. **capex_to_ocf is also 0 ok/19
  null** (`missing_ocf_or_capex` 19) and **fcf_to_net_profit 0 ok/19 null**
  (`missing_fcf_or_net_profit` 19), so these are not computable either.
  **ROOT CAUSE now diagnosed (NOT fixed):** CNINFO semantic mapping leaves the
  derived fields `interest_bearing_debt` and `capex` with
  `review_status='not_mapped'`, `usable_pit_candidate=False`: in 2024 annual
  rows, interest_bearing_debt has 3,795 rows /3,753 codes and **0 usable** (all
  nonusable-with-value), while capex has 5,290 rows/5,159 codes and **0
  usable** (all not_mapped). The staging loader excludes such not-usable rows
  from the PIT ledger (in a 3-code diagnostic, 367 rows excluded = 367
  not-usable = 267 not_mapped + 100 quarantined; the 100 quarantined are a
  subset of the 367, not additional), so annual_obs has no debt/capex → invested_capital
  (`total_equity + debt`) is None → ROIC fails with `missing_prior_capital`;
  capex_to_ocf/fcf_to_net_profit are null for the same reason. There are no
  alternative short-term/long-term/bond fields in staging (only
  interest_bearing_debt). A diagnostic sample with financial_path loaded
  (correcting an earlier narrow-subset false all-empty caused by omitting that
  argument): 600519 and 000002 have usable operating_profit/total_profit/
  income_tax/total_equity but debt=None and invested_capital_end/avg=None →
  roic_operating=None (`missing_prior_capital`) for both; for 000002, 2024
  roic_nopat is additionally None for `nonpositive_pretax_profit` (total_profit
  −47.19bn; effective tax None), while its 2023 roic_nopat was
  missing_prior_capital; 600519's tax rate/ROE compute normally. 000001 (bank)
  additionally lacks
  operating_profit/tax (separate structural missing). This is NOT a formula bug.
  **Repair options (NOT implemented this round):** (1) preferred for PIT/trust:
  map/collect official statement line items (short-term borrowings, long-term
  borrowings, bonds payable, current portion, capex cash-flow items), compute
  interest_bearing_debt/capex with official mapping, certify usable candidates;
  (2) L-only descriptive: retain not_mapped derived fields only for the
  latest-restated L panel with an explicit non-PIT warning (requires loader/code
  changes, tests and review); (3) keep null + reason; do NOT proxy with total
  liabilities/assets and do NOT fill zero debt/capex.
- Evidence: `industry_panel_real_runs_evidence.json`, `industry_panel_latest_only_fix_evidence.json`, `industry-panel-real-run-report.md`, `industry-panel-latest-only-fix-report.md`, and the run JSONs.

**L-only descriptive repair v2 (current L; NOT PIT; commits 82e976c / 0a735a4 / bf97ebd; review29):**
The staging loader now keeps annual `review_status='not_mapped'` derived
`interest_bearing_debt`/`capex` rows in a **separate L-only ledger outside the
PIT `_financial` ledger and outside `snapshot_payload`/`snapshot_hash`**
(exclusion counts/warnings unchanged; PIT snapshot hash stays 00dc158e…).
Only `annual_period_financial_at(allow_latest=True)` (L) merges it;
`data.financial_at(allow_latest=True)`, P reads and `build_stock_metrics`
without allow_latest still exclude it. L panel now computes descriptive
ROIC/capex/fcf with an explicit warning
`latest_restated_uses_not_mapped_derived_inputs:capex,interest_bearing_debt;NON_PIT;NOT_backtest_eligible`,
`non_pit_latest_only_derived_inputs` (fields_stock_year_counts,
n_stocks, ledger n_rows/sha256/policy) and panel notes. Current L v2 run
`real-industry-panel-L-capco-20250506-nonpitfix.json`: run
`bt-07f3d908ae9002f4`, snapshot/config same as old L, result `07f3d908…`;
**PARTIAL** reasons still `latest_restated_descriptive_only`,
`backtest_eligible=false`, oos null; audit pit_only=false,
latest_restated_used=true. Ledger **97,828 rows** (capex57,611/debt40,217;
all not_mapped); L used stock-year counts capex28,457 / debt19,192, n_stocks
**5,139**; ledger sha256 `8fb36218…`. Metrics across 19 industries:
`roic_nopat_median` **18/19 ok**, n_effective sum **1,956** (C1305/I97/J57/
A12/D85/F85/G66/P2…; banks/missing-op-tax/no-debt remain null, O is the one
null); `roic_nopat_median_5y` 17/19 ok, n_eff8,958;
`roic_operating_median_5y` 18/19 ok, n_eff11,951; `roic_hurdle_share` 18/19
ok, n_eff1,956; `capex_to_ocf` **18/19 ok**, n_eff5,083 (O
INVALID_DENOMINATOR); `fcf_to_net_profit` **16/19 ok**, n_eff4,973 (K/O/P
INVALID_DENOMINATOR); other metrics unchanged. This is a **descriptive partial recovery only**: ROIC target coverage is
limited (~1,956/5,146 stocks ≈38%), inputs are not_mapped derived fields (not
official statement-line mapping), L stays NOT PIT / NOT backtest eligible and
cannot support certified industry conclusions, ROIC screening or industry
backtests. Precision (review29): `n_effective_sum` figures are **OK-industry-only**
sums; all-row sums including uncomputable-industry partial counts can be larger
— 5y roic_nopat ok-only 8,958 / all-row 8,966 (H n_eff8); roic_operating 5y
ok-only 11,951 / all 11,952 (O n_eff1); capex_to_ocf ok-only 5,083 / all 5,084
(O n_eff1); fcf_to_net_profit ok-only 4,973 / all 5,078 (K92+O1+P12=105
uncomputable-sector partial counts). Ledger 97,828 rows = raw all-table 97,830
by loader conditions minus **000562** two debt rows (2012-12-31 0.0,
2013-12-31 5,630,400; no price bars / not in the loaded stock_codes pool, so
the loader code filter excludes them) — explained, not missing accounting.
L v1 is superseded as a historical baseline (ROIC/capex/fcf all null); v2 is
current. P recheck being byte-identical to old P (FAIL 0 rows/5,146 unknown)
does NOT mean P is usable or fixed: P still has no certified PIT industry
labels. Do not feed these descriptive industry metrics into backtests,
certification or alpha claims.
**P recheck is byte-identical to old P**: run bt-0ab19714d150692c, result
0ab19714…, FAIL 0 rows/5,146 unknown; P never reads latest-only. New tests
`test_backtest_latest_only_derived_inputs.py` (2 cases; with existing PIT/
annual tests 26 passed) verify PIT isolation/snapshot equality/L computation/
warnings. Evidence: `industry_panel_latest_only_fix_evidence.json`,
`industry-panel-latest-only-fix-report.md`.

**Honest status of the industry panel / industry quant screening**: **there is
currently NO trusted PIT industry panel and NO usable industry-ROIC panel /
screen / backtest**. The old L v1 had ROIC/capex/fcf all null; L-only repair v2
restores **descriptive partial** ROIC/capex/fcf (limited coverage, non-PIT
not_mapped derived inputs, explicit warnings), but L remains latest-restated
descriptive research only (not PIT, not backtest eligible) and cannot be used
for certified industry conclusions, ROIC screening or industry backtests.
P still FAILs with 0 rows because industry labels are uncertified. Do not
present this as a certified industry panel or industry-quant capability.
Industry label certification, official PIT debt/capex mapping/collection,
PIT historical industry panel and a usable industry screen/backtest entry
remain open big-picture gaps (goal active).

Independent flash review27 passed this industry-panel gap stage: P run FAIL with 0 rows/5146 unknown, L run PARTIAL with 19 rows/5146/backtest_eligible=false/pit_only=false/latest_restated_used=true; ROIC four metrics all 19/19 null and capex_to_ocf/fcf_to_net_profit also 19/19 null; universe/coverage/audit/hashes consistent; ROIC root cause remains undiagnosed/unfixed; no trusted PIT industry panel / no usable industry-ROIC screen or backtest; do not present the L descriptive statistics as certified industry conclusions or alpha. Primary 9/9/22 and extended 10/10 structural-post-selection unchanged.

Independent flash review28 passed the ROIC root-cause diagnosis stage: all 2024 annual interest_bearing_debt (3,795 rows) and capex (5,290 rows) are not_mapped/unusable; staging excludes them; sample 600519/000002 have debt=None/invested capital=None → roic_operating missing_prior_capital (000002 2024 roic_nopat additionally nonpositive_pretax_profit; 2023 missing_prior_capital); excluded367=not_usable367=not_mapped267+quarantined100 (100 quarantined a subset); no alternative debt fields; root cause diagnosed but NOT fixed; industry PIT/ROIC panel still unavailable; repair options and prohibitions recorded.

Independent flash review29 passed the L-only descriptive repair stage: separate non-PIT latest-only ledger verified, PIT reads/snapshot unchanged, P recheck byte-identical; L v2 ROIC18/19 ok (n_eff1,956), 5y nopat17/19, operating5y18/19, capex_to_ocf18/19, fcf_to_net_profit16/19 with explicit NON_PIT warnings; n_eff ok-only vs all-row precision and ledger 97,828 = 97,830 − 000562 two out-of-pool rows recorded; L still NOT PIT/not backtest eligible, no trusted PIT industry panel/usable ROIC screen or backtest; PIT official mapping remains required; primary9/9/22 and extended10/10 structural-post-selection unchanged.

### True-prospective forward pre-registration 2027 (protocol ONLY; no outcomes yet; not a result/alpha)

To move beyond post-selection backtests honestly, a **timestamped forward
pre-registration** was added (no backtest outcomes exist; data ends 2026-12):

- Definition `preregistered_forward_2027_quality_compounder_rule_frozen.json`:
  same frozen rule/thresholds/execution/market/benchmark/rule_selection as the
  primary quality-compounder definition (selected 2021-12-31; freeze evidence
  verifier verified=True, source_commit b296b656…); formation is **only
  `2027-05-06`** (holding 200), `walk_forward` test_start **2027-01-01**, test_end
  **2028-06-30** as the evaluation window boundary (it does NOT guarantee every
  exit resolves inside; long suspensions/terminal extensions beyond the
  boundary remain UNPROVABLE/price_tail/terminal-reported, H1 may be
  PARTIAL/FAIL on data gates, and no date/rule fallback is allowed); `research.
  forward_preregistration` records `registered_at 2026-12-18T18:41:00+08:00`,
  prospective=true, registration_before_first_cohort=true.
- Protocol `preregistration_forward_2027.json`: one primary hypothesis
  H1_forward_quality_compounder_2027; pre-specified metrics (lift_median, A/B
  density, median returns, benchmark/execution, data gates); positive alpha
  requires **lift_median>1 AND density_A>density_B AND median_A>median_B**
  (otherwise report no alpha advantage); data/sample verdict kept separate from
  strategy/alpha; no alternate dates/rules/metrics may replace H1; no changes
  after first outcome (amendments logged post-hoc only); required data through
  2028-06-30; explicit non-claims that there are **no outcomes yet**.
- Verifier `scripts/verify_forward_preregistration.py` recomputes definition
  sha256 + normalized config hash `f1492a82…`, compares rule/thresholds/
  execution/rule_selection to primary, runs freeze-evidence verification,
  checks registration strictly before 2027-05-06, exact forward window and
  pre-specified protocol fields; with `--require-git-commit` it also verifies
  files are tracked/identical to HEAD and git commit timestamps precede the
  formation. Tests `tests/regression/test_forward_preregistration.py` cover the
  valid protocol and 10 mutation negatives (late registration, changed rule,
  early test_end, tampered sha, missing metrics/decision/hypothesis/non-claims,
  etc) — 11 passed.
- P2 review30: test_end is only the evaluation window boundary; unresolved
  exits extending beyond it (e.g. exit deferral/terminal extension/long
  suspension) remain UNPROVABLE and H1 data gates may report PARTIAL/FAIL —
  this is reported honestly and never repaired by changing dates or rules.
- **This is a pre-registration protocol, NOT evidence of alpha or a prospective
  result.** It cannot be evaluated until future data through 2028-06-30 are
  collected and the run is executed; no outcomes have been observed. Past
  2016-2025 primary/extended runs are not part of H1. Registration timestamp is
  the file's declared time plus git commit time; both are auditable now and
  precede the 2027 cohort. The `--require-git-commit` run passed: both files are
  tracked, identical to HEAD after LF normalization, worktree clean, and the
  verified git commit times are **2026-12-18T18:43:05+08:00** (definition) and
  **18:44:13+08:00** (original protocol commit; subsequent metadata-only edits
  are on the same day; current times are in the verification evidence) — both
  before 2027-05-06. Definition sha256 is
  the LF-normalized hash `5dcb2dbc…` (portable across CRLF/LF checkouts);
  normalized config hash `f1492a82…`; verification evidence is
  `.planning/2026-12-17-backtest-completion/forward_preregistration_verification.json`.

### PIT debt/capex official-source feasibility (trusted P industry panel still blocked)

Read-only formal-DB probes (`debt_capex_pit_source_feasibility.json`,
`debt-capex-pit-source-feasibility.md`): **no existing source provides both
official historical statement line items and announcement available_at/version
for debt components or capex**. Alpha `financial_history_observation` has **18 named fields + 1 NULL bucket
(19 distinct)**, 5,279,510 rows (NULL bucket 1,441,020), with no short/long
borrowings, bonds, lease, due-1y or capex (pit_certified=0; period_end up to
2026-12-31 only 2 rows, main through 2026-09-30); CNINFO
`financial_statement_version` is a **small whole table of 620 rows/11 stocks/60
fields** with none of these (pit0; the earlier 3–4 stocks was a sample);
`balance_sheet` has historical short/long loans, bonds payable and lease
liabilities columns but **no announcement_id/available_at/version**;
**formal-DB `csmar_balance_items` (57 cols) does NOT contain the declared
A002101000/A002201000/A002203000/A002211000 debt-component columns** (its
debt-like columns are only A002105000/A002204000/A002212000/A002205..A002210),
so CSMAR balance-items debt history is not available and must not be cited as a
source; `csmar_cashflow_items` has capex C002006000 but only source/fetch_time/
batch_id (no announcement timing/version). Formal-DB column scan shows debt
components ∩ announcement-timed tables = empty and capex ∩ announcement-timed
tables = empty; only balance_sheet holds both debt and capex raw columns but
lacks timing/version. `balance_sheet_ext` covers only 2025–2026 with fetch_time;
`cash_flow_activity.capex`/`indicator_ext.capex` are untimed or derived. Hence PIT-certified ROIC/capex/fcf cannot be produced from current
data; the L-only descriptive repair (review29) is the maximum honest use now.
Next required step: collect official annual-report line items (short-term
borrowings, long-term borrowings, bonds payable, non-current liabilities due
within 1y, lease liabilities; capex cash-flow items) with announcement timing,
version/revision provenance and raw evidence, validate against existing
snapshots, independently certify mapping, then rerun P industry panel; industry
label certification remains a separate blocker.

**EM report-period line-item pilot (new candidate public source; NOT PIT-certified):**
Since the formal-DB scan showed no existing PIT-timed debt/capex source, a
public Eastmoney F10 report-period pilot was run (`em_pit_lineitem_pilot_evidence.json`,
`em-pit-lineitem-pilot-report.md`, raw selected rows under `em-pit-lineitem-pilot/`).
`akshare.stock_balance_sheet_by_report_em` / `stock_cash_flow_sheet_by_report_em`
return report-period rows with `REPORT_DATE`, `NOTICE_DATE`, `UPDATE_DATE` and
line items SHORT_LOAN, LONG_LOAN, BOND_PAYABLE, NONCURRENT_LIAB_1YEAR,
LEASE_LIAB, CONSTRUCT_LONG_ASSET. **30 stocks requested, 28 fetched** (601989
and 603056 failed with KeyError:'data' after 3 retries; recorded, not
fabricated); balance 1,796 rows (535 annual), cashflow 1,777 rows (506
annual); **600837 has annual rows only through 2023** (2024 missing; delisted/
merged sample, not fabricated); 2024 annual rows for 27 stocks. 2024 component
non-null counts among 27: SHORT_LOAN20 / LONG_LOAN15 / BOND_PAYABLE10 /
NONCURRENT_LIAB_1YEAR23 / LEASE_LIAB24; banks/insurers differ and lack
operating_profit/tax so ROIC stays null.
- **Agreement**: Alpha `interest_bearing_debt` (excl. lease) equals EM
  short+long+bond+due-1y **27/27**, but **3 of those 27 — 301012, 301353,
  000651 — are staging `observation_kind=quarterly_report` at 2024-12-31, not
  annual_report** (values 327,266,967.81 / 35,134,636.55 / 72,816,524,481.24
  match EM annual line items); annual-report-only agreement is **24/27**; do
  not describe all 27 as annual-report provenance. Alpha `capex` equals EM
  CONSTRUCT_LONG_ASSET **27/27**. **2024 non-null counts include legitimate
  zeros** (002706 LONG_LOAN=0.0, BOND_PAYABLE=0.0; non-null ≠ positive). DB balance_sheet 2024 components equal where present (short20 /
  long15 / bond9 / lease24; 0 neq) but DB is missing many values (short7 /
  long12 / bond18 / lease3) → EM fills gaps. DB `cash_flow_activity.capex`
  agrees 26/27; the one difference is 603288 海天味业 (EM/Alpha 1,576,229,554.19
  vs DB 1,575,700,218.89, ~0.03% — reconcile before certification).
- **Timing counts**: balance annual UPDATE>NOTICE 371/535; **cashflow annual
  326/506**; 2024/2025 annual each 27/27. The 603288 海天 capex difference was
  not individually reconciled this round; EM latest-updated rows **cannot** be
  used as PIT source (NOTICE would leak later restatements; conservative UPDATE
  is 2026 and misses the 2025-05-06 cutoff) — candidate only, at most explicit
  non-PIT descriptive.
- **Candidate formula (NOT certified yet)**: `debt_incl_lease = SHORT_LOAN +
  LONG_LOAN + BOND_PAYABLE + NONCURRENT_LIAB_1YEAR + LEASE_LIAB` (non-null sum,
  require ≥1 component, never fill zero). Alpha debt excludes lease;
  incl-lease adds it (e.g. 000002 365.018bn +16.893bn =381.911bn; 601318
  1,184.744bn+8.801bn; 600519 111.951m+313.906m). Whether part of LEASE_LIAB
  due within 1y is already in NONCURRENT_LIAB_1YEAR is not ruled out → mapping
  audit required to prevent double counting; do not certify as-is.
- **PIT timing caveat (critical)**: the endpoint returns ONE latest-updated row
  per report period (no version history); NOTICE_DATE is the original notice,
  UPDATE_DATE is a later update/restatement. **All 27/27 2024 annual rows and all
  27/27 2025 annual rows have UPDATE_DATE>NOTICE_DATE; all annual 371/535** (e.g.
  600519 2024 notice 2025-04-03 / update 2026-04-17; 000002 2025-04-01 /
  2026-04-01; 600036 2025-03-26 / 2026-03-28). Latest values must **not** be
  treated as available at NOTICE_DATE (would leak later restatements); PIT needs
  original announcement versions (CNINFO/PDF) or conservative availability=
  UPDATE_DATE (which is too late for 2025-05 cutoffs). The pilot is a viable
  candidate source, **not PIT-certified**; next steps: full-market staged
  collection with retries/raw hashes, original-version extraction and mapping
  audit (lease double-count, 603288 capex, 600837-type missing), then independent
  certification. P trusted industry panel remains blocked; do not call PIT fixed.

Independent flash review31 passed the EM report-period debt/capex pilot as a feasible candidate public source (not PIT-certified; no DB/code writes; no overclaim): 28/30 fetched with failures recorded, Alpha debt 27/27 (3 quarterly_report provenance disclosed; annual-only 24/27) and capex 27/27 agree, DB components no-neq/missing documented, NOTICE vs UPDATE latest-updated risk blocks any direct PIT use, lease double-count and 603288 capex need audit, 600837-type missing recorded; P industry panel/ROIC/trusted industry quant remain blocked; primary9/9/22 and extended10/10 structural-post-selection unchanged.

**Resumable EM collection — shard1 progress (first 160 of 5,481; NOT PIT):
** `scripts/collect_em_debt_capex.py` (commit b8cb6b9; 3 mock tests passed:
symbol mapping, record cleaning/hash determinism, resume/limit/failure/retry)
now collects the EM report-period line items into resumable append-only JSONL
under `em-debt-capex-full/` (never writes DB/formal data). Batch 1 requested the
first 160 SSE/SZSE A codes: **143 succeeded / 17 failed**, 391 attempts,
19:06:54→19:14:24 at workers4 (~21 codes/min; naive full-market estimate ~4.3h);
143/5,481 completed (2.61%), 17 failed, **5,321 not yet attempted**. Evidence:
`em_debt_capex_shard1_progress_evidence.json`, `em-debt-capex-collection-progress.md`.
- **Failure/coverage finding (important)**: all 17 failures were both-statement
  `KeyError:'data'` after retries and **all 17 are `is_listed=False`
  (delisted/ST-legacy: 000004,000005,000016,000018,000023,000024,000033,000038,
  000040,000046,000150,000413,000416,000418,000502,000511,000540)**; the first
  160 codes contain 17 delisted names and **0 delisted succeeded**, while all
  143 successes are currently listed. **EM report-period API covers the
  currently-listed sample but not delisted history** — a separate delisted/
  legacy source (CNINFO/PDF or alternative) is required for the full ever-listed
  universe. Failures were recorded, not fabricated.
- Coverage: balance 16,396 rows/annual 4,755; cashflow 14,691/annual 3,965;
  2024 annual rows for 143 codes; 2024 non-null SHORT_LOAN119/LONG_LOAN114/
  BOND_PAYABLE47/NONCURRENT_LIAB_1YEAR139/LEASE_LIAB135.
- Timing: **143/143 2024 annual rows have UPDATE_DATE>NOTICE_DATE**; balance
  annual 2,351/4,755 and cashflow annual 2,147/3,965 too → latest-updated
  values cannot be PIT at NOTICE date; conservative UPDATE is 2026 and misses
  the 2025-05 cutoff. **NOT PIT-certified.**
- 2024 vs Alpha: debt-excl-lease **eq137 / neq1 / missing5**; the 137 eq consist
  of **101 annual_report + 36 quarterly_report** staging observations (annual-
  only eq101/neq1); **neq = 000513 丽珠集团: EM short+long+due 3,969,477,198.36 vs Alpha
  latest interest_bearing_debt 5,905,625.23 — a major discrepancy (Alpha
  ORIGINAL 2025-03-28 = 3,969,477,198.36 = EM/DB; Alpha latest 2026-03-26 is
  anomalous) requiring official-report reconciliation; do not assert either
  side correct**; missing5 = 000001 bank (EM bond695.2bn+lease5.41bn, Alpha debt
  missing), 000410/000528/000539 (EM components present, Alpha missing), 000563
  (both missing; EM only lease). Capex: **eq135 / neq2 / missing6**; neq =
  **000090 天健 EM145,396,995.68 vs Alpha1,302,507.26** and **000513 丽珠
  EM570,155,693.35 vs Alpha94,945,905.22** → official annual-report
  reconciliation required. The collector validates the candidate pipeline but
  these gaps + delisted failure + latest-updated timing block any PIT/ROIC/
  trusted industry-panel use; next: resume remaining 5,321 (benchmark higher
  workers), add delisted source, original-version/external reconciliation,
  mapping audit, then independent certification. P industry panel remains
  blocked.

**Precision/review32 notes for shard1 (no data rerun):** the 2024 Alpha comparison uses the
**latest available_at version per (code, field)** at 2024-12-31 (staging has
annual/quarterly rows; using first/original rows would give 129eq/9neq —
e.g. 000058/000423/000422/000425/000498/000523/000552/000561 latest 2026-updated
Alpha equals EM while older first rows differ). With the latest-version rule:
debt eq137+neq1+missing5 (annual 101eq+1neq + quarterly 36eq); capex
eq135+neq2+missing6. The corrected 000513 EM debt-excl value is
**3,969,477,198.36** (short2.455bn+long1.465735112bn+due48.742m); Alpha ORIGINAL
(2025-03-28) and DB components also equal 3,969,477,198.36/capex570,155,693.35,
whereas Alpha LATEST (2026-03-26) shows 5,905,625.23/94,945,905.22; for 000090,
EM/DB capex 145,396,995.68 vs Alpha latest 1,302,507.26 (Alpha only one capex
row). These are **unresolved Alpha-latest anomalies requiring official annual
report reconciliation**; do not call EM wrong or Alpha correct. Collector P2
(non-blocking, before full scale): a single-table success with the other table
failing currently makes the whole code a failure (current 17 failures had both
tables fail, no loss; add balance_ok/cashflow_ok + partial ledger/retry-failed-
only-table); retry_failed todo order remains code order/limit may pick
unattempted first; failure-file rewrite before retry is non-atomic; workers<=1
serial branch lacks worker-exception catch; attempts_sum includes both tables
(391=289 success attempts +17×6 fail attempts).

**Collector P2 hardening + shard2 (cumulative 427 completed / 53 failed / 5,001 remaining; NOT PIT):**
commit **5f0edba** hardened `scripts/collect_em_debt_capex.py` before scaling
(5 mock tests passed): one-statement success goes to append-only
`partial.jsonl` with `balance_ok/cashflow_ok` flags and is **not** counted
complete; failures/partial journals are append-only history (no pre-retry
rewrite; completed wins in remaining counts); `retry_failed` prioritises
failed/partial codes before new ones under `--limit`; serial workers<=1 catches
worker exceptions; meta distinguishes completed/failed_remaining/journal code
counts. Batch2 requested 320 new codes at workers8: **284 succeeded / 36
failed**, 784 attempts, 19:22:19→19:30:52 (8.55 min, **~37.4 codes/min**, ~1.76x
vs workers4's 21.3), partial0. Cumulative (first 480 unique codes in order):
**427 completed (7.79%), 53 failed remaining, 0 partial, 5,001 not yet
attempted**.
- **Coverage rule confirmed across 480 codes**: the 427 successes are
  **427/427 `is_listed=True`**, the 53 failures are **53/53 `is_listed=False`**
  (listed failures 0; delisted successes 0). EM report-period data covers the
  currently-listed sample fully and delisted history not at all; a separate
  delisted source is required.
- Coverage: balance 46,330 rows/annual 13,286; cashflow 42,705/annual 11,524;
  2024 annual rows for 427 codes; 2024 non-null SHORT365/LONG327/BOND108/
  DUE404/LEASE385; **2024 UPDATE>NOTICE 427/427**; balance annual 6,819/13,286,
  cashflow annual 6,286/11,524 → latest-updated, NOT PIT.
- 2024 vs Alpha (latest-available_at version): debt-excl **eq407 / neq2 /
  missing18**; eq+neq = annual_report 324 (322eq+2neq) + quarterly_report 85eq;
  **neq: 000513 丽珠 (EM3,969,477,198.36 vs Alpha latest5,905,625.23; Alpha
  original/DB=EM) and NEW 000987 越秀资本 (EM97,858,494,684.19 vs Alpha latest
  137,916,067,016.71 — Alpha larger by ~40bn; source/scope/unit/restatement
  unknown)**; missing18 (banks etc, no zero-fill). Capex **eq411 / neq2 /
  missing14**; neq = 000090 天健 (EM145,396,995.68 vs Alpha latest1,302,507.26)
  and 000513 (EM570,155,693.35 vs Alpha latest94,945,905.22). These are
  unresolved discrepancies requiring official annual-report original-version
  reconciliation; do not assume Alpha or EM correct. Remaining 5,001 not yet
  attempted; next trials workers12/16 possible; delisted source + original
  versions + mapping audit required before any PIT certification. P industry
  panel remains blocked.

**review33 precision notes (no code/data rerun):** 000987's gap is better localized:
EM SHORT7,244,317,661.60 + LONG57,911,267,742.26 + BOND32,702,909,280.33 + DUE1Y=NULL
=97,858,494,684.19; Alpha latest debt137,916,067,016.71 (avail2025-04-07); gap
40,057,572,332.52. EM and Alpha have **identical total_liabilities
173,902,694,812.02 and total_equity45,909,046,046.41**, and Alpha capex
253,221,153.86 equals EM/DB → same aggregate statements, not a unit error or
overall restatement; the gap is likely Alpha including interest-bearing
components (due-1y/other debt) that EM reports NULL (DB has no due1y2024, ext
missing). Needs official annual-report confirmation — do not call EM wrong or
Alpha right. 000513/000987 debt and 000090/000513 capex remain unresolved
source discrepancies. Comparison method: latest available_at version;
eq+neq409=annual324(eq322+neq2)+quarterly85eq (annual-only eq322/neq2). P2
semantics: journal totals are distinct code keys not attempt lines;
retried_failed_or_partial is the eligible retry set (with --limit the actual
retried can be fewer); skipped_failed includes partial when not retrying;
partial_total_after counts partial codes not failed/completed (a partial later
retried-and-failed gives 0 while journal history remains); retry_failed
re-fetches both statements (future: retry only failed table/merge partial);
empty DataFrame/rows0 would count as statement success with rows0 stats (not
triggered; partial0). Remaining 5,001 not attempted; delisted source,
original-version reconciliation and mapping audit (due/lease) precede any
certification; P remains blocked.

**Delisted-endpoint fallback + retry recovery + shard3 (cumulative 926 completed / 1 failed remaining / 4,554 remaining; NOT PIT):**
A delisted-specific public Eastmoney report-period endpoint was found and integrated:
`akshare.stock_balance_sheet_by_report_delisted_em` / `stock_cash_flow_sheet_by_report_delisted_em`
work for delisted codes where the listed endpoint returns KeyError:'data'
(tested 000004/000005/000024/000418/000511/000540; annual rows to 2025 etc).
`scripts/collect_em_debt_capex.py` (commit **22c7678**; 7 mock tests passed/ruff)
now tries the listed endpoint then the delisted endpoint as fallback per
statement, recording `balance_endpoint/cashflow_endpoint`,
`delisted_endpoint_used` and endpoint-specific errors; same latest-updated
NOTICE/UPDATE semantics (still NOT PIT).
- Batch3 `--retry-failed --limit500 --workers10`: 53 retry + 447 new; 19:39:55→19:48:37
  (8.70 min, **~57.5 codes/min**, 1.54x workers8's 37.4, 2.70x workers4's 21.3);
  **499 succeeded / 1 failed**; attempts1442; partial0.
- Cumulative: attempted **927** (first 927 codes), **completed 926 (16.89%)**,
  failed-remaining **1**, partial0, **4,554 not yet attempted**.
- **Delisted recovery**: **52/53** previously failed delisted codes recovered via
  delisted endpoint; records = listed854 + delisted72 (`delisted_endpoint_used`
  72); attempted delisted73 → success72 / fail1; listed854/854 success. Only
  **000627 天茂集团** (delisted out2025-09-30) fails both endpoints (listed
  KeyError; delisted TypeError NoneType subscriptable); old failure journal
  retained. Delisted coverage improved from 0/53 to 72/73 attempted.
- Coverage: balance 82,071 rows/annual 23,415; cashflow 78,609/annual 21,314;
  2024 annual rows 898 codes (both statements); 2024 non-null SHORT757/LONG626/
  BOND188/DUE848/LEASE793; **2024 UPDATE>NOTICE 896/898**; the two exceptions
  are delisted late reports 000005 (notice=update2025-11-20) and 000587
  (2026-04-30); balance annual 13,783/23,415, cashflow annual 12,751/21,314.
- 2024 vs Alpha (latest-available): debt **eq821 / neq3 / missing74**;
  eq+neq824=annual648(eq645+neq3)+quarterly176eq; **neq: 000513 丽珠,
  000987 越秀, and NEW 001227 兰州银行 (EM23,469,341,341.24 vs Alpha latest
  38,557,010,298.88; Alpha larger ~15.088bn; bank; EM/original/DB all agree; Alpha 2026 latest differs in debt, capex AND total_liabilities (+38.449bn) / total_equity (−0.448bn? — equity −0.774bn), so this is NOT merely a missing due1y; more consistent with an Alpha 2026 restatement/scope difference; official annual report needed; do not call either side correct)**; missing74 no zero-fill. Capex
  **eq834 / neq3 / missing61**; neq = 000090, 000513, **001227 (EM115,139,129.07
  vs Alpha166,158,137.16)**. All are unresolved discrepancies requiring
  official annual-report reconciliation; do not assume either side correct.
  Remaining 4,554 (~1.3h at 57.5/min; workers12/16 possible); resolve 000627 via
  alternate source; official original-version reconciliation + mapping audit
  (due1y/lease/other debt, banks) precede any PIT certification. P industry
  panel remains blocked.

**review34 precision notes (no code/data rerun):** 001227 兰州银行 is better localized:
EM 2024 debt23,469,341,341.24 / capex115,139,129.07 / total_liabilities
450,395,516,162.12 / total_equity35,889,411,307.09 equal Alpha ORIGINAL
(2025-04-29) and DB components; Alpha LATEST (2026-04-29) shows
debt38,557,010,298.88 / capex166,158,137.16 **and total_liabilities
488,844,483,427.19 (+38.449bn) and total_equity35,889,411,307.09→35,115,481,328.20
(−0.774bn) all differ**; EM UPDATE_DATE2026-04-28 yet values remain original →
not merely a missing due1y; more consistent with an Alpha 2026 restatement/
version or scope difference vs EM/original/DB inconsistency. Official annual
report needed; do not call EM wrong or Alpha right. Legacy 427 shard1 records
have endpoint None because endpoint fields were added later (expected, not an
endpoint anomaly). Fallback triggers on ANY listed-request failure (not only
delisted codes/KeyError; currently listed failures=0); per-statement attempts
max 2×max_attempts (listed+delisted), total up to 4× (000627 attempts12
correct). Next: 4,554 remaining (workers12/16 monitor error rate); resolve
000627 via alternate source; delisted endpoint also latest-updated (same PIT
timing caveat); CNINFO/PDF original-version reconciliation
(000513/000987/001227/000090 etc); mapping audit (lease/due/other debt, banks)
precedes certification; P remains blocked.

Certified/long-term claims require: all history/status/terminal coverage gates,
total-return benchmark, clean action/return evidence, frozen pre-registration
evidence with committed `source_commit`, walk-forward/OOS roles, and
independent review. See `docs/STATUS.md` for current blockers.

## Output safety

The CLI prints a compact summary including `verdict`, `reason_codes`,
`selection_verified`, `walk_forward` and `oos_claimable`. `PARTIAL`/`FAIL` is
never rendered as success. Full per-cohort gates, per-stock annual-metric
provenance and audit metadata are in the output file.
