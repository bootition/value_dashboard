---
title: 2026-12-29 STATUS 历史归档：reports/216 行业面板行（因 superseded 移出当前裁决）
status: historical
category: reports
created: 2026-12-29
last-reviewed: 2026-12-29
related: reports/216、reports/217
---

# 2026-12-29 STATUS 历史归档：reports/216 行业面板行

> 本文件仅作追溯：`reports/216` 已由 `reports/217` 取代（`superseded-by: reports/217_FULL_COMPLETION_2026-12-29`），其原 STATUS 当前裁决行按仓库规则逐字移入此处；当前结论见 `reports/217`、后续 `reports/218`（第二轮）与 `docs/STATUS.md`。**不构成当前结论。**

## 逐字归档行（原 docs/STATUS.md 2026-12-29 行）

| 行业历史面板升级为逐期 as-of 动态行业成员近似（2026-12-29，`reports/216`；独立复核见 `.planning/2026-12-28-backtest-next/reviews/review-asof-engine.md`、`review-asof-artifact.md`） | ✅ **研究用近似已升级为 as-of 近似（仍非认证 PIT、不可回测、不构成 alpha）**：`scripts/industry_screen.py` 新增 mode A 并设为默认：行业成员按 `available_at <= as_of 15:00` 的逐期季度标签动态选择（CSMAR Indcd；certified=0/pit_verified=0；不再用最新标签回填）；财务走 `l_descriptive` original-first + cutoff（`allow_latest=True` 仅并入 not_mapped 派生账本且同样 cutoff 过滤），股本/估值按 as-of。正式库只读 `--build --membership asof --source db` 重算 2018–2024：**A 1,949/2,128 ok（91.59%）**（旧 L 1,958/2,128，92.01%；只少 9 格在 2018–2019）；**338 只次**行业归属变化（2018 161 / 2019 120 / 2020 57；2021–2024 为 0）；**904 个指标格**值/空值变化（2018–2020 含成员+cutoff；2021–2024 成员 0 变化、322 格为纯 cutoff 效应）；逐年 verdict `PARTIAL`（`asof_uncertified_approximation`、`backtest_eligible=false`）、audit `pit_only=false/latest_restated_used=false/backtest_eligible=false`；warnings 含 `asof_uncertified_view`/`industry_labels_uncertified_asof_available_at_proxy`/`asof_uncertified_uses_not_mapped_derived_inputs`；null 带原因不填 0。artifact 默认 `.planning/2026-12-28-backtest-next/industry/industry_history_asof.json`（schema `industry_history_v1`、`mode=A`、`artifact_id=industry_history_2018_2024_A_asof_uncertified_approx_db`）；**旧 L latest-restated artifact（`.planning/2026-12-18-backtest-delivery/industry/industry_history.json`）保留为历史对照、不再作默认面板**（`--build --membership latest` 或 `--artifact` 旧路径仍可读）；A 的 `not_covered` 去掉 dynamic_asof、其余 8 项未覆盖保留。**口径边界**：A artifact 用 CLI 默认 `date_from=2014-04-02`（2703 交易日）与旧 L artifact 的 `2014-12-24`（2523）不是同一 snapshot（hash 不同；财务/行业/股本观测数相同）→ A/L 差异对照仅作方向参考、非严格同快照实验。**未做**：官方认证 PIT/C4 与 ROIC 原值、行业个股 5/10 年收益/PE-PB 10 年日频分位/10 年龙头/10 年波动/全行业份额/TTM、`backtest.industry_panel_history` 入正式库、Web 接入。（2026-12-29 更新：已扩为 25 指标、默认 artifact 换 `.planning/2026-12-29-full-completion/industry/industry_history_asof.json`、同快照 A/L 对照、面板历史已入 `backtest.industry_panel_history`；见 `reports/217` §3–§5；旧 16 指标 artifact 冻结为历史版本） | `reports/216`；`docs/evidence/evidence-industry-asof-2026-12-29.json`；`.planning/2026-12-28-backtest-next/`（industry/runs/diff/cli/reviews）；`scripts/industry_screen.py`、`app/core/backtest/industry_panel.py`、`app/core/backtest/engine.py`、`tests/regression/test_industry_asof_panel.py` |
