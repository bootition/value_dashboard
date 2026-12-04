"""单次增量更新的**主流程编排**（reports/140 §2.5 拆分的第 5 块，也是最后一块）。

## 这个模块是什么

`IncrementalUpdater._run_incremental_update_flow`（493 行）是"一次增量更新到底按什么
顺序跑什么"的唯一答案：前置检查 → 价格 → 股本/universe → 公告/财务 → 补采域 →
重试 → 派生域重建 → 指标快照 → 各低频域。它自己几乎不含 SQL 与抓取逻辑（那些都在
`IncrementalUpdater` 的方法里），它做的是**编排 + 步骤入册 + 状态汇总**。

## 为什么它是"步骤清单的事实来源"

模块内有 30 处 `report_step(...)`，覆盖 26 个步骤名。`report["steps"]` 的**首次出现
顺序**就是 `app/core/update_steps.py::STEP_ORDER` 描述的那份步骤清单的运行时来源，
`tests/regression/test_update_step_inventory.py` 钉着它。所以本模块的搬家是**逐行平移**：
`report_step` 调用点一个没动、顺序一个没变（搬移前后用脚本抽取首次出现顺序逐行对拍）。

## 怎么切的

没有切。`prices_step.py` 那种"选谁/怎么抓/怎么结算"的再切分在这里没有落点：这段代码
本来就只有一层顺序编排，硬切成 3 个子函数只会把局部量的手工传递变成新的错误来源，而
步骤顺序恰恰是最不能出错的东西。搬移是**纯机械变换**：

* `self.` → `owner.`（同一个 `IncrementalUpdater` 实例，鸭子类型，不 import 它）；
* 四个"只有一份实现"的依赖改成显式注入（见下）；
* 方法体 8 空格 → 函数体 4 空格的左移：搬移前已用 tokenize 断言方法体内**没有多行
  字符串字面量**，因此这一步不可能改到任何字符串常量（含 SQL 与日志文案），搬完再用
  AST 把前后两份 `str` 常量集合逐条对拍。

## 边界（本模块不做什么）

- **不 import `app.core.update`**（循环依赖，`test_update_structure.py` 守着）。状态一律
  经由 `owner` 显式读写。
- **不自己打日志实例**：`logger` 由调用方注入，仍是 `app.core.update` 那一个 logger
  对象——`caplog.at_level(logger="app.core.update")` 与日志通道逐字不变。
- **不复制四份私有实现**，全部按入参接收（搬移前它们是 `update.py` 的模块级私有名）：
  `announcement_step_result`（`_announcement_step_result`）、`merge_indicator_steps`
  （`_merge_indicator_steps`，契约 §2 状态归并的唯一实现）、`classify_announcement`
  （公告分类关键词的唯一实现）、`announcement_dividend_category`
  （`_ANNOUNCEMENT_DIVIDEND_CATEGORY` 常量）。
- 纯函数依赖（`STEP_NAMES` / `aggregate_job_status` / `cn_today` / `datetime` / `UTC` /
  `json`）直接 import——它们是"没有第二个实现"的单一真相，不构成循环。

## 回归网

``tests/regression/test_update_step_inventory.py``（步骤清单与顺序）、
``test_update_orchestration.py``（整条链的编排与状态汇总）、
``test_update_job_and_progress.py``（job_logs / 进度回调）、
``test_manual_chain_scheduling.py`` / ``test_auto_update_progress.py``（手工链与
自动更新接线）、``test_incremental_update_scope.py``（范围收缩）、
``test_announcement_check.py``（公告入册与游标）、
``test_qfq_recompute_trigger.py`` / ``test_yoy_caliber_and_technical_coverage.py``
（`assert_calls` 顺委托壳追到本模块的 `owner._load_tech_recompute_pending` /
`_finalize_tech_recompute` / `_finalize_technical_pending` 与 `*..._pending_codes` 展开）。
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from app.core.financial_period import cn_today
from app.core.job_status import aggregate_job_status
from app.core.update_steps import STEP_NAMES, STEP_ORDER

__all__ = ["run_incremental_update_flow"]

#: retry-only 快路径里"未执行步骤"的 reason（唯一取值，便于日志/报表检索）。
RETRY_ONLY_SKIPPED_REASON = "retry_only_cycle"


def run_incremental_update_flow(
    owner: Any,
    max_stocks: int,
    progress_cb: Callable[[str, dict[str, Any]], None] | None,
    job_id: str,
    started_at: str,
    detail_cb: Callable[[str, dict[str, Any]], None] | None = None,
    *,
    logger: logging.Logger,
    announcement_step_result: Callable[[dict[str, Any] | None], dict[str, Any]],
    merge_indicator_steps: Callable[..., dict[str, Any]],
    classify_announcement: Callable[[str | None], str],
    announcement_dividend_category: str,
) -> dict[str, Any]:
    """更新主流程（调用方已持有跨进程更新锁）。

    实现已从 ``app.core.update.IncrementalUpdater._run_incremental_update_flow``
    整体搬到本模块（reports/140 §2.5 第 5 块）。签名、返回值、异常与日志通道
    一字不改：``owner`` 是同一个 ``IncrementalUpdater`` 实例，``logger`` 是同一个
    logger 对象，四个注入项都仍是 ``app.core.update`` 里那份唯一实现。

    实现里 30 处 ``report_step(...)`` 的**首次出现顺序**就是步骤清单的事实来源
    （见模块文档），因此这段代码的搬移方式是逐行平移，不允许顺手重排。
    """

    # 先检查
    # 公告会在价格步骤之后以 persist=True 抓取。前置阶段只判断本地
    # 价格/重试状态，避免一次更新重复抓公告并阻塞每日价格新鲜度。
    check_report = owner.run_incremental_check(include_announcements=False)

    report: dict[str, Any] = {
        "check": check_report,
        "started_at": started_at,
        "job_id": job_id,
        "steps": {},
    }

    def persist_step_progress(
        name: str, step: dict[str, Any] | None = None, *, state: str = "finished",
    ) -> None:
        """把"跑到哪一步"落盘到 `job_logs` 的 running 行（崩溃可见性的唯一来源）。

        背景（2026-11-25）：`job_logs` 原先只有"开始 running / 结束 update"两次
        写库。更新子进程被**原生崩溃**打死时（实测 `business_overview` 的
        DuckDB 内部 FATAL → 0xC0000409），行永远停在 `status='running'`、
        `details_json` 里只有 `job_id/max_stocks` ——
        ① 事后无从判断死在哪一步；② 下一轮只能靠"属主已死"把它结算成
        `dead_update_lock_owner`，把**真因（写库崩溃）**误指成**症状（锁）**。

        这里每步入册后回写一次紧凑摘要（只留 status/reason/success/failed 这类
        小字段，绝不把整份 report 每步各写一遍）。定位方式是按 `details_json`
        里的 `job_id` 匹配 running 行，**绝不动别的作业的行**；任何异常只记日志，
        绝不阻断更新（监控只能观测，不许改变行为）。
        """
        sqlite = getattr(owner, "sqlite", None)
        if sqlite is None:
            return
        updated_at = datetime.now(UTC).isoformat()
        summary = {
            key: {
                field: value.get(field)
                for field in ("status", "reason", "success", "failed", "skipped", "targeted")
                if isinstance(value, dict) and field in value
            }
            for key, value in report["steps"].items()
        }
        try:
            rows = sqlite.query(
                "SELECT id, details_json FROM job_logs "
                "WHERE job_type = 'incremental_update' AND status = 'running'"
            )
            for row in rows:
                try:
                    details = json.loads(row.get("details_json") or "{}")
                except (json.JSONDecodeError, TypeError):
                    continue
                if not isinstance(details, dict) or details.get("job_id") != job_id:
                    continue
                details["current_step"] = name
                details["current_step_state"] = state
                details["progress_at"] = updated_at
                details["steps"] = summary
                sqlite.execute(
                    "UPDATE job_logs SET details_json = ? WHERE id = ? AND status = 'running'",
                    [json.dumps(details, ensure_ascii=False, default=str), row["id"]],
                )
        except Exception as error:  # noqa: BLE001 - 观测不许反噬更新
            logger.warning("步骤进度回写 job_logs 失败（不影响更新）: %s", error)

    def report_step(name: str, step: dict[str, Any]) -> dict[str, Any]:
        # 步骤名必须登记在 update_steps.STEP_ORDER（更新步骤的唯一可读索引）；只告警不改行为。
        if name not in STEP_NAMES:
            logger.warning("步骤 %r 未登记在 app/core/update_steps.py::STEP_ORDER", name)
        report["steps"][name] = step
        if progress_cb is not None:
            progress_cb(name, step)
        # 每步结束立刻落盘一次：崩溃后"死在哪一步"必须查得到（见函数 docstring）。
        persist_step_progress(name, step)
        return step

    def indicator_progress(info: dict[str, Any]) -> None:
        """把指标重算的细粒度进度转成状态页可展示的 live 进度。"""
        if detail_cb is not None:
            detail_cb("indicators", info)

    # 0. retry-only 快路径（reports/197 §2）：本轮唯一动因是"有到期重试"时，
    #    只跑重试 + 它要求的指标重算，**不碰价格全量/财务/业务概览/ETF**。
    #    判据不成立（retry_only_evidence is None）时这里是零成本直落，正常路径
    #    的行为一字不变。
    retry_only_evidence = _retry_only_evidence(
        owner, check_report, max_stocks=max_stocks, logger=logger,
    )
    if retry_only_evidence is not None:
        report["retry_only"] = True
        report["retry_only_evidence"] = retry_only_evidence
        return _run_retry_only_cycle(
            owner, report,
            evidence=retry_only_evidence,
            report_step=report_step,
            indicator_progress=indicator_progress,
            logger=logger,
        )

    # 1. 价格新鲜度是每日启动的首要目标。低频股票池/行业或公告源
    # 变慢时，不应阻塞已上市股票的日线补齐。
    if check_report["new_trading_days"]:
        report_step("trading_dates", owner._update_trading_dates())
    price_step = report_step("prices", owner._update_prices_incremental(max_stocks, detail_cb))
    updated_price_codes = price_step.pop("_updated_codes", [])
    price_xdxr_codes = price_step.pop("_xdxr_codes", [])
    price_raw_full_refetch = price_step.pop("_raw_full_refetch", False)
    # 依据 S7 §2.2 J6：上一轮因 qfq 滞后进入待重算名单的股票，本轮**无条件**并入重算
    # 集合（与指纹/价格是否变化无关），重算成功后从名单移除。
    tech_pending_codes = owner._load_tech_recompute_pending()
    # 依据 S10 §9.2 P0-5：价格步骤刚写入 qfq 的股票（含上一轮失败残留）
    # 必须强制重算技术三列。走价格域增量即可，不升级为整股全量重算。
    technical_pending_codes = owner._load_technical_pending()

    if max_stocks > 0:
        if (
            price_step["status"] == "success"
            and (
                price_step.get("success", 0) > 0
                or tech_pending_codes
                or technical_pending_codes
            )
        ):
            from app.core.indicators.calculator import IndicatorCalculator

            calculator = IndicatorCalculator(duck=owner.duck, sqlite=owner.sqlite)
            price_force_codes = (
                set(price_xdxr_codes)
                | set(tech_pending_codes)
                | set(technical_pending_codes)
            )
            if price_raw_full_refetch:
                price_force_codes.update(updated_price_codes)
            bounded_codes = list(
                dict.fromkeys([
                    *updated_price_codes,
                    *tech_pending_codes,
                    *technical_pending_codes,
                ])
            )
            price_method = getattr(
                calculator, "compute_price_sensitive_for_codes", None,
            )
            snapshot_step = (
                price_method(
                    bounded_codes,
                    force_codes=price_force_codes,
                    progress_cb=indicator_progress,
                )
                if price_method is not None
                else calculator.compute_snapshot_for_codes(
                    bounded_codes, progress_cb=indicator_progress,
                )
            )
            if tech_pending_codes:
                snapshot_step["tech_recompute_pending_cleared"] = (
                    owner._finalize_tech_recompute(snapshot_step, tech_pending_codes)
                )
            if technical_pending_codes:
                snapshot_step["technical_pending_cleared"] = (
                    owner._finalize_technical_pending(
                        snapshot_step, technical_pending_codes,
                    )
                )
            report_step("indicators", snapshot_step)
        # 2026-11-14 清理：早先这里有一个"blocked 时先写 partial"的兜底，
        # 而主流程随后会用 `_announcement_step_result()` 覆盖它（写两次、
        # 后者覆盖前者）。已删除死写；有界更新（--max-stocks）按既有契约
        # 只跑价格 + 指标两段，不在此处塞入公告步骤。
        report["status"] = aggregate_job_status(report["steps"])
        report["finished_at"] = datetime.now(UTC).isoformat()
        logger.info("有界价格更新完成: %s", report["status"])
        return report

    # PRD §7.7 第 4 项: 股本与上市名单（新股/退市/股本变化），
    # 以及 PRD §24 CSRC 行业分类（低频刷新）。
    # P1: 股本变化后必须触发快照重算，否则 total_market_cap 等
    # 市值类指标仍使用旧快照（口径过期风险）。
    shares_before = owner._share_capital_fingerprint()
    report_step("universe", owner._refresh_universe_metadata())
    shares_after = owner._share_capital_fingerprint()
    share_capital_changed = shares_before != shares_after
    report["share_capital_changed"] = share_capital_changed

    # 2026-11-12 P1：公告检查无论 available/partial/unavailable/truncated
    # 都必须入册——旧实现只在 check_report["blocked"] 分支 report_step，
    # 当天两轮的截断/失败在 job_logs 里完全不可见。
    try:
        announcement_check = owner._check_new_announcements(
            persist=True, detail_cb=detail_cb,
        )
    except Exception as error:  # noqa: BLE001 - 公告失败不得炸掉整轮更新
        logger.warning("公告检查异常: %s", error)
        announcement_check = {
            "status": "unavailable",
            "reason": "announcement_check_exception",
            "checked_remote": False,
            "affected_stock_codes": [],
            "affected_announcements": {},
            "all_new_announcements": {},
            "errors": [str(error)],
            "truncated": False,
        }
    report_step("announcements", announcement_step_result(announcement_check))
    report["check"]["announcement_check"] = announcement_check
    # 上一轮财务刷新失败/pending 的公告已持久化在 retry_list。把它们
    # 并入本轮待刷新集合：游标推进后不再重复翻 45 天公告，pending 也不丢。
    pending_items = owner._pending_announcement_items()
    pending_codes = sorted({str(item["stock_code"]) for item in pending_items})
    for item in pending_items:
        code = str(item["stock_code"])
        announcement_check.setdefault("affected_announcements", {}).setdefault(code, [])
        existing_ids = {
            str(existing.get("announcement_id"))
            for existing in announcement_check["affected_announcements"][code]
        }
        if item.get("announcement_id") not in existing_ids:
            announcement_check["affected_announcements"][code].append(item)
    announcement_codes = sorted(set(announcement_check.get("affected_stock_codes", [])) | set(pending_codes))
    announcement_check["affected_stock_codes"] = announcement_codes
    # B 股（200/900）不在任何免费财务主源覆盖范围，重复 retry 只会产生
    # 永续失败。与不可补字段同策略：直接入册为已处理、清理 retry，
    # 不进入财务刷新，也不在页面制造噪音。
    unsupported_codes = {
        code for code in announcement_codes
        if owner._is_b_share_stock(code)
    }
    if unsupported_codes:
        for code in sorted(unsupported_codes):
            owner._mark_announcements_seen(
                code,
                announcement_check.get("affected_announcements", {}).get(code, []),
            )
            owner._resolve_announcement_retries(code)
        announcement_codes = [
            code for code in announcement_codes
            if code not in unsupported_codes
        ]
        announcement_check["affected_stock_codes"] = announcement_codes
    financials: dict[str, Any] | None = None
    # 分红/除权公告命中"权益分派实施"等的股票：dividends/xdxr 的真输入变了，
    # 必须并入指标重算集合（见下方 plan_indicator_scope 的 dividend_event）。
    market_action_codes: list[str] = []
    if announcement_codes:
        financials = owner._refresh_financials(announcement_codes, detail_cb=detail_cb)
        report_step("financials", financials)
        # 只有同一批公告里出现“权益分派实施”等分红除权公告时，才刷新
        # dividends/xdxr。中报季每天上千份财报公告，逐股重拉分红域会
        # 白白增加数小时请求；非分红财报不需要该步骤。
        market_action_codes = sorted({
            code
            for code, items in announcement_check.get("all_new_announcements", {}).items()
            if any(
                item.get("_announcement_category") == announcement_dividend_category
                or classify_announcement(item.get("title")) == "dividend"
                for item in items
            )
        })
        if market_action_codes:
            actions = owner._refresh_market_actions(
                market_action_codes, detail_cb=detail_cb,
            )
            report_step("market_actions", actions)
        # 只有真正写入新报告期的股票才登记公告；
        # 数据源延迟（pending）或刷新失败（failed）保持公告 pending 并记录重试
        refreshed_codes = set(financials["succeeded_codes"])
        for code, announcements in announcement_check["affected_announcements"].items():
            if code in refreshed_codes:
                owner._mark_announcements_seen(code, announcements)
                owner._resolve_announcement_retries(code)
            else:
                reason = (
                    "financial data source not yet ready; announcement remains pending"
                    if code in set(financials.get("pending_codes", []))
                    else "financial refresh failed; announcement remains pending"
                )
                owner._record_failure(
                    code,
                    "announcements",
                    "cninfo",
                    reason,
                    extra_json=json.dumps({"announcement_ids": [item["announcement_id"] for item in announcements]}),
                )

    # 非财务类公告只登记入册，不触发财务刷新（PRD §7.7）
    all_new = announcement_check.get("all_new_announcements", {})
    financial_set = set(announcement_codes)
    for code, announcements in all_new.items():
        if code in financial_set:
            continue
        owner._mark_announcements_seen(code, announcements)

    # 财务公告处理完即推进公告检查游标。失败/pending 已写入
    # retry_list，下一轮直接从 retry_list 续传，不必再翻 45 天公告。
    if (
        announcement_check.get("status") == "available"
        and not announcement_check.get("errors")
    ):
        owner._save_announcement_cursor()
        owner._resolve_announcement_source_retries()

    # 财报明细缺口有界续传：只重抓“核心字段齐全但明细字段缺失”的股票。
    # 该步骤不参与 readiness 阻断，只负责逐步补齐详情页字段。
    detail_backfill = report_step(
        "financial_detail_backfill",
        owner._refresh_financial_detail_backfill(detail_cb=detail_cb),
    )
    detail_backfilled_codes = list(detail_backfill.get("succeeded_codes", []))
    # 回购注销事件是“分红融资比（含回购注销）”的输入。此前只在 CLI
    # 手动刷新，自动更新从未调度，指标会随回购进度持续过期。
    buyback_step = report_step("buyback", owner._refresh_buyback())
    buyback_changed_codes = list(buyback_step.get("changed_codes", []))
    # 融资事件同样影响 cumulative_financing_amount / 分红融资比，必须在
    # 指标快照重算之前刷新；旧位置（统计域之后）会让新融资数据迟到一轮。
    funding_step = report_step("funding", owner._refresh_funding())
    owner._resolve_legal_empty_funding_missing()
    funding_changed_codes = list(funding_step.get("changed_codes", []))
    # 国债曲线变化会改变所有股票快照中的 div_yield_spread_*。旧流程在
    # 指标重算之后才刷曲线，利差字段会整轮陈旧；现在提前并触发全量重算。
    #
    # 2026-11-21 独立审查缺陷 #14：`curve_changed` **只是本步骤自己的 before/after**，
    # 它看不见"外部脚本直接 UPDATE 曲线"，而且这一步"写完抛异常"的分支连
    # `curve_changed` 都返回不了（返回的是 `{"status": "failed"}`）。所以判定权已经
    # 收到 `indicator_scope` 的标量指纹面（`treasury_curve_fingerprint` 跨轮水位 →
    # `reason=treasury_curve_changed` 全量）：本步既然跑在范围裁决**之前**，无论是
    # 自己写的还是外部改的，那一轮的裁决都看得见。这里保留 `curve_changed` 的快路径
    # （只刷两列利差，秒级）作为全量之外的补充。
    treasury_step = report_step("treasury_curve", owner._refresh_treasury_curve())
    treasury_changed_codes = []
    if treasury_step.get("curve_changed"):
        try:
            treasury_changed_codes = [
                row["stock_code"]
                for row in owner.duck.read_query(
                    "SELECT stock_code FROM stock_meta WHERE is_listed IS TRUE ORDER BY stock_code"
                )
            ]
        except Exception as error:
            logger.warning("查询国债利差重算范围失败: %s", error)

    # 5.2 手工链自动接入①：补采域（依据 S5 D29 ②③④）。
    #     折旧摊销/资本支出与资产负债表补充科目是 indicator_ext 的直接
    #     输入，扣非净利润是 income_statement 的列补全，金融监管指标是
    #     balance_sheet 的 6 列 —— 全部必须在指标快照/extension 重建之前
    #     落地，否则这轮重建又用旧输入算一遍。
    #     顺序敏感：补采 → 扣非/监管，再进 indicator_ext。
    report_step("cashflow_supplement", owner._refresh_cashflow_supplement())
    report_step("balance_sheet_ext", owner._refresh_balance_sheet_ext())
    report_step("deducted_profit", owner._refresh_deducted_profit())
    report_step("fixed_assets", owner._refresh_fixed_assets())
    report_step("regulatory_metrics", owner._refresh_regulatory_metrics())

    # 6. 重试失败任务（先清理已达标的历史冗余与无重试路径的死循环条目）。
    #    旧位置在统计域之后：重试成功的价格/财务/分红/融资/曲线数据会
    #    再等一整轮才进入快照。现在移到指标重算之前，并把影响快照的
    #    重试成功代码并入本轮重算集合。
    retry_recompute_codes: list[str] = []
    owner._cleanup_unretryable_tasks()
    owner._cleanup_completed_announcement_retries()
    owner._cleanup_redundant_index_valuation_retries()
    owner._resolve_complete_missing_records()
    if check_report["retry_tasks"]:
        expected_date = owner._latest_expected_trading_date(
            cn_today().strftime("%Y-%m-%d")
        )
        owner._cleanup_redundant_retries(expected_date)
        refreshed_tasks = owner._check_retry_tasks()
        if refreshed_tasks:
            retries_step = report_step(
                "retries", owner._retry_failed_tasks(refreshed_tasks),
            )
            retry_recompute_codes = list(
                retries_step.get("recompute_codes", [])
            )

    # 5.3 手工链自动接入②：扩展指标域重建（依据 S5 D28，P0）。
    #     必须排在快照指标之前：ext 落后于最新完整三表期时它就是死条件
    #     （界面 55 个扩展筛选字段全 NULL）。该步骤失败只让自己 failed，
    #     不动 indicator_snapshot，也不影响 readiness。
    report_step("indicator_ext", owner._refresh_indicator_ext())
    # 5.4 ROCE 域重建（2026-11-16，依据 S9/S10）。
    #     与 indicator_ext 同样的 D28 约束：派生域没有重建触发就会冻结，
    #     而 indicator_snapshot 的 roce_* 五列在每次快照重发时会被重算
    #     （见 calculator._publish_snapshot），前提是 roce_history 是最新的。
    #     失败只让本步骤 failed，不影响主链与 readiness。
    report_step("roce", owner._refresh_roce())

    # ─── 指标快照：**只算变化的那部分**（reports/145）────────────────────
    # 旧实现（2026-08-31 加固后）：`share_capital_changed` 为真时直接
    # `compute_snapshot_for_all()` —— 5,567 只 × 149.7 只/分 ≈ 35 分钟，而
    # 真正受影响的通常只有几十只。现在"算谁"的裁决只有唯一入口
    # `update_parts/indicator_scope.plan_indicator_scope`：
    #   增量集合 = **所有**"输入可能变了"的信号之并集（财务代码集 / 股本+上市
    #   状态+ST+停牌+CSRC 行业逐股指纹差异 / 价格 / 待重算名单 / 重试成功 /
    #   分红事件 / 回购融资）；全量只由可解释原因触发（口径版本 bump / 快照为空 /
    #   首次部署无指纹基线 / 增量集合超全市场 60%），另有 forced_full 运维开关。
    from app.core.indicators.calculator import IndicatorCalculator
    from app.core.update_parts.indicator_scope import (
        commit_indicator_scope,
        force_full_requested,
        periodic_full_days,
        plan_indicator_scope,
        settle_trading_calendar_fingerprint,
        settle_treasury_curve_fingerprint,
    )

    calculator = IndicatorCalculator(duck=owner.duck, sqlite=owner.sqlite)
    refreshed_financial_codes = list(
        financials.get("succeeded_codes", []) if financials else []
    )
    scope_plan = plan_indicator_scope(
        owner,
        sources={
            # 三大报表：新报告期 / 修正值 / 覆盖写 / 明细回填 / 失败重试成功
            "financial": refreshed_financial_codes,
            "financial_stale": owner._stale_financial_snapshot_codes(),
            "financial_backfill": detail_backfilled_codes,
            "retry": retry_recompute_codes,
            # 股本/上市名单/ST/停牌/行业：由逐股指纹差异补齐（不靠整体指纹）
            "share_capital": [],
            "tech_pending": tech_pending_codes,
            # 行情：价格步骤刚写过的代码 + 快照价格日落后于 raw 的代码
            "price": [*updated_price_codes, *owner._stale_price_snapshot_codes()],
            "technical_pending": technical_pending_codes,
            # 分红/除权公告、回购/融资事件
            "dividend_event": market_action_codes,
            "corporate_event": [*buyback_changed_codes, *funding_changed_codes],
        },
        # forced_full 的**唯一设置点**在 indicator_scope.force_full_requested
        # （owner 属性 > 配置项 update.indicator_force_full）。此前这里是
        # `getattr(owner, ...)` 读一个**从来没人写过**的属性 = 假开关。
        force_full=force_full_requested(owner),
    )
    report["indicator_scope"] = {
        "mode": scope_plan.mode,
        "reason": scope_plan.reason,
        "listed_count": scope_plan.listed_count,
        "changed_sources": dict(sorted(scope_plan.changed_sources.items())),
        "computation_version": scope_plan.computation_version,
        # 判不准/算不出时的**事实**必须能查到（不许只留在日志里）。
        "fingerprint_error": scope_plan.fingerprint_error,
        "planning_error": scope_plan.planning_error,
        "periodic_full_days": periodic_full_days(),
        # 交易日历（2026-11-21 盲区复核 #1）：它是全市场共用的标量输入面，
        # 变了可能把 MA/量能整列变 NULL，而行情行一个都没变。
        "trading_calendar_fingerprint": scope_plan.trading_calendar_fingerprint,
        "trading_calendar_changed": scope_plan.trading_calendar_semantics_changed,
        # 缺口日期数（#13-b）：缺口集合是"日历 × 逐日覆盖度 × 上市只数"的函数，
        # 覆盖度在两次日历变化之间变了也要重算（行情指纹差异门控）。
        # 报告里只放**个数**：缺口集合本身在状态表里（有序差值编码）。
        "trading_calendar_gap_days": len(scope_plan.trading_calendar_gap_days),
        "trading_calendar_gap_refreshed": scope_plan.trading_calendar_gap_refreshed,
        # 国债曲线（2026-11-21 独立审查缺陷 #14）：外部改写曲线也算变化，
        # 受影响面是全市场的 div_yield_spread_* / ttm_dividend_yield。
        "treasury_curve_fingerprint": scope_plan.treasury_curve_fingerprint,
        "treasury_curve_changed": scope_plan.treasury_curve_changed,
    }
    # 日历"内容变了但语义没变"（新增/删除的日期在行情表里有行）→ 不需要重算，
    # 但水位必须在这里推进：这一轮不会调 commit_indicator_scope（没算东西），
    # 不推进就每轮重复探测同一处变更。
    settle_trading_calendar_fingerprint(owner, scope_plan)
    if scope_plan.fingerprint_error:
        logger.warning("指标输入指纹不可用，本轮退回全量: %s", scope_plan.fingerprint_error)

    snapshot_step: dict[str, Any] = {
        "status": "skipped",
        "reason": "no_changed_stocks",
        "success": 0,
        "failed": 0,
    }
    ran_indicator_step = False
    if scope_plan.is_full:
        snapshot_step = calculator.compute_snapshot_for_all(progress_cb=indicator_progress)
        ran_indicator_step = True
        if snapshot_step.get("status") != "success" and not snapshot_step.get("reason"):
            snapshot_step["reason"] = (
                "price update retained; snapshot publication not ready"
            )
    else:
        # 完整重算组：财务/股本/名单/行业/重试/待重算，输入域不确定 → 整股 149 列。
        # 价格变化组只重算价格域字段；回购/融资变化组只重算分红融资比三列。
        # 待重算名单是"必须重算"的硬信号（qfq 滞后 / 技术三列待补）：除了
        # 范围裁决已经把它们算进去，这里再无条件并一次——将来谁改 SOURCE_DOMAIN
        # 漏掉一个来源，这两个名单仍然会把股票带进重算集合（宁可多算）。
        full_codes = list(dict.fromkeys([
            *scope_plan.full_codes,
            *tech_pending_codes,
        ]))
        price_codes = [
            code for code in dict.fromkeys([
                *scope_plan.price_codes,
                *technical_pending_codes,
            ])
            if code not in full_codes
        ]
        event_codes = [
            code for code in dict.fromkeys([*scope_plan.event_codes])
            if code not in full_codes
        ]
        # 依据 S7 §2.2 J6：qfq 滞后的股票**强制**进完整重算组 —— 它们要的是价格域
        # 全量重算（波动率/回撤/区间收益读 qfq 历史），而价格域增量路径
        # 会因为"最新价/最新日期没变"直接跳过（见 compute_price_sensitive）。
        # 2026-11-20（验收漏算 ⑧）：**行情指纹**抓到的股票同样必须强制 —— 外部
        # UPDATE 改的可能是历史某天的收盘价、成交量或整段 qfq，`latest_close` /
        # `latest_price_date` 与快照一模一样，不强制就会被"最新价没变 → 跳过"
        # 吃掉，MA5/波动率/回撤永远停在旧值。
        price_force_codes = (
            set(full_codes)
            | set(price_xdxr_codes)
            | set(technical_pending_codes)
            | set(scope_plan.price_fingerprint_codes)
        )
        if price_raw_full_refetch:
            price_force_codes.update(updated_price_codes)
        if full_codes:
            snapshot_step = calculator.compute_snapshot_for_codes(
                full_codes, progress_cb=indicator_progress,
            )
            ran_indicator_step = True
        if price_codes:
            price_method = getattr(
                calculator, "compute_price_sensitive_for_codes", None,
            )
            if price_method is None:
                price_step = calculator.compute_snapshot_for_codes(
                    price_codes, progress_cb=indicator_progress,
                )
            else:
                price_step = price_method(
                    price_codes,
                    force_codes=price_force_codes,
                    progress_cb=indicator_progress,
                )
            if ran_indicator_step:
                snapshot_step = merge_indicator_steps(snapshot_step, price_step)
            else:
                snapshot_step = price_step
            ran_indicator_step = True
        if event_codes:
            event_method = getattr(
                calculator, "refresh_funding_dividend_fields", None,
            )
            if event_method is None:
                event_step = calculator.compute_snapshot_for_codes(
                    event_codes, progress_cb=indicator_progress,
                )
            else:
                event_step = event_method(event_codes)
            if ran_indicator_step:
                snapshot_step = merge_indicator_steps(snapshot_step, event_step)
            else:
                snapshot_step = event_step
            ran_indicator_step = True

    if ran_indicator_step:
        # 依据 S7 §2.2 J6：只有真正算过才清名单；rejected/skipped 与 failed_codes
        # 里的股票继续保留，下一轮再强制重算。
        if tech_pending_codes:
            snapshot_step["tech_recompute_pending_cleared"] = (
                owner._finalize_tech_recompute(snapshot_step, tech_pending_codes)
            )
        if technical_pending_codes:
            snapshot_step["technical_pending_cleared"] = (
                owner._finalize_technical_pending(
                    snapshot_step, technical_pending_codes,
                )
            )
        commit_indicator_scope(owner, scope_plan, snapshot_step)
        snapshot_step.update(
            scope_plan.report_fields(
                int(snapshot_step.get("success") or 0),
                step_reason=snapshot_step.get("reason"),
            )
        )
        report_step("indicators", snapshot_step)
    else:
        # 没有任何输入变化 → 这一轮一只都不算，但**必须入册**：
        # "为什么没算"和"为什么算"同样要能查（reports/145 §可观测）。
        skipped_step = {
            **snapshot_step,
            **scope_plan.report_fields(
                0,
                skipped=scope_plan.listed_count,
                step_reason=snapshot_step.get("reason"),
            ),
        }
        report_step("indicators", skipped_step)

    # 2026-11-23：国债曲线的「变化」有两个来源，**都必须走这条秒级快路径**：
    #   ① `treasury_changed_codes` —— 本轮的 `_refresh_treasury_curve` 自己发现变了；
    #   ② `scope_plan.treasury_curve_changed` —— 外部脚本改写 / 跨轮水位判定到变了。
    # 旧代码只处理 ①，而 ② 被 `indicator_scope` 升格成**全量**（5,575 只 × 149 列
    # ≈ 2.4 小时）。曲线**每交易日新增一行**，于是每天白烧一轮全量。
    # 现在 ② 也走这里，并且必须作用于**全市场**（`None` = 所有有快照的股票），
    # 因为"说不出只这几只"。顺序不变：仍在快照重算之后，用 merge 保护 rejected/partial。
    treasury_scope_changed = bool(
        getattr(scope_plan, "treasury_curve_changed", False)
    )
    if treasury_changed_codes or treasury_scope_changed:
        # 国债曲线变化只影响 ttm_dividend_yield / div_yield_spread_*，
        # 无需对全市场完整重算 PE/PB/成长/技术指标；专用批量刷新
        # 在正式库为秒级，取代旧的约 12 分钟全量重算。
        # ② 命中时传 None（全市场）；① 命中时用本轮检出的那批代码。
        treasury_step = calculator.refresh_treasury_spreads(
            None if treasury_scope_changed else treasury_changed_codes,
        )
        # 快路径**不算整股列** → 不会走 commit_indicator_scope → 国债水位没人推进。
        # 不推进就会每轮重新判出"曲线变了"（每轮多刷一次全市场、报告常年挂着假变化），
        # 所以这里在**成功后**单独推进水位；失败轮不写，下一轮重新判。
        if treasury_scope_changed and str(treasury_step.get("status")) == "success":
            settle_treasury_curve_fingerprint(owner, scope_plan)
        current = report["steps"].get("indicators")
        if current is not None:
            # rejected/partial 绝不能被国债利差刷新的 success 覆盖。
            report_step("indicators", merge_indicator_steps(current, treasury_step))
        else:
            report_step("indicators", treasury_step)

    # 3. 业务概览低频域（依据 S1 独立域）：仅当自动集成启用且间隔到期
    #    时执行；失败保留旧值并进入独立 retry/missing，绝不阻断价格/财务。
    #    ⚠️ 这一步是唯一会在 DuckDB 内部 FATAL 下被原生 fail-fast 打死的步骤
    #    （business_breakdown 索引 ↔ 堆失联，见 duckdb_store 模块注释）。
    #    因此**进入前**先落一次"begin"：崩溃后 `current_step` 必须指向它，
    #    否则现场只剩上一步的名字，等于又一次"无声"。
    persist_step_progress("business_overview", state="started")
    report_step("business_overview", owner._refresh_business_overview(detail_cb=detail_cb))

    # 4. 国债曲线已提前到指标快照重算之前执行。

    # 5. 历史股本链 + 统计域（依据 S2 P4）：有界续传；失败不阻断其他步骤
    report_step("capital_history", owner._refresh_capital_history(detail_cb=detail_cb))
    report_step(
        "research_statistics",
        owner._refresh_research_statistics(
            parallel_workers=max(1, int(owner.research_statistics_parallel_workers)),
            detail_cb=detail_cb,
        ),
    )

    # 5.4 手工链自动接入③：ETF 行情 + 港股分红（依据 S5 D29 ⑤⑥）。
    #     两者都是"独立低频域"：不进 A 股 readiness、不影响主链快照，
    #     只用各自的水位 + 每轮上限推进。放在统计域之后，避免它们的
    #     网络等待挤在价格/财务的临界路径上。
    report_step("etf_prices", owner._refresh_etf_prices())
    report_step("hk_prices", owner._refresh_hk_prices())
    report_step("hk_dividends", owner._refresh_hk_dividends())

    # 5.1 融资事件/失败重试已提前到指标快照重算之前执行；这里只保留
    #     指数估值每日 1 次低频域。失败保留旧值并进入独立 retry/missing。
    report_step("index_valuation", owner._refresh_index_valuation())

    # 5.5 卖方一致预期快照（schema v48，依据 S11 §2.2 #13）。
    #     接口只给**当期横截面**、无历史参数（source_probe §1.B6），所以「今天不打点，
    #     这一天就永远没有」——它必须每天都跑。低频纪律与 etf_prices 同款：
    #     data_refresh_state 水位每日最多 1 次（值 = 北京日期），失败只让本步骤
    #     failed/partial，不影响主链快照与 readiness。
    report_step("analyst_forecast", owner._refresh_analyst_forecast())

    # 5.6 浮动黑名单重算（2026-11-22，用户裁定「规则驱动 + 每次更新比较 + 有进有出」）。
    #     放最后一步的理由：规则引用的换手率/波动率/市值都是 prices+indicators 派生的，
    #     早算会拿到上一交易日的数。失败保留上一轮名册，不清空。
    report_step("floating_blacklist", owner._refresh_floating_blacklist())

    # ─── 状态记账（reports/197 §2 第二处：补好了却仍记 partial）─────────────
    # 重试把失败的那几只补完之后，"prices 是 partial"已经是**历史**，不是本轮
    # 收尾时的事实。不提升就会出现 2026-11-30 实测的那一幕：日志逐个打出
    # "重试成功并落库: …"、`重试完成: 成功 3, 仍失败 0`，整轮却仍是 partial，
    # 而 `auto_update_state.last_success_at` 停在 3 天前（数据其实已是最好的状态）。
    _promote_prices_after_retry(report, logger=logger)

    report["status"] = aggregate_job_status(report["steps"])
    report["finished_at"] = datetime.now(UTC).isoformat()

    logger.info(f"增量更新完成: {report['status']}")
    return report


# ─────────────────────────────────────────────────────────────────────────────
# retry-only 快路径 + 状态记账（reports/197 §2，2026-11-30 实测）
#
# 两个出问题的事实在同一条日志里：第 1 轮 147.7 分钟 → `partial`（价格失败 3 只）
# → 这 3 只进 `retry_list` → `auto_update_is_due()` 只看"有到期重试"就返回 True
# → **整轮重跑 66.8 分钟**（价格阶段把 5,429 只全部重抓一遍），而真正需要做的
# 只有 3 只股票的重试；第 2 轮重试 3/3 成功后，整轮**仍是 partial**，
# `auto_update_state.last_success_at` 停在 3 天前。
#
# 下面三个函数是这条链上唯一的改动点：
#   * `_retry_only_evidence` —— 什么时候允许只跑重试（判据，不成立就退正常路径）；
#   * `_run_retry_only_cycle` —— 只跑重试 + 它要求的指标重算；
#   * `_promote_prices_after_retry` —— 重试补齐后把 prices 的 partial/failed
#     提升为 success（保留原始状态），让 `report["status"]` 反映"数据实际已完整"。
#
# 为什么不写进主函数体内：`tests/regression/test_update_step_inventory.py` 用
# `report_step("字面量", …)` 的**首次出现顺序**钉住 `STEP_ORDER`，把这些
# `report_step` 调用放在主流程之前会改掉"首现顺序"（那正是它要守的东西）。
# 三个函数都不会跑在 `run_incremental_update_flow` 之外，签名与注入项都是显式的。
# ─────────────────────────────────────────────────────────────────────────────


def _retry_only_evidence(
    owner: Any,
    check_report: dict[str, Any],
    *,
    max_stocks: int,
    logger: logging.Logger,
) -> dict[str, Any] | None:
    """判断"本轮唯一的动因就是有到期重试"，成立时返回判据证据，否则返回 ``None``。

    判据（三条同时成立）：

    1. ``check_report["retry_tasks"]`` 非空 —— 确实有到期重试；
    2. ``check_report["new_trading_days"]`` 为空 —— 没有新交易日，价格窗口没前进；
    3. **价格目标日已达成** —— ``check_report["latest_local_price_date"]``
       （= ``owner._get_latest_local_price_date()`` 的读数）
       ≥ ``owner._latest_expected_trading_date(cn_today())``。

    第 3 条**不重新实现一套目标日逻辑**（R1：一个事实只能有一个实现）：目标日仍由
    `IncrementalUpdater._latest_expected_trading_date` 给出（含"当天 15:30 前用上一
    个已收盘交易日"的口径），本地水位仍由 `check_report` 里已有的
    ``latest_local_price_date`` 给出，这里只做一次字符串比较。

    ``max_stocks > 0``（``--max-stocks`` 有界更新）**不算** retry-only：有界更新的
    语义就是"抓 N 只的价格"，把价格步骤跳掉会让这个开关变成空操作。

    判据只是提速开关，**不许反过来决定更新是否发生**：任何异常（如读不到交易日历）
    都退回正常路径，只记一条 warning。
    """
    if max_stocks > 0:
        return None
    retry_tasks = check_report.get("retry_tasks") or []
    if not retry_tasks:
        return None
    if check_report.get("new_trading_days"):
        return None
    latest_local = check_report.get("latest_local_price_date")
    if not latest_local:
        return None
    try:
        target_date = owner._latest_expected_trading_date(cn_today().strftime("%Y-%m-%d"))
    except Exception as error:  # noqa: BLE001 - 判据不可用就退回正常路径
        logger.warning("retry-only 判据计算失败，按正常路径执行: %s", error)
        return None
    latest_local = str(latest_local)[:10]
    target_date = str(target_date)[:10]
    if latest_local < target_date:
        return None
    return {
        "retry_tasks": len(retry_tasks),
        "new_trading_days": 0,
        "latest_local_price_date": latest_local,
        "target_date": target_date,
    }


def _run_retry_only_cycle(
    owner: Any,
    report: dict[str, Any],
    *,
    evidence: dict[str, Any],
    report_step: Callable[[str, dict[str, Any]], dict[str, Any]],
    indicator_progress: Callable[[dict[str, Any]], None],
    logger: logging.Logger,
) -> dict[str, Any]:
    """retry-only 快路径：只跑"重试 + 它要求的指标重算"，其余步骤如实记 skipped。

    与全量路径的**同源**关系（没有第二份实现）：

    * 重试前置清理与 ``_retry_failed_tasks`` 是主流程第 6 段逐字同一串调用；
    * 指标重算仍走 ``IndicatorCalculator.compute_snapshot_for_codes``（全量路径
      "完整重算组"用的同一个入口），且只为 ``retries`` 步骤给出的
      ``recompute_codes`` 算 —— 不做 ``plan_indicator_scope`` 的全市场裁决：
      快路径的**唯一目的**就是不要那 66.8 分钟。

    为什么"没有执行的步骤"也进 ``report["steps"]``：读者必须能一眼看出这轮到底
    跑了什么。但它们是**直接写入** ``report["steps"]`` 而不是走 ``report_step``：
    这些步骤没有执行，不该产生 progress 事件（25 条"跳过"会把真正的进度冲掉），
    而最终 report / ``job_logs.details_json`` 一样能看到它们。
    """
    # ① 未执行的登记步骤：一律 skipped + reason=retry_only_cycle（名字取自
    #    STEP_ORDER —— 步骤清单的唯一可读索引，不在这里手写第二份清单）。
    for step in STEP_ORDER:
        if step.name in {"retries", "indicators"}:
            continue
        report["steps"][step.name] = {
            "status": "skipped",
            "reason": RETRY_ONLY_SKIPPED_REASON,
        }

    # ② 重试前置清理（与主流程第 6 段同一串调用、同一个顺序）。
    owner._cleanup_unretryable_tasks()
    owner._cleanup_completed_announcement_retries()
    owner._cleanup_redundant_index_valuation_retries()
    owner._resolve_complete_missing_records()
    owner._cleanup_redundant_retries(evidence["target_date"])

    refreshed_tasks = owner._check_retry_tasks()
    retries_step: dict[str, Any] = {}
    recompute_codes: list[str] = []
    if refreshed_tasks:
        retries_step = report_step("retries", owner._retry_failed_tasks(refreshed_tasks))
        recompute_codes = [
            str(code) for code in (retries_step.get("recompute_codes") or [])
        ]
    else:
        # 前置清理把队列清空了（已达标 / 不可重试 / 已过退避窗口）→ 无动作可做。
        # 如实入册为 skipped，绝不因此退回 66 分钟的整轮重跑。
        report["steps"]["retries"] = {
            "status": "skipped",
            "reason": "no_pending_retry_tasks",
        }

    # ③ 重试成功改了快照输入 → 补一次指标重算（只算这几只）。
    if recompute_codes:
        from app.core.indicators.calculator import IndicatorCalculator

        calculator = IndicatorCalculator(duck=owner.duck, sqlite=owner.sqlite)
        report_step(
            "indicators",
            calculator.compute_snapshot_for_codes(
                recompute_codes, progress_cb=indicator_progress,
            ),
        )
    else:
        report["steps"]["indicators"] = {
            "status": "skipped",
            "reason": RETRY_ONLY_SKIPPED_REASON,
        }

    report["status"] = aggregate_job_status(report["steps"])
    report["finished_at"] = datetime.now(UTC).isoformat()
    logger.info(
        "增量更新完成: %s（retry-only 快路径：重试 %d 个任务，成功 %d，仍失败 %d）",
        report["status"],
        int(retries_step.get("total") or 0),
        int(retries_step.get("succeeded") or 0),
        int(retries_step.get("still_failing") or 0),
    )
    return report


def _promote_prices_after_retry(report: dict[str, Any], *, logger: logging.Logger) -> bool:
    """重试补齐后把 ``prices`` 的 partial/failed 提升为 success（保留原始证据）。

    判据：``prices`` 是 partial/failed，且本轮 ``retries`` 步骤 ``still_failing == 0``
    且 ``succeeded > 0`` —— 即"让价格降级的那些失败，本轮已经全部重试成功"。
    ``still_failing > 0``（还有没补上的）或本轮没重试成功过 → 原样保留 partial，
    一个字都不改（`tests/regression/test_retry_only_cycle_and_status.py` 反向用例）。

    原始状态不销毁：写进 ``status_before_retry_promotion``，并留
    ``promoted_after_retry=True``，状态页/复盘可以区分"一次跑成的 success"与
    "重试补齐后的 success"（R2：状态由事实派生，但证据必须留着）。

    这一步之后才调 ``aggregate_job_status``：``report["status"]`` 必须反映
    "数据实际已完整"，而 ``auto_update.AutoUpdateController.run_once`` 只在
    ``status == "success"`` 时写 ``last_success_at``（auto_update.py:428-432）。
    """
    steps = report.get("steps") or {}
    prices = steps.get("prices")
    retries = steps.get("retries")
    if not isinstance(prices, dict) or not isinstance(retries, dict):
        return False
    status_before = str(prices.get("status") or "")
    if status_before not in {"partial", "failed"}:
        return False
    succeeded = int(retries.get("succeeded") or 0)
    still_failing = int(retries.get("still_failing") or 0)
    if still_failing != 0 or succeeded <= 0:
        return False
    prices["status"] = "success"
    prices["status_before_retry_promotion"] = status_before
    prices["promoted_after_retry"] = True
    attempted = max(int(retries.get("total") or 0), succeeded)
    logger.info(
        "增量更新状态提升: prices %s → success（重试 %d/%d 成功）",
        status_before, succeeded, attempted,
    )
    return True
