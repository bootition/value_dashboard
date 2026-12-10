"""`IncrementalUpdater`（god class）的拆分落点包（reports/140 §2.5）。

## 为什么有这个包

`app/core/update.py::IncrementalUpdater` 曾有 6,600+ 行 / 137 个方法，是全项目认知成本
最高的一堵墙。一次拆完＝必然出事，所以按"内聚、低耦合、有测试覆盖"的粒度一块一块搬：
每个模块搬走**一个关注点**，`update.py` 里只留薄薄的导入别名或委托方法。

## 铁律（本包每个模块都适用）

1. **不许反向依赖**：本包任何模块**禁止** `from app.core.update import ...` ——
   `update.py` 会 import 本包，反向 import 立刻构成循环。需要状态就显式传参
   （或传一个小 dataclass），不要去摸 `IncrementalUpdater` 的实例。
2. **行为零变更**：搬移**不改** SQL、**不改**超时/退避参数、**不改**日志文案、
   **不改**异常类型。搬完后 `update.py` 里原名保留为导入别名或委托方法，
   既有外部调用点与既有测试断言一行都不用动。
3. **一步一绿**：每搬一块立刻跑定向回归，绿了才搬下一块；不绿就用备份回滚这一块。

## 现有模块

- ``prices`` — ``PriceReplaceBuffer``：全历史价格替换的攒批缓冲
  （原 ``app/core/update.py::_PriceReplaceBuffer``）。
- ``retry`` — ``retry_list`` 的读写、退避排期与结算（``mark_retry_failed`` /
  ``check_retry_tasks`` / ``settle_non_retryable_*`` / ``cleanup_unretryable_tasks``）。
- ``retry_tasks`` — ``_retry_failed_tasks`` 的重试编排（306 行按 ``data_type``
  分派到各域 updater）；``update.py`` 只留同名薄委托。
- ``prices_step`` — ``_update_prices_incremental`` 的增量价格管道（502 行按
  "选谁 / 怎么抓 / 怎么结算"切成三段：``_plan_price_scope`` /
  ``_run_price_pipeline`` / ``_finalize_price_step``）；``update.py`` 只留同名薄委托。
- ``financial_history`` — 财务三表的**历史水位与存量补齐**（2026-11 新股 TTM
  事故：`num` 按本地已有期数动态给、历史残缺时整段重写、`replenish_missing_core_data`
  并入"财报期数 < 5 的已上市股票"并回报 `history_backfill`）；``update.py`` 只留同名薄委托。
- ``supplement_cooldown`` — 补采失败冷却的**纯策略**（`plan_cooldown`：真实到期 /
  逐次退避 / 连续失败降级 `permanently_unavailable`）。2026-12-05 P0：
  `balance_sheet_ext` 102 只"每轮都 0 只更新、永远补不上"，根因是冷却态只有
  时间戳、每次失败都用 `now` 覆盖（自我续期）且没有降级出口；读写状态仍留在
  ``app/core/supplement.py``，本模块只管判定，故可脱离 DB/DuckDB 单测时间轴。
- ``flow`` — ``_run_incremental_update_flow`` 的单次更新主流程编排（493 行，**不**
  再切分：步骤顺序就是它的语义）。30 处 ``report_step`` 的首次出现顺序是
  ``update_steps.STEP_ORDER`` 的运行时来源，故逐行平移搬运；``logger`` 与四个
  ``update.py`` 私有依赖（``_announcement_step_result`` / ``_merge_indicator_steps`` /
  ``classify_announcement`` / ``_ANNOUNCEMENT_DIVIDEND_CATEGORY``）经入参注入同一对象。
"""
