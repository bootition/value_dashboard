---
title: hk_prices 接入 26 步更新流程的代码审计（A1–A5 / B1–B4 / C1–C3，含实测复现与最小修复补丁）
status: approved
category: evidence
created: 2026-12-04
last-reviewed: 2026-12-04
method: 逐行读 4 个改动文件（对照 `git show f3eb847`）+ test profile 内 3 段实测脚本（stub 网络，零正式库写入）+ 父提交 96b7fe2 对照跑 + 前端单测实跑 + 全仓 grep 步骤名/配置键
related: commit f3eb847｜scripts/fetch_hk_prices.py｜app/core/update.py｜app/core/update_steps.py｜app/core/update_parts/flow.py｜app/core/quality/asset_health.py｜config/default.yaml｜docs/reports/207
---

# hk_prices 接入日常更新的代码审计（commit `f3eb847`）

> **审计对象**：commit `f3eb847`（提交树里的那一版；下文行号一律按 `git show f3eb847:<file>`）。
> 实测环境：`VD_ENV=test`，根 `C:\Users\…\Local\Temp\vdtest`，**未读写正式库**（正式库当时正被另一个更新进程持锁，见 §2.5 说明）。
>
> **一句话结论**：你最担心的那条**是真的**。`_refresh_hk_prices()` 从接入第一天起 100% 抛
> `ImportError`，被 `except Exception` 吞掉 → 步骤恒 `failed`、不阻断整轮、日志只有一行 warning。
> 修好这一行之后，还有 3 个会让"每天跑但等于没跑/永远 partial"的逻辑错误（队列饥饿、`up_to_date`
> 被 `job_status` 当 partial、deferred 一律降级），以及 3 个"下次还会静默停摆 3 周"的登记缺口
> （配置未登记、asset_health 无停摆探针、前端标签缺失），外加 **5 条被这次提交打红的既有回归测试**。

---

## 0. 一页纸结论（按严重度）

| 等级 | 问题 | 位置 | 一句话后果 |
|---|---|---|---|
| **P0 阻断（每天失败）** | `from app.core.storage.path_policy import PROJECT_ROOT` —— 该名不存在（只有 `_PROJECT_ROOT` 与 `project_root()`） | `app/core/update.py:1692,1694` | 步骤恒 `failed`，被吞掉，**H 股行情一天都没更新过**（与接之前等价） |
| **P1 会损坏口径** | `max_stocks=60` 截断前**不按陈旧度排序**，取的是 A 股代码序前 N（映射 ≈200） | `scripts/fetch_hk_prices.py:276` + `app/core/update.py:552-554` | 队列头每天重新变待补 → 尾部约 140 只**永远**补不到（实测 3 轮只刷同一只） |
| **P1 阻断"成功"信号** | `up_to_date` 当成 step status 透传 | `app/core/update.py:1708` + `scripts/fetch_hk_prices.py:271-274` | 无待补日 `aggregate_job_status` = **partial** → 整轮永不 success → `last_success_at` 不写 |
| **P2 让步骤永远 partial** | `deferred>0` 一律 `status="partial"` | `scripts/fetch_hk_prices.py:306` | 默认 60 < 映射 ≈200 → 每个交易日 `partial`（`job_status` 已明确"deferred 不是失败"） |
| **P2 回归测试红** | `report_step("hk_prices", …)` 让两个 `FakeOwner` 替身缺方法 | `app/core/update_parts/flow.py:742` | 5 条既有测试 `AttributeError`（父提交 37 passed，HEAD 5 failed） |
| **P3 下次还发现不了停摆** | `asset_health.MANUAL_CHAINS` 无 `hk_prices` 条目 | `app/core/quality/asset_health.py:281-349` | 本次事故（停 3 周无人知）的检测能力**仍为 0** |
| **P3 配置不可见** | `hk_prices_auto_enabled/max_stocks/deadline_seconds` 未登记进两份 `default.yaml` | `config/default.yaml:226-234`、`app/resources/config/default.yaml` 同处 | 默认值只活在代码里；开关无处可改（且 `0=不限` 被 `_load_update_config` 吞掉） |
| **P4 只是难看** | 前端 `AUTO_UPDATE_STAGE_LABELS` 缺 `hk_prices`（也缺 `floating_blacklist`）；`updateStepStatusLabel` 不认 `up_to_date` | `frontend/src/helpers/auto-update-progress.ts:24-51,153-186` | 界面显示"正在更新数据 / 未知状态"；其单测把 26 个名字硬编码 → **假绿** |
| **P4 文案过期** | "26 步"三处写死，实际 `len(STEP_ORDER)=28`（本提交前已 27） | `app/core/auto_update.py:83-84`、`docs/reference/CODE_MAP.md:62`、`frontend/tests/auto-update-progress.test.ts:70` | 数数就对不上，审计得反复重算 |
| **P4 观测丢失** | 事务异常时计数全丢（函数 raise 而非 return）；`failures` 明细不进 step | `scripts/fetch_hk_prices.py:301-304`、`app/core/update.py:1707-1714` | 失败当日只剩一行 `exception: …`，没有"已写几行/哪几只失败" |

---

## 1. 逐项检查表

### A1 `run_hk_prices_update()` 与 `main()` 的写库路径是否等价 —— **有问题（需修，中危）**

`main()` 写了 5 件 `run_hk_prices_update()` 没做的事，逐条判定：

| # | `main()` 做的事 | `run_` 是否漏 | 判定 |
|---|---|---|---|
| 1 | `init_duckdb_schema(duck)`（`fetch_hk_prices.py:497-499`） | **漏** | **需修**（见下，实测会 `CatalogException`） |
| 2 | `COPY hk_price_daily TO parquet` 备份（`:500-508`） | 漏 | **不必修**：全程只 `UPSERT` 新行、无 `DELETE`/`UPDATE` 覆盖既有 close（冲突时只改 `close/source/fetched_at`，来自源站真值），无需备份；但 docstring 只写"不备份"没写理由 → 建议补一句 |
| 3 | 写锁检查 ×3（`:370-372` 写前、`:510-512` 写前二次、`:554-557` 每批后） | 漏 | **不该照抄**（见下，照抄会 100% 自拒） |
| 4 | evidence JSON（`:566-585`） | 漏 | 可接受：更新流程由 `flow.py::persist_step_progress` 落 `job_logs`；但 `failures` 明细没进 step（见 P4） |
| 5 | `aborted` 语义（外部写锁 → `SystemExit(4)`） | 换成 `deferred` | 可接受（低频域步骤不许 exit） |

**1) schema init 缺失的实测后果**（drop 表后跑真函数）：

```
RAISED: CatalogException Catalog Error: Table with name hk_price_daily does not exist!
        Did you mean "fx_rate_daily"?
```

即：先把待补的 ≈200 只全抓完（网络全白跑），最后写库时抛异常 → 被 `_refresh_hk_prices` 吞成 `failed`。
正式库 v40 有该表，所以日常不炸；但**新库/回滚库/裁剪库第一次跑就是这种形态**，与 `main()` 不等价。

**2) 写锁检查：漏了反而对，但必须写清理由（否则下一个人会"补"回去并搞坏）**

- `any_write_lock_active()`（`storage/update_lock.py:228-230`）同时看
  `.value-dashboard.update.lock`（更新周期锁）与 `.duckdb.write.lock`（store 写锁）。
- CLI 的整轮更新本身就在 `with exclusive_update(duck.db_path)` 里（`app/cli/main.py:203` 等 6 处），
  所以**步骤里查它会命中自己的锁**。实测：
  ```
  ===== P8 any_write_lock_active() while the update cycle holds exclusive_update =====
  { "active": true }
  ```
  → 把 `main()` 的检查原样搬进 `run_hk_prices_update()` = 每次更新都自拒、一行都写不进去。
- **并发不会损坏库**：写路径走 `duck.transaction()` → `DuckDBStore._write_lock()`
  （`duckdb_store.py:1145-1216`，`.duckdb.write.lock` 原子 O_CREAT|O_EXCL + PID 校验）+ `assert_writes_allowed()`；
  语句级串行化 + `(stock_code, trade_date)` 幂等 `ON CONFLICT DO UPDATE`，两个写者交错也只会有"谁后写谁生效"，
  且两端写的是同源真值。**结论：不加写锁检查是对的**，但要在 docstring 里写明"为什么与 `main()` 不同"。

**修法（最小）**：`run_hk_prices_update()` 开头加一步"表存在性守卫"，缺表就明确跳过而不是白抓一轮：

```python
    # main() 会先 init_duckdb_schema()；本函数被日常流程调用时表已存在，
    # 但新库/回滚库第一次跑缺表会把整轮抓取白做（实测 CatalogException），
    # 故在此显式探测一次，缺表就跳过（不是失败）。
    try:
        duck.read_query("SELECT 1 FROM hk_price_daily LIMIT 1")
    except Exception:  # noqa: BLE001
        return {"status": "skipped", "reason": "hk_price_daily_missing",
                "updated": 0, "failed": 0}
```

### A2 `_build_targets(... full=False)` 调用是否正确 —— **通过**

- `main()` 的调用（`fetch_hk_prices.py:384-387`）：`_build_targets(mapping, existing, latest_a, start_date=args.start_date, end_date=end_date, full=False)`；
  `run_` 的调用（`:266-269`）：`_build_targets(mapping, existing, latest_a, start_date=date(2000,1,1), end_date=end_date, full=False)` —— **同参同义**，
  `start_date` 只是把 `--start-date` 的默认值 `date(2000,1,1)`（`:331`）写死，而增量起点由 `previous_max + 1 day` 覆盖（`_build_targets:178-180`），不影响日常。
- `existing` 传的是 `_existing_hk_stats(duck)[0]`（`:263`），即 `dict[str, dict]`（key=5 位港股代码，value 含 `max_date/row_count`），
  与 `_build_targets(existing: dict[str, dict[str, Any]], …)` 形参（`:152`）及内部 `existing.get(hk_code)`（`:174`）**类型正确**。
- 唯一差异：`main()` 用 `args.start_date`/`args.end_date` 支持手工回补历史窗口，`run_` 封成纯日常增量 —— 符合设计意图（想回补仍可手跑脚本）。

### A3 事务异常时已写批次会怎样 —— **通过（批原子/非整轮原子，且幂等）**，但**观测有缺口**

实测（`duck.transaction()` 第 2 次调用抛错，`batch_size=2`，5 只待补）：

```
===== P7 transaction() raised on batch 2 =====
{ "exception": "RuntimeError: simulated failure inside transaction() call #2",
  "rows_in_db_after": 2,
  "hk_codes_in_db": ["01398", "02398"],
  "batches_attempted": 2 }
```

- 第 1 批（2 只）**已提交保留**，第 2 批**整批回滚**（`duckdb_store.transaction()` 在 `finally` 里 rollback，`duckdb_store.py:1319-1340`）。
- **不会留下不一致**：每行都是 `(stock_code, trade_date)` 的幂等 upsert，且续传判据是 `MAX(trade_date)`（`_build_targets:174-180`），
  下一轮自然从断点继续；不存在"写了一半的 bar"或"日期空洞"这类真的不一致（空洞只会表现为"那几只还待补"）。
- **缺口（需修，轻）**：异常时函数 **raise 而不是 return** → `written/updated/failed` 计数全丢，`_refresh_hk_prices` 只能记
  `reason=exception: …`。建议把主循环包一层，把已提交计数带回结果（见 §4 补丁 3）。

### A4 `deadline_seconds` 边界 —— **有问题（需修，中危：与 A5/C 联动成"永远 partial"）**

- 判据在**每批开始前**（`fetch_hk_prices.py:280-283`）：`(time.monotonic() - started) >= deadline_seconds` → `deferred = len(requested) - batch_start; break`。
- **语义正确**：单批耗时超 deadline **不会**打断当前批（先把手上这批抓完写完），下一批开始前才顺延 → "至少推进一批"。
- **边界确实存在**：`started` 在最顶部（`:255`），**包含** `build_ah_hk_mapping` + 2 次查询的耗时；若 `deadline_seconds` 小于这段固定开销，
  **一批都不跑**就全部 deferred。实测 `deadline_seconds=0`：
  ```
  ===== P6 deadline_seconds=0 =====
  { "status": "partial", "targeted": 5, "pending": 5, "updated": 0,
    "rows_written": 0, "failed": 0, "deferred": 5, "rows_in_db": 0 }
  ```
  默认 240s 对 60 只（约 60×(抓取≈1s + sleep 0.3s) ≈ 80s）是安全的，所以这条属"边界可接受"，
  **但**：`deferred>0 → status=partial` 与默认 `max_stocks=60 < 映射 ≈200` 组合，会让**每个交易日都是 partial**（见 A5/C）。
- 与 `_refresh_etf_prices` / `_refresh_hk_dividends` 的 deadline 写法一致（同为批顶判断：`update.py:1766` 的 `if (time.time() - started) >= self.hk_dividends_deadline_seconds`；ETF 则是把 `:1640` 的值交给 `EtfPriceUpdater.update_all(deadline_seconds=…)`），无漂移。

### A5 返回值 `status` 会不会被 `update.py` 混淆 —— **有问题（需修，P1）**

`"success" if failed == 0 and deferred == 0 else "partial"`（`fetch_hk_prices.py:306`）漏掉了 `up_to_date` 这一档：
`up_to_date` 是**早退返回**（`:270-274`）的分支，根本不进这段状态计算，所以 `update.py` 收到的是**未登记的状态串**。

实测把真实 `_refresh_hk_prices()` 的 wiring 全跑一遍（把 `path_policy.project_root()` 指向一个只含
`scripts/fetch_hk_prices.py`（stub `run_hk_prices_update`）的临时目录，零网络）：

| 脚本返回 `status` | `step["status"]` | `aggregate_job_status({hk_prices})` | 写水位键 |
|---|---|---|---|
| `success` | `success` | `success` | `hk_prices_last_refresh` + `hk_prices_last_success_at` ✅ |
| **`up_to_date`** | **`up_to_date`** | **`partial`** ❌ | **无** ❌ |
| `skipped` | `skipped` | `success`（skipped 不参与） | 无 |
| `partial` | `partial` | `partial` | 无 |

- 根因：`app/core/job_status.py:11-21` 的状态白名单里没有 `up_to_date` → `_UNKNOWN_STATUS_RANK = partial`（**保守**）；
  `:46-49` 先剔除 `skipped/deferred`，`up_to_date` 留在 `executed` 里且不等于 success → 整轮降 partial。
- 后果链：`aggregate_job_status` → `partial` → `AutoUpdateController.run_once`（`auto_update.py:439-446`）只在
  `status == "success"` 时写 `last_success_at`，partial 只打一句"部分步骤降级" → **无待补日（周末/节假日/当天第二次跑）
  整轮永远不是 success**，状态页与 `last_success_at` 语义全被这一步带偏。
- 前端同样不认：`updateStepStatusLabel('up_to_date')` → **`'未知状态'`**（`frontend/src/helpers/auto-update-progress.ts:153-186`）。
- **修法**：步骤侧归一 + 保留原始值（不要把新状态塞进公共 `job_status` 契约）：

```python
            raw_status = result.get("status", "failed")
            step.update({
                # `up_to_date` 是"检查过、无需补"，对本轮更新是**成功**，不能当 partial：
                # job_status.py 不认这个串会退回 partial（实测整轮降级 + last_success_at 不写）。
                "status": "skipped" if raw_status == "up_to_date" else raw_status,
                "reason": "hk_prices_up_to_date" if raw_status == "up_to_date"
                          else result.get("reason"),
                "source_status": raw_status,
                ...
            })
            if raw_status in {"success", "up_to_date"}:
                self._mark_domain_refreshed(self._HK_PRICES_STATE_KEY)
```

（`skipped + reason` 是仓库既有先例：`update_parts/prices_step.py:1242` 的 `{"status":"skipped","reason":"prices_up_to_date"}`；
`_refresh_supplement_dataset` 在 `reason=="no_pending_codes"` 时也照样推进水位，见 `update.py:1324-1335`。）

### B1 `importlib` 动态加载 —— **有问题（P0，你的主诉成立）**

**实测（test profile、真实调用 `updater._refresh_hk_prices()`、零网络、零正式库）：**

```
港股行情刷新失败(非致命): cannot import name 'PROJECT_ROOT' from
  'app.core.storage.path_policy' (D:\Mr.Q\掌控经济\value-dashboard\app\core\storage\path_policy.py)

===== P0 _refresh_hk_prices() AS SHIPPED =====
{ "status": "failed",
  "reason": "exception: ImportError: cannot import name 'PROJECT_ROOT' from 'app.core.storage.path_policy' (…)",
  "updated": 0, "skipped": 0, "failed": 0, "elapsed_seconds": 0.0,
  "interval_days": 1, "max_stocks_per_run": 60 }
```

- 该模块**只有** `_PROJECT_ROOT`（`path_policy.py:26`）与 `project_root()`（`:36-37`），没有 `PROJECT_ROOT`：
  `hasattr(pp, 'PROJECT_ROOT') == False`，`dir()` 里只有 `_PROJECT_ROOT`。
- 位置：`app/core/update.py:1692`（import）、`:1694`（使用）。异常在**第一行**就抛出 → 后面的加载/抓取一行都没走到。
- 被 `except Exception`（`:1717-1720`）接住 → `status="failed"`、`logger.warning` 一行 → **不阻断整轮**。
  这正是你担心的形态：**接进去 = 没接**，而且 `failed` 只是 `report["steps"]["hk_prices"]` 里一个字段，没人会看。

**只修这一行就够了** —— 实测注入 `path_policy.PROJECT_ROOT = project_root()` 后同一调用：

```
===== P1 _refresh_hk_prices() with path_policy.PROJECT_ROOT injected =====
{ "status": "skipped", "reason": "no_ah_hk_mapping", "updated": 0, "failed": 0,
  "elapsed_seconds": 0.04, "interval_days": 1, "max_stocks_per_run": 60, "rows_written": 0 }
```

（空库无 A+H 映射 → `skipped/no_ah_hk_mapping`，说明**动态加载本身可用**，脚本顶部 `from app.core…` 的 import
在 `sys.path` 里也能解析：脚本自己做 `sys.path.insert(0, PROJECT_ROOT)`，且这些模块已被更新进程导入，命中 `sys.modules`。）

**修法（最小，1 行）**：

```diff
-            from app.core.storage.path_policy import PROJECT_ROOT
-            script = PROJECT_ROOT / "scripts" / "fetch_hk_prices.py"
+            from app.core.storage.path_policy import project_root
+            script = project_root() / "scripts" / "fetch_hk_prices.py"
```

> **进度同步**：审计期间工作树里已有另一个会话打上了与本节**逐字相同**的未提交修改
> （`git diff app/core/update.py`，2026-12-07 14:2x）。提交前请确认它进库，否则 `f3eb847` 上线即恒失败。

**即使修好 import，动态加载这条路仍有 3 个结构风险（建议中期重构，非本提交必修）：**

1. **冻结版必挂**：`path_policy._PROJECT_ROOT` 在 frozen 下取 `Path(sys.executable).parent`（`path_policy.py:26-30`），
   而 `value-dashboard.spec` 的 `datas` 只有 `app/web/static`、`config/default.yaml`、`grammar.lark`、`opencode_skill.md`
   （**不含 `scripts/`**）→ 装出来的 release 里 `scripts/fetch_hk_prices.py` 不存在 → `FileNotFoundError` → 又是静默 failed。
   建议照 `etf_prices.py` / `hk_dividends.py` 的做法，把逻辑落成 `app/core/hk_prices.py`（唯一实现），`scripts/` 只留薄 CLI 壳。
2. **日志格式被改写**：`exec_module` 会执行脚本模块级 `logging.basicConfig(level=INFO, format=…, datefmt=…)`（`fetch_hk_prices.py:60-64`）。
   更新进程通常已配好 root handler → `basicConfig` 是 no-op；但若将来某条路径先 exec 后配日志，整个进程日志格式会被脚本顶掉。
3. **固定模块名**：`_sys.modules["_vd_fetch_hk_prices"]` 是常量名，重复加载会覆盖旧对象（当前单线程串行调用，可接受）。

### B2 `_new_domain_step(1, …)` 不配 `_refresh_due` —— **通过（语义一致），但有一个"看起来像节流"的陷阱**

- `_new_domain_step(interval_days, *, max_stocks)`（`update.py:1258-1273`）只是把 `interval_days` 与 `max_stocks_per_run`
  写进 step 骨架，**没有任何逻辑读它**（`grep interval_days app/web/ app/core/update_parts/ app/core/auto_update.py` 无消费方）。
- 本方法**故意不节流**是对的：待补判据在数据侧（`_build_targets`：最新 H 价 < 对应 A 股最新价格日），
  比"每 N 天跑一次"更准；与 `_refresh_etf_prices`（日级 + `_refresh_due`）/`_refresh_hk_dividends`（30 天 + `_refresh_due`）**不冲突**，
  它们各自传自己的配置值，没有共享状态。
- **陷阱（建议改）**：step 里恒有 `"interval_days": 1`，看 report 的人会以为"这步有日级闸门"，而实际上闸门在别处。
  建议 `interval_days=0` 并在 `STEP_ORDER.note` 注明"0 = 不做 interval 节流，按数据侧判待补"。

### B3 `_mark_domain_refreshed(self._HK_PRICES_STATE_KEY)` 会不会 KeyError —— **通过（已登记，且不可能 KeyError）**

`_DOMAIN_SUCCESS_ALIASES` 全文（`app/core/update.py:1195-1205`，f3eb847 已含本次新增项）：

```
_CASHFLOW_SUPPLEMENT_STATE_KEY   -> "cashflow_supplement_last_success_at"
_BALANCE_SHEET_EXT_STATE_KEY     -> "balance_sheet_ext_last_success_at"
_DEDUCTED_PROFIT_STATE_KEY       -> "deducted_profit_last_success_at"
_FIXED_ASSETS_STATE_KEY          -> "fixed_assets_supplement_last_success_at"
_REGULATORY_METRICS_STATE_KEY    -> "regulatory_metrics_last_success_at"
_INDICATOR_EXT_STATE_KEY         -> "indicator_ext_last_success_at"
_ETF_PRICES_STATE_KEY            -> "etf_prices_last_success_at"
_HK_PRICES_STATE_KEY             -> "hk_prices_last_success_at"      ← 本提交已登记
_HK_DIVIDENDS_STATE_KEY          -> "hk_dividends_last_success_at"
```

且 `_mark_domain_refreshed` 用 `self._DOMAIN_SUCCESS_ALIASES.get(state_key)`（`:1215`）**永不 KeyError**。
实测成功路径确实双写：`watermark_keys=['hk_prices_last_refresh', 'hk_prices_last_success_at']`。
**真正的问题不是 KeyError，而是 `up_to_date` 分支根本不调它**（见 A5）—— 无待补日水位永远不前进。

### B4 三个配置项是否漏登记 —— **有问题（需修，P3）**

`config/default.yaml` 与 `app/resources/config/default.yaml`（同样内容、有漂移守护 `test_config_dead_keys.py:167-173`）
在 `update:` 段只登记了 ETF 与港股分红两组（两份文件均 `:226-234`）：

```yaml
  etf_prices_auto_enabled: true
  etf_prices_refresh_interval_days: 1
  etf_prices_max_etfs_per_run: 20
  etf_prices_deadline_seconds: 300
  hk_dividends_auto_enabled: true
  hk_dividends_refresh_interval_days: 30
  hk_dividends_max_stocks_per_run: 60
  hk_dividends_deadline_seconds: 300
```

→ `hk_prices_auto_enabled` / `hk_prices_max_stocks_per_run` / `hk_prices_deadline_seconds`
**两份都缺**，默认值（True/60/240）只活在 `update.py:549-557` 里。判定：

- 不会崩：`_load_update_flag/_load_update_config` 读不到就用代码默认。
- **但**：① 用户按既有惯例去 default.yaml 关掉这一步时**找不到键**（`hk_dividends_auto_enabled` 有、`hk_prices_auto_enabled` 没有）；
  ② `test_config_dead_keys.py` 只查"配置里没人读的键"（死键方向），**反方向没有守护** → 这类漏登记永远静默；
  ③ `STEP_ORDER.note` 却已经公开承诺 `update.hk_prices_auto_enabled=false 时 skipped`（`update_steps.py:316`）—— 文档承诺了配置，配置里没有。
- **附加缺陷（同处，建议一起修）**：`_load_update_config` 是 `return int(value) if value else default`（`update.py:578`）→
  **配置写 0 会被吞成默认值**。而脚本语义 `max_stocks == 0` 表示"不限"（`fetch_hk_prices.py:276/316`、`--max-stocks 0` 帮助文本）
  → "每轮全量"这个能力**无法通过配置表达**（只能改代码或手跑脚本）。
  因为该 helper 被 40+ 键共用，不建议改全局语义；建议配置里给一个 ≥ 映射规模的值（映射实测 **203** 只）。

**另外（P3，与 B4 同一处治理缺口）**：`app/core/quality/asset_health.py::MANUAL_CHAINS`（`:281-349`）登记了
`indicator_ext / cashflow_supplement / deducted_profit / regulatory_metrics / hk_dividends / etf_prices / pdf_domain`，
**没有 `hk_prices`**；`CHAIN_BACKLOG_PROBES`（`:1036+`）也没有。
→ 本次事故的**检测能力仍然是 0**：`hk_price_daily` 再停 3 周，`vd data doctor` 还是不会报。这才是"根治"。

### C1 步骤数/顺序依赖 —— **有问题（P2：5 条既有测试被打红；P4：三处文案过期）**

**(a) 有没有测试依赖"26"这种绝对数？** —— **没有**，所以 `test_update_step_inventory.py` 34 passed 属实：

- 只断言 `len(STEP_ORDER) >= 20`（`:130`）与"`STEP_ORDER` 顺序 == 代码里 `report_step` 首参首次出现顺序"（`:96` 起）。
- 实测 `len(STEP_ORDER) = 28`（`floating_blacklist` 在本次提交前就把"26"这个数撑破了：父提交 `f3eb847^` 已是 **27**）。
- 写死"26 步"且已过期：`app/core/auto_update.py:83-84`、`docs/reference/CODE_MAP.md:62`、
  `frontend/tests/auto-update-progress.test.ts:70`（用例标题）。

**(b) 前端步骤列表** —— `frontend/src/helpers/auto-update-progress.ts:24-51` 是**第二份清单**（注释自称"与 STEP_ORDER 一致"）：

```
frontend keys: 27   backend steps: 28
missing in frontend: ['hk_prices', 'floating_blacklist']
extra in frontend: ['check']     ← check 是 report_step 之外的独立事件，正常
```

**(c) 有真实回归** —— `report_step("hk_prices", owner._refresh_hk_prices())`（`app/core/update_parts/flow.py:742`）
让两个"假 owner"替身缺方法，5 条既有测试红：

```
FAILED tests/regression/test_update_job_and_progress.py::test_incremental_update_writes_job_logs_lifecycle
FAILED tests/regression/test_retry_only_cycle_and_status.py::test_new_trading_days_keeps_full_flow
FAILED tests/regression/test_retry_only_cycle_and_status.py::test_partial_prices_promoted_after_successful_retry
FAILED tests/regression/test_retry_only_cycle_and_status.py::test_still_failing_retry_does_not_promote_prices
FAILED tests/regression/test_retry_only_cycle_and_status.py::test_criterion_failure_falls_back_to_normal_path[price_target_not_reached]
E   AttributeError: 'FakeOwner' object has no attribute '_refresh_hk_prices'. Did you mean: '_refresh_etf_prices'?
```

**父提交对照（同样命令、同样 test profile、独立 run root）**：`37 passed`（`f3eb847^` = `96b7fe2`）
→ 这 5 红**确系 f3eb847 引入**，commit message 里的"相关测试 103 passed"没覆盖这两条文件。

**修法**：给替身补方法（`tests/regression/test_retry_only_cycle_and_status.py` 的 `FakeOwner`，`:256-262` 同款）：
```python
    def _refresh_hk_prices(self) -> dict[str, Any]:
        return self._hit("_refresh_hk_prices")
```
并把它加进 `:429-446` 的"retry-only 快路径不该调用"名单（`test_update_job_and_progress.py` 里的替身同理）。

### C2 前端/API 会不会因未知步骤名报错 —— **通过（不报错）+ 有问题（显示降级）**

- **API 无白名单**：`grep STEP_NAMES app/web/` 零命中；`report_step` 只用它打 warning（`flow.py:165-166`），
  `report["steps"]` 是普通 dict → 多一步不会 500，`persist_step_progress` 也原样落 `job_logs`。
- **前端会降级**：`stageLabel('hk_prices')` → 兜底 `'正在更新数据'`（`AUTO_UPDATE_STAGE_FALLBACK`，`:74`）；
  `updateStepStatusLabel('up_to_date')` → `'未知状态'`（`:153-186`）。
- **它的单测是假绿**：`frontend/tests/auto-update-progress.test.ts:70` 把 26 个名字**硬编码**在 `expected` 里，
  标题还写"覆盖后端 STEP_ORDER 的全部 26 步 + check" → 实测 `node --experimental-strip-types --test tests/auto-update-progress.test.ts`
  **10 passed / 0 failed**，即使 `hk_prices` 与 `floating_blacklist` 都缺。
- 修法：补两条标签 + 把标题/清单改成从后端导出（或至少加"Do not hardcode"注释与长度断言）。

### C3 `STEP_LABELS` 有没有 `hk_prices` 中文标签 —— **通过**

`app/core/auto_update.py:87-90` 的 `STEP_LABELS` **由 STEP_ORDER 派生**：
```python
STEP_LABELS: dict[str, str] = {**{step.name: (step.label or step.name) for step in STEP_ORDER}, "check": "更新检查"}
```
实测 `len(STEP_LABELS)=29`、`STEP_LABELS['hk_prices'] == '港股行情'`（终端里显示成乱码只是 GBK 控制台问题，值本身是中文）。
→ **后端界面文案没问题**；缺的是前端那份第二清单（见 C2），且 `label` 是"港股行情"，与 `_refresh_etf_prices`
的 `'ETF 行情'` 风格一致。

---

## 2. 实测结果（命令 + 输出）

> 全部在 test profile：`VD_ENV=test VD_TEST_RUN_ROOT=/tmp/vdtest VD_DUCKDB_PATH=/tmp/vdtest/valuedashboard.duckdb VD_SQLITE_PATH=/tmp/vdtest/valuedashboard.sqlite`，
> 独立 `--basetemp`。**没有对正式库 `data/valuedashboard.duckdb` 做任何写操作**。

### 2.1 任务书里给的那条命令

```
$ uv run --locked python -m pytest tests/regression/test_update_step_inventory.py -q
..................................                                       [100%]
34 passed in 0.39s                      # exit 0
```

### 2.2 同一命令 + `VD_TEST_EVIDENCE_ROOT=/tmp/vdtest`（任务书原样）—— **会随机报错，且与本次改动无关**

```
$ export VD_TEST_EVIDENCE_ROOT=/tmp/vdtest && uv run --locked python -m pytest tests/regression/test_update_step_inventory.py -q
…
PermissionError: [Errno 13] Permission denied: 'D:\\Mr.Q\\…\\value-dashboard\\data\\valuedashboard.duckdb'
```

原因：`conftest.py:104-161` 的防御纵深证据钩子在 **pytest_configure / pytest_unconfigure** 里对 `data/` 下
**正式库（当前 26.7 GB）** 做逐块 SHA-256。当时正式库正被另一个更新进程持有（`data/.value-dashboard.update.lock` 自 14:05、
mtime 14:20），`open()` 被拒 → 钩子抛 `PermissionError`。
**结论**：本次审计的证据跑一律**不设** `VD_TEST_EVIDENCE_ROOT`（不设时该钩子直接 `return`，`conftest.py:114-116`）。
这是环境/并行会话问题，不是 `f3eb847` 的缺陷，但它会让"照任务书跑一遍"变成薛定谔的绿。

### 2.3 主诉：`_refresh_hk_prices()` 在真实更新路径里能不能跑

复现脚本已留在 `.planning/2026-12-04-hk-prices-audit/probe_hk.py`（实测时跑在 `/tmp/vdtest/`，两者内容一致，均为 stub 网络、test profile）：

```
$ uv run --locked python /tmp/vdtest/probe_hk.py

港股行情刷新失败(非致命): cannot import name 'PROJECT_ROOT' from 'app.core.storage.path_policy' (…\app\core\storage\path_policy.py)

===== P0 _refresh_hk_prices() AS SHIPPED =====
{ "status": "failed",
  "reason": "exception: ImportError: cannot import name 'PROJECT_ROOT' from 'app.core.storage.path_policy' (…path_policy.py)",
  "updated": 0, "skipped": 0, "failed": 0, "elapsed_seconds": 0.0,
  "interval_days": 1, "max_stocks_per_run": 60 }

===== P1 _refresh_hk_prices() with path_policy.PROJECT_ROOT injected =====
{ "status": "skipped", "reason": "no_ah_hk_mapping", "updated": 0, "failed": 0,
  "elapsed_seconds": 0.04, "interval_days": 1, "max_stocks_per_run": 60, "rows_written": 0 }

===== P1 data_refresh_state keys =====
[]                                    # 失败/跳过都不写水位

===== P2 run_hk_prices_update(max_stocks=0) with stubbed fetch =====
{ "status": "success", "targeted": 5, "pending": 5, "updated": 5,
  "rows_written": 10, "failed": 0, "deferred": 0, "failures": [], "reason": null }

===== P2 hk_price_daily rows ===== 5        # UPSERT_SQL 与真实 schema 兼容，写库路径本身是对的

===== P4 re-run with nothing pending =====
{ "status": "up_to_date", "targeted": 0, "updated": 0, "failed": 0 }
===== P5 aggregate_job_status({'hk_prices': <that status>}) ===== partial
===== P5b aggregate_job_status with a normal success step alongside ===== partial

===== P3b max_stocks=2 x 3 runs, queue head stays pending（尾部饥饿）=====
{ "db_after_each_run": [["01398:2026-12-07","02398:2026-12-07"],
                        ["01398:2026-12-07","02398:2026-12-07"],
                        ["01398:2026-12-07","02398:2026-12-07"]],
  "mapping": ["600001","600002","600003","600004","600005"] }
        # 3 轮下来只刷了固定 2 只（代码序最前），另外 3 只一行都没写 → 饥饿成立

===== P8 any_write_lock_active() while the update cycle holds exclusive_update =====
{ "active": true }                    # 照抄 main() 的写锁检查 = 100% 自拒

===== P6 deadline_seconds=0 =====
{ "status": "partial", "targeted": 5, "pending": 5, "updated": 0, "rows_written": 0,
  "failed": 0, "deferred": 5, "rows_in_db": 0 }

===== P7 transaction() raised on batch 2 =====
{ "exception": "RuntimeError: simulated failure inside transaction() call #2",
  "rows_in_db_after": 2, "hk_codes_in_db": ["01398","02398"], "batches_attempted": 2 }
```

> P3b 的设置说明：stub 让"队列头两只"H 线比 A 股日早一天（等价于 H 收市晚于 A / H 休市但 A 开市 / 停牌股），
> 于是它们**每轮都仍是待补**；`pending[:max_stocks]` 按 A 股代码序取，没有陈旧度轮转 → 队列头永久占位，尾部永不执行。
> 真实世界对应：映射 ≈200 只 vs 默认 `max_stocks=60`，`_order_hk_dividend_targets`（`update.py:1800-1835`）与
> `_refresh_etf_prices`（"本地行情最旧优先"）都专门解决过同一个问题，**唯独新接的这步没做**。

### 2.4 步骤 wiring 端到端（`.planning/2026-12-04-hk-prices-audit/probe_step_wiring.py`，stub 掉 `scripts/fetch_hk_prices.py`，零网络）

```
$ uv run --locked python /tmp/vdtest/probe_step_wiring.py
script status='success'    -> step.status='success'    job_status(one step)='success'  watermark_keys=['hk_prices_last_refresh', 'hk_prices_last_success_at']
script status='up_to_date' -> step.status='up_to_date' job_status(one step)='partial'  watermark_keys=[]
script status='skipped'    -> step.status='skipped'    job_status(one step)='success'  watermark_keys=[]
script status='partial'    -> step.status='partial'    job_status(one step)='partial'  watermark_keys=[]
```

### 2.5 缺表时（A1）实测

```
$ python -c "…init_duckdb_schema → DROP TABLE hk_price_daily → run_hk_prices_update(stub fetch)…"
RAISED: CatalogException Catalog Error: Table with name hk_price_daily does not exist!
        Did you mean "fx_rate_daily"?
```

### 2.6 回归测试（全部 test profile、独立 run root、`--basetemp` 在 run root 内）

```
$ uv run --locked python -m pytest tests/regression/test_update_orchestration.py -q
17 passed in 16.43s

$ uv run --locked python -m pytest tests/regression/test_update_step_inventory.py \
    tests/regression/test_job_status_aggregation.py tests/regression/test_job_status_deferred.py \
    tests/regression/test_update_job_and_progress.py tests/regression/test_manual_chain_scheduling.py \
    tests/regression/test_config_dead_keys.py tests/regression/test_retry_only_cycle_and_status.py -q
5 failed, 106 passed, 11 warnings in 80.08s
   （5 条失败全是 `AttributeError: 'FakeOwner' object has no attribute '_refresh_hk_prices'`）

$ uv run --locked python -m pytest tests/regression/test_indicator_incremental_scope.py -q
41 passed in 381.11s            # 该文件用真 updater，靠 except 吞掉 ImportError 才没红

# 父提交对照（git worktree add /tmp/vdtest/wt-parent f3eb847^）
$ cd /tmp/vdtest/wt-parent && <repo>/.venv/Scripts/python.exe -m pytest \
    tests/regression/test_retry_only_cycle_and_status.py tests/regression/test_update_job_and_progress.py -q
37 passed, 10 warnings in 80.69s      # √ 同样两条文件在父提交全绿 → 5 红是本提交引入
```

> 注意：任务书那条 `pytest … -q` 只对**不依赖 `schema_template_path`** 的用例成立。带 schema 夹具的用例要求
> pytest 的 `tmp_path` 落在 `VD_TEST_RUN_ROOT` 内，否则 `tests/support/schema_template.py::_require_isolation`
> 直接报错（44 errors 就是这么来的）→ 必须加 `--basetemp=$VD_TEST_RUN_ROOT/...`，或改用 `scripts/scoped_pytest.py`（AGENTS 指定的唯一入口）。

### 2.7 前端（`frontend/`）

```
$ node --experimental-strip-types --test tests/auto-update-progress.test.ts
✔ 映射表覆盖后端 STEP_ORDER 的全部 26 步 + check (0.1101ms)
ℹ tests 10  ℹ pass 10  ℹ fail 0          # 假绿：hk_prices / floating_blacklist 都缺却全过
```

### 2.8 环境事实（供复核）

- `len(STEP_ORDER)=28`（父提交 27）、`len(STEP_LABELS)=29`（+`check`）、`AH_SPOT_NAME_SNAPSHOT=203`、`MANUAL_OVERRIDES=50`。
- 正式库 `data/valuedashboard.duckdb` 26.7 GB，审计期间被并行更新进程占用（只读打开被拒），**本审计全程未触碰**。

---

## 3. 按严重度排序的问题清单

### 会损坏数据 —— 无"物理损坏"，但有 1 条**会长期磨损口径正确性**

1. **P1｜队列饥饿使尾部约 140/200 只 H 价永久停在旧值**（`fetch_hk_prices.py:276` 缺陈旧度排序）
   → A/H 溢价率、`h_price_staleness_days`、183/184 的"H 股优先"判据继续用旧 H 价计算（静默错），
   正是本次要根治的那个"停在 2026-11-13"的形态，只是从"全部 200 只"缩小到"尾部约 140 只"。

### 会阻断更新 / 阻断"成功"

2. **P0｜`_refresh_hk_prices()` 恒 ImportError**（`update.py:1692`）→ 步骤恒 failed，H 数据一天没更新（= 没接）。
3. **P1｜`up_to_date` 未归一 → 无待补日整轮降 partial**（`update.py:1708`）→ `last_success_at` 不写、状态页"部分步骤降级"。
4. **P2｜`deferred>0` 一律 partial**（`fetch_hk_prices.py:306`）→ 默认 60<203，每个交易日都 partial（与 `job_status.py:41-48` 的既定契约冲突）。

### 会让步骤永远失败 / 永远发现不了

5. **P2｜5 条既有回归测试红**（`flow.py:742` + 测试替身未补方法）→ 唯一自动防线失效，后续真回归会被淹没。
6. **P3｜`MANUAL_CHAINS` 无 `hk_prices` 探针**（`asset_health.py:281-349`）→ 停摆不可发现，本次事故的根因没被消除。
7. **P3｜冻结版 `scripts/` 不在打包清单**（`value-dashboard.spec` datas）→ release 版即便修好 import 仍恒 failed。
8. **P3｜三个配置键未登记进两份 default.yaml**（`config/default.yaml:226-234`）→ 开关无处可改、`0=不限` 无法表达。

### 只是难看 / 只是观测

9. **P4｜前端阶段/状态文案缺失**（`auto-update-progress.ts:24-51,153-186`）→ "正在更新数据 / 未知状态"，且其单测假绿。
10. **P4｜"26 步"三处过期**（实为 28）。
11. **P4｜异常时计数丢失、`failures` 不进 step**（`fetch_hk_prices.py:301-304`、`update.py:1707-1714`）。
12. **P4｜`interval_days: 1` 误导**（本步并无 interval 节流）。
13. **P4｜docstring 只说"不备份"未说理由**；`main()` 的 3 次写锁检查与 `run_` 的差异无注释。

---

## 4. 最小修复补丁

> 顺序即优先级。1、2 是"不修就等于白接"，3、4 是"修了也会永远 partial/永远失败"，5 是"下次还会静默停摆"。

### 补丁 1（P0，必修，2 行）—— `app/core/update.py:1692,1694`

```diff
--- a/app/core/update.py
+++ b/app/core/update.py
@@ -1689,9 +1689,12 @@ class IncrementalUpdater:
             import importlib.util
             import sys as _sys
 
-            from app.core.storage.path_policy import PROJECT_ROOT
+            # path_policy 只暴露 project_root()，没有模块级 PROJECT_ROOT
+            # （f3eb847 写成 `import PROJECT_ROOT` → 每次调用都 ImportError，
+            #  被下面的 except 吞成 step failed：接入当天起等于没接）。
+            from app.core.storage.path_policy import project_root
 
-            script = PROJECT_ROOT / "scripts" / "fetch_hk_prices.py"
+            script = project_root() / "scripts" / "fetch_hk_prices.py"
             spec = importlib.util.spec_from_file_location("_vd_fetch_hk_prices", script)
```

> 工作树里已有另一个会话打上同样两行（未提交）。**确认它进库**再发版。

### 补丁 2（P1，修"永远 partial" + 水位不前进）—— `app/core/update.py:1707-1716`

```diff
-            result = module.run_hk_prices_update(
-                self.duck,
-                max_stocks=self.hk_prices_max_stocks_per_run,
-                deadline_seconds=self.hk_prices_deadline_seconds,
-            )
-            step.update({
-                "status": result.get("status", "failed"),
+            result = module.run_hk_prices_update(
+                self.duck,
+                max_stocks=self.hk_prices_max_stocks_per_run,
+                deadline_seconds=self.hk_prices_deadline_seconds,
+            )
+            raw_status = str(result.get("status", "failed"))
+            # `up_to_date` 不是 job_status 认识的状态码（未知 → 退化成 partial，
+            # 实测整轮降级且 last_success_at 不写），按 prices_step 的先例归一成
+            # skipped + 可检索 reason，原始值留在 source_status 里。
+            step.update({
+                "status": "skipped" if raw_status == "up_to_date" else raw_status,
+                "source_status": raw_status,
                 "updated": int(result.get("updated", 0) or 0),
                 "failed": int(result.get("failed", 0) or 0),
-                "skipped": int(result.get("deferred", 0) or 0),
-                "reason": result.get("reason"),
+                "skipped": int(result.get("deferred", 0) or 0),
+                "deferred": int(result.get("deferred", 0) or 0),
+                "pending": int(result.get("pending", 0) or 0),
+                "reason": ("hk_prices_up_to_date" if raw_status == "up_to_date"
+                           else result.get("reason")),
                 "rows_written": result.get("rows_written", 0),
+                "failures": (result.get("failures") or [])[:10],
             })
-            if step["status"] == "success":
+            # 「跑过且已追平」都算水位前进（与 supplement 的 caught_up/no_pending_codes 同款，`update.py:1332-1335`）。
+            if raw_status in {"success", "up_to_date"}:
                 self._mark_domain_refreshed(self._HK_PRICES_STATE_KEY)
```

### 补丁 3（P1，修饥饿 + deferred 语义 + 缺表守卫）—— `scripts/fetch_hk_prices.py`

```diff
@@ def run_hk_prices_update(
     started = time.monotonic()
+    # main() 会先 init_duckdb_schema()；日常流程里表已存在，但新库/回滚库缺表时
+    # 会把整轮抓取白做（实测 CatalogException），故显式探测、缺表即跳过。
+    try:
+        duck.read_query("SELECT 1 FROM hk_price_daily LIMIT 1")
+    except Exception:  # noqa: BLE001
+        return {"status": "skipped", "reason": "hk_price_daily_missing",
+                "updated": 0, "failed": 0}
     mapping_report = build_ah_hk_mapping(duck)
@@
-    requested = pending if max_stocks == 0 else pending[:max_stocks]
+    if max_stocks and len(pending) > max_stocks:
+        # **最旧优先**：pending 原本按 A 股代码序，`[:max_stocks]` 会让队列头每天
+        # 重新变待补、尾部永远轮不到（实测 max_stocks=2 连跑 3 轮只写同一只）。
+        # 与 `_refresh_etf_prices`（本地最旧优先）/`_order_hk_dividend_targets` 同款纪律。
+        pending = sorted(
+            pending, key=lambda t: (t["existing_max"] or date.min, t["stock_code"]),
+        )
+    requested = pending if max_stocks == 0 else pending[:max_stocks]
     fetched_at = datetime.now(UTC).replace(tzinfo=None)
     written = failed = deferred = 0
     failures: list[dict[str, str]] = []
@@
-    status = "success" if failed == 0 and deferred == 0 else "partial"
+    # `deferred` = 本轮预算用完、顺延下一轮（有界续传），**不是失败**：
+    # `app/core/job_status.py:41-48` 已把 deferred 与 skipped 同级处理；旧写法让
+    # 默认 60 < 映射 ≈200 的每个交易日都 partial，把整轮 success 永久压死。
+    status = "success" if failed == 0 else "partial"
     logger.info(
-        "港股行情步骤: status=%s targeted=%s rows_written=%s failed=%s deferred=%s",
-        status, len(requested), written, failed, deferred,
+        "港股行情步骤: status=%s targeted=%s rows_written=%s failed=%s deferred=%s backlog=%s",
+        status, len(requested), written, failed, deferred, len(pending) - len(requested),
     )
     return {
         "status": status,
         "targeted": len(requested),
         "pending": len(pending),
+        "backlog": len(pending) - len(requested),
         "updated": len(requested) - failed - deferred,
```

> 顺带（可选，P4）：把主循环 `for batch_start …` 包进 `try/except`，异常时把已提交的
> `written/updated/failed` 以 `status="failed"` + `committed_rows` 返回，而不是整条 raise 丢掉计数。

### 补丁 4（P3，登记三项配置）—— 两份 `default.yaml` 的 `update:` 段，插在 `hk_dividends_*` 之后

```diff
+  # 港股行情（A+H 公司的 H 股日线；映射规模 ≈200 只，快照 203 条）
+  # 不设 interval 节流：待补判据是「库内最新 H 价 < 对应 A 股最新价格日」，比日历闸门准。
+  # max_stocks 必须 ≥ 映射规模，否则队列尾部永远轮不到（脚本已改为最旧优先仍会排队 4 天）；
+  # 注意 `_load_update_config` 是 `int(v) if v else default`，写 0 会被吞成默认 → 用 260 表达全量。
+  hk_prices_auto_enabled: true
+  hk_prices_max_stocks_per_run: 260
+  hk_prices_deadline_seconds: 480
```

`config/default.yaml` 与 `app/resources/config/default.yaml` **两份都要加**（`test_config_dead_keys.py:167-173` 有漂移守护）。

### 补丁 5（P3，根治"停摆不可发现"）—— `app/core/quality/asset_health.py::MANUAL_CHAINS`

```diff
     ManualChain(
         chain="etf_prices",
         …
     ),
+    ManualChain(
+        chain="hk_prices",
+        label="港股行情 hk_price_daily（A/H 溢价率的硬前提）",
+        marker_keys=("hk_prices_last_success_at", "hk_prices_last_refresh"),
+        probe_sql="SELECT MAX(trade_date) AS ts FROM hk_price_daily",
+        probe_kind="period",
+        # A 股有行情的交易日就该有 H 行；5 天没动 ≈ 漏一整周。
+        default_stale_after_days=5,
+        rebuild="vd data update",
+        rebuild_note="hk_prices 已接进 26 步主流程；报红说明该步连续失败，先看 job_logs 里 hk_prices 的 reason",
+    ),
```

并在 `config/default.yaml` 的 `manual_chain_stale:` 段加 `hk_prices: {stale_after_days: 5}`。

### 补丁 6（P2，修回归测试）—— `tests/regression/test_retry_only_cycle_and_status.py`

```diff
     def _refresh_etf_prices(self) -> dict[str, Any]:
         return self._hit("_refresh_etf_prices")
 
+    def _refresh_hk_prices(self) -> dict[str, Any]:
+        return self._hit("_refresh_hk_prices")
+
     def _refresh_hk_dividends(self) -> dict[str, Any]:
         return self._hit("_refresh_hk_dividends")
```
并把 `"_refresh_hk_prices",` 加进 `:429-446` 的"retry-only 快路径不该调用"清单；
`tests/regression/test_update_job_and_progress.py` 里的替身同理。

### 补丁 7（P4，前端）—— `frontend/src/helpers/auto-update-progress.ts`

```diff
   etf_prices: '正在更新 ETF 行情',
+  hk_prices: '正在更新港股行情',
   hk_dividends: '正在更新港股分红',
   index_valuation: '正在更新指数估值',
   analyst_forecast: '正在更新一致预期快照',
+  floating_blacklist: '正在更新浮动黑名单',
```
`updateStepStatusLabel()` 增加 `case 'up_to_date': return '已是最新'`；
`frontend/tests/auto-update-progress.test.ts:70` 的标题与硬编码清单同步（最好改成不再手抄）。

### 文案（P4）

`app/core/auto_update.py:83-84`、`docs/reference/CODE_MAP.md:62`、`frontend/tests/auto-update-progress.test.ts:70`
里的"26 步"→ 改"28 步"；`app/core/update_steps.py` 模块 docstring 里"25 个 `report_step`"同步为当前实数（29）。

---

## 5. 我没有验证 / 需要你决定的

1. **真跑一次网络抓取**：本次全程 stub 网络（不碰行情源、不写正式库）。"腾讯源 + 3 次重试"的真实成功率、
   203 只在 `max_stocks=60` 下的实际耗时（是否撞 240s deadline），需要在上线后用真实库跑一轮看 `job_logs`。
2. **`hk_prices_max_stocks_per_run` 的取值**：补丁 4 建议 260（≥ 映射 ≈200 + 20% 余量），属于容量决策，你定。
3. **是否把 `scripts/fetch_hk_prices.py` 抽成 `app/core/hk_prices.py`**：这是"冻结版可用 + 不再动态 exec 脚本"
   的根治做法（也顺手消掉 `logging.basicConfig` 副作用），但改动面比本审计建议的补丁大，建议单独立项。
4. **`_load_update_config` 的 `0` 语义**（`int(v) if v else default`）是 40+ 键共用的历史行为，
   我没有建议全局改（风险大于收益）；只在补丁 4 里用 260 绕开。
