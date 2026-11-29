---
title: 更新日志体检后的四项修复（新股 TTM 历史、股本名称归一化、日志轮转降噪、内存有界与归还）
status: approved
category: reports
created: 2026-11-28
last-reviewed: 2026-11-28
audit-method: 1000 份运行日志取证 + 源侧直连复现 + 4 个并行 worker 定点修复 + 定向回归
---

# 更新日志体检后的四项修复（2026-11-28）

> **这份文件是权威记录。** 用户要求「把排查出来的问题都完成修复」，并明确「限速先不跑」。
> 本文记录**每个问题的定性依据**（代码本来是 bug、还是公司没数据、还是免费源没数据）、
> **修法落点**、**验证证据**、以及**明确没做的事**。

## 0. 结论先行

| # | 问题 | 定性 | 修法 | 状态 |
|---|---|---|---|---|
| 1 | 38 只新股 `TTM 数据不足`，`revenue_yoy` 等全空 | **代码 bug**（`num="1"` 写死；源侧其实有 10~34 期） | 请求期数按本地已有期数动态给；历史残缺时整段重写；存量并入补齐集合 | ✅ 已修 |
| 2 | 10 只科创板股 `name_mismatch` 拒收回填 | **代码 bug**（名称校验只剥前缀、不剥 `-U/-W` 后缀；且与回填脚本口径分叉） | 抽出唯一口径 `app/core/share_name.py`，适配器与脚本共用 | ✅ 已修 |
| 3 | 2 只「源侧尚未发布」 | **不是 bug**（`600381 *ST春天` / `603398 *ST沐邦` 当日停牌，腾讯确无该日 K 线） | 只补可观测性：日志打出具体代码 | ✅ 已修（日志） |
| 4 | `auto-update-child.log` 109 MB 无轮转 + 41% 噪音 | **设计缺失** | 50 MB×3 大小轮转 + 降噪（价格逐请求 INFO→DEBUG、pandas 副本警告、httpx INFO） | ✅ 已修 |
| 5 | Web 进程峰值工作集 6,775 MB / 私有 7,686 MB | **代码效率**（归档校验把几十 GB BLOB 拉回 Python 逐行 sha256） | 校验改在 DuckDB 内 `sha256()` 聚合，只回 COUNT；另加 `release_memory()` 在更新后归还 | ✅ 已修 |
| 6 | 价格阶段 39.4 分钟 = 0.2 s 全局限速 | **不是 bug**（限速是风控红线） | 用户明确「限速先不跑」→ 本轮不动 | ⏸ 未做 |

---

## 1. 三个瑕疵的取证

### 1.1 38 只 TTM：源侧有数据，是我们只要了 1 期

- 38 只全部是 2026-08-03 ~ 10-15 上市新股，三张表**各只有 1 行**且都是 2026-09-30。
- 直接调 `akshare.stock_profit_sheet_by_report_em`：`920025` **34 期**（2008-12-31 起）、`601123` 25 期、`920298` 12 期、`688836` 10 期。
- 用项目自己的 `SinaAdapter` 复现：`extra_params={"num":"1"}` → **1 期**；`num="1000"` → **33 期**。
- 根因：`app/core/update.py` 的 `_fetch_financial_trio` 写死 `extra_params={"num": "1"}`，而财报首要源 sina **会按 num 截断**（`sina_adapter.py` 读 `extra_params["num"]`，缺省才 1000）；`akshare_eastmoney` 忽略 num → 所以只有落在 sina 上的股票被截断。
- 二次伤害：即使改大 num，落库前还有 `report_date > latest_local` 过滤，旧期仍会被丢掉。

### 1.2 10 只 name_mismatch：本地干净简称 vs 腾讯带监管后缀

`688031 星环科技` vs 腾讯 `星环科技-U`；`688158 优刻得` vs `优刻得-W`（`-U`=科创板未盈利、`-W`=同股不同权）。
`_SHARE_NAME_PREFIX_RE = r"^(?:\*?ST|XD|XR|DR|N|C)+"` **只剥前缀**，比较又是严格相等 → 10 只全被拒。

并且两处实现已经分叉：适配器严格相等，`scripts/rebuild_share_capital.py` 用子串容忍 —— 同一只股票在增量回填里被拒、在重建脚本里却可能通过。

### 1.3 2 只「源侧尚未发布」：实测源侧确实没有

库里 `latest_price_date`：5,565 只 = 2026-11-27；`600381`、`603398` 停在 **2026-11-26**。
直接问腾讯 fqkline：这两只最后一根 K 线就是 2026-11-26 → **不是我们的 bug**，是 \*ST 当日停牌/待披露。
另 8 只长期停牌股（\*ST清越/岭南/卓然、珠免集团、山鹰国际…）价格停在停牌前最后交易日，同属正常。

---

## 2. 修法落点

### 2.1 新增 `app/core/update_parts/financial_history.py`（问题 1）

模块级函数 + 显式传 `owner`（与 `prices_step.py` 同一范式），`update.py` 只留薄委托：

| 函数 | 作用 |
|---|---|
| `count_financial_periods(owner, code, data_type)` | 本地已有报告期数；**查询失败保守返回 0**（多取一次是幂等重写，少取一次是永久缺口） |
| `fetch_num(periods)` | `periods >= 10` → `"1"`（增量）；否则 `"1000"`（整段历史） |
| `rows_to_write(periods, rows, latest_local)` | 历史残缺时**整段返回**，不再按最新期过滤（否则补齐是空转） |
| `thin_codes(owner)` | 已上市但某张表只有 **1~4 期**的股票（`<5` 含 0 期的已被 `has_core_financials=false` 覆盖） |
| `replenish_missing_core_data(owner, max_stocks)` | 原判据只看"字段是否存在"→ 永远选不到那 38 只；这里并入 `thin_codes`，复用 `refetch_financial_trio` 写入 | 

> 副产品：`update.py` 从 **5,261 → 5,187 行**，把 HEAD 上本来就红的 `UPDATE_PY_MAX_LINES=5226` 棘轮**修绿**了。

### 2.2 新增 `app/core/share_name.py`（问题 2）

`clean_share_name()` 循环剥**前缀**（`*ST/ST/XD/XR/DR/N/C`）与**后缀**（`-(U|W|V|UW|WV|UWD|WD|D)$`）；
`share_names_match()` 清理后任一侧为空 → False（不放水）、相等 → True、否则双方 ≥2 字才允许子串容忍。
适配器 `_validate_tencent_share_quote` 与回填脚本 `rebuild_share_capital.py` **都改为调用它**，口径不再分叉。

### 2.3 日志轮转 + 降噪（问题 4）

- 新增 `app/core/log_setup.py`：
  - `open_child_log(path, max_bytes=50MB, backups=3)` —— 子进程 stdout 的重定向目标不能走 `RotatingFileHandler`，改成"打开前按大小滚动 + 占用中删除失败只跳过"。
  - `silence_known_noise()` —— pandas 副本警告按 **message** 过滤（不 import pandas，避免启动期加载）；`httpx`/`httpcore` 降 WARNING。
- `app/core/adapters/manager.py`：**价格类**逐请求日志（"尝试/成功/进度"）降 DEBUG，其余 data_type 保持 INFO；`legal_empty`、失败、异常类**一律不动**。

### 2.4 内存（问题 5）

- `app/core/data_quality.py::_archive_hash_mismatch_rows`：旧实现是
  `SELECT raw_response_hash, payload FROM raw_response_archive_all ...` 把命中的 payload **全部拉回 Python 逐行 hashlib 比对**——正式库归档是 26 GB BLOB。现改为
  在 DuckDB 内 `sha256(CAST(payload AS BLOB))` 与登记 hash 比较、只回一个 `COUNT(*)`，内存由 DuckDB 流式聚合承担；DuckDB 无 `sha256` 时退回**键集分页**（每页 500 行），内存与表规模无关。语义逐条钉死：payload 为 NULL 不计、hash 为 NULL 计失配、其余小写十六进制比对。
- `app/core/storage/duckdb_store.py::release_memory()`（新增，纯追加）：`gc.collect() → CHECKPOINT → gc.collect()`，零等待试写锁，**绝不抛异常**、不推进 `content_epoch`（不会让刚预热的指纹失效）。
- `app/web/main.py`：更新后的筛选体检跑完（结论已落库）才调用 `release_memory()`，best-effort。

---

## 3. 验证

| 项 | 命令 | 结果 |
|---|---|---|
| 静态检查 | `uv run --locked ruff check <18 个改动文件>` | All checks passed |
| 新增测试 | `scoped_pytest` × 6 个新文件（share_name / financial_history / log_setup / duckdb_release_memory / archive_hash_mismatch_sql / 存量补齐） | 全绿（44 + 7 + 37 等） |
| 相邻回归 | `test_adapter_prices_and_listing` `test_adapter_manager_contract` | 21 passed |
| 数据质量相关 | `tests/regression -k "data_quality or archive or readiness"` | **218 passed** |
| 反返工门禁 | `uv run --locked python scripts/check_rework_guards.py` | 通过（10 组规则） |

---

## 4. 明确没做的事（以及为什么）

1. **限速**（`rate_limit_interval.tencent 0.2`）：用户明确"限速先不跑"。历史证据：并发已饱和（`reports/118` + 全局锁），0.2 s 是校准过的最低档（`evidence-source-rates-2026-08-07.json`），0.1 s 有 baostock 90 s 惩罚先例（`reports/57`）。要动必须走有界小样本校准 + evidence 回写。
2. **体检改增量账本（D1）**：设计已出（`.planning/2026-11-28-memory/audit.md`），但需要所有写路径记账，漏一处就是假绿，须单独立项。
3. ~~存量 57 只的历史补齐要跑一次命令~~ → **2026-11-29 已在正式库执行完毕**，见 §6。
4. **`test_update_structure.py::test_getsource_sites_match_registry` 在 HEAD 就是红的**（`tests/regression/test_floating_blacklist_rules.py:238` 用了 `inspect.getsource` 未登记），与本轮无关，未擅自改动。

---

## 6. 正式库执行记录（2026-11-29，停服窗口）

服务已停（端口 8765 释放、无 python 进程、`data/.locks` 为空）后按顺序执行，全部有前后对照：

| 步骤 | 命令 | 结果 |
|---|---|---|
| ① 单只微验证 | `refetch_financial_trio("920025")` | 期数 **1/1/1 → 31/33/33**，三表均 `status=success` |
| ② 存量补齐 | `vd.bat data replenish_missing_core_data` | **targeted 43 / completed 43 / failed 0**；`history_backfill: candidates 37, succeeded 37, failed []`；`snapshot_recompute: 43/43 success, not_ready 0` |
| ③ 补 920025 指标 | `_recompute_snapshots(["920025"])` | 1/1 success（微验证那只没进 ② 的 completed_codes，故单独重算） |
| ④ 股本口径验证 | `vd.bat data refresh_universe` | 5,581 只、`share_capital_missing 0`；10 只带后缀股**全部通过名称校验**（实测 10 接受 / 0 拒绝） |
| ⑤ 股本指标重算 | `_recompute_snapshots(<10 只代码>)` | 10/10 success |

### 前后对照（正式库实测）

| 指标 | before | after |
|---|---|---|
| `balance_sheet` 行数 | 361,484 | **361,986**（+502） |
| `income_statement` 行数 | 371,252 | **371,841**（+589） |
| `cash_flow` 行数 | 358,862 | **359,449**（+587） |
| 已上市但某表 **<5 期** 的股票 | **44 只** | **0 只** |
| `indicator_snapshot.revenue_yoy` 为空 | **38** | **0 / 5,581** |
| 发布门禁 `snapshot_publish_gate` | — | `ready=true, hard_block=false, violation_count=0, quarantined=[]`（5,581 只） |

重点股（期数）：`920025` 1→31/33/33；`301660` 1→8/9/9；`601123` 1→17/18/18；`688836` 1→8/10/10；`920298` 1→10/12/12。

### 股本口径变化（需要业务方复核的 3 只）

10 只带 `-U/-W` 后缀的科创板股名称校验通过后，SSE 路径用腾讯行情覆盖了本地股本。其中 4 只有实质变化：

| 代码 | 本地 → 腾讯 | 幅度 |
|---|---|---|
| 688031 星环科技 | total 121,135,916 → **135,146,716** | +11.6% |
| 688062 迈威生物 | circ 230,240,000 → **399,600,000** | **+73.6%** |
| 688197 首药控股 | circ 64,004,882 → **148,719,343** | **+132%** |
| 688158 / 688213 | total、circ 均有小幅变化 | +0.3% / +9.6% |

688062、688197 的流通股本跳升明显（疑与 A+H 口径或解禁有关），**建议业务侧复核这两只的流通市值口径**；已确认发布门禁不受影响（`circ<=total` 全部成立）。

---

## 5. 证据索引

| 结论 | 证据 |
|---|---|
| 源侧有 10~34 期、我们只要 1 期 | `.planning/2026-11-28-update-and-perf-review/probe_source_ttm.py`、`probe_sina_num.py` |
| 38 只/57 只期数分布 | 同目录 `diag_ttm.py` 输出（1 期=38 只，4~10 期=19 只） |
| 10 只名称差异 | 同目录 `diag_name_mismatch.py`（本地名 vs 腾讯名对照表） |
| 2 只源侧真无数据 | 腾讯 fqkline 实测最后一根 = 2026-11-26 |
| 109 MB 日志与噪音构成 | `.planning/2026-11-28-update-and-perf-review/report.md` §4/§5，`out/incident-2026-11-23-excerpt.log` |
| 内存峰值与成因 | 同目录 `appendix-a-diagnostics.md` §五；`.planning/2026-11-28-memory/audit.md` |
| 限速/并发历史实验 | `.planning/2026-11-28-update-and-perf-review/out/throughput-history.md` |
