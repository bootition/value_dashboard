"""财务三表历史水位与存量补齐（2026-11 新股 TTM 事故的唯一实现处）。

## 事故与根因（本模块存在的理由）

38 只 2026-08~10 上市的新股 `income_statement` 只有 1 期 → TTM 算不出 →
`revenue_yoy` 等同比指标 38 只全空。根因是一条写死的请求参数：
`_fetch_financial_trio` 向财务报表首要源 sina 要数据时写死 `extra_params={"num": "1"}`。
sina 会**按 num 截断**历史（`sina_adapter.py` 读 `request.extra_params["num"]`，
缺省才给 `"1000"`；`akshare_eastmoney` 忽略 num），于是：

* 新股首次入库就走增量路径 → 首期入库当场把历史截断成 1 期；
* 之后每次刷新又被 `report_date > latest_local` 过滤掉旧期 → 历史**永久**补不回来。

所以"一个请求该要几期"必须由**本地已有几期**决定（:func:`fetch_num`），
并且"历史本就残缺时不许再按最新期过滤"（:func:`rows_to_write`）——只改 num
不改过滤，取回来的历史仍会被丢掉，补齐是空转。

## 为什么在 `update_parts/` 而不是 `IncrementalUpdater`

`app/core/update.py` 有行数棘轮（`tests/regression/test_update_structure.py::
UPDATE_PY_MAX_LINES`，只许降）。本模块按该测试自己给出的方向交付：逻辑放这里，
`update.py` 只留同名薄委托（签名 / 返回值 / 日志通道不变）。

## 范式

模块级函数 + **显式传 `owner`**（与 `prices_step.py` 同一写法）：不把 god class
实例当 `self` 用，`update_parts` 也不反向 import `app.core.update`。
`owner` 只要具备 `duck` / `refetch_one` / `refetch_financial_trio` 这几个面。
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any

logger = logging.getLogger(__name__)

FINANCIAL_TABLES: tuple[str, ...] = ("balance_sheet", "income_statement", "cash_flow")

# 本地已有多少期才算"历史够用"，可以只取最新 1 期做增量。TTM 至少要 5 期
# （最近 4 个报告期 + 上年同期），同比/CAGR 还要更长的基线，所以取 10 期
# （TTM 需求的 2 倍余量）。
FINANCIAL_HISTORY_READY_PERIODS = 10
# 连 TTM 都算不出的"薄历史"阈值：已上市但某张表只有 1~4 期的股票必须进存量补齐集合。
FINANCIAL_HISTORY_MIN_PERIODS = 5


def latest_report_date(owner: Any, stock_code: str, data_type: str) -> str | None:
    """本地最新财务报告期（balance_sheet/income_statement/cash_flow）。"""
    table = data_type if data_type in FINANCIAL_TABLES else None
    if table is None:
        return None
    try:
        rows = owner.duck.read_query(
            f"SELECT MAX(report_date) as latest FROM {table} WHERE stock_code = ?",
            [stock_code],
        )
        if rows and rows[0]["latest"]:
            return str(rows[0]["latest"])
    except Exception as e:
        logger.warning(f"获取 {table} 最新报告期失败: {e}")
    return None


def count_financial_periods(owner: Any, stock_code: str, data_type: str) -> int:
    """本地已有报告期数（balance_sheet/income_statement/cash_flow）。

    失败一律**保守返回 0**（当作历史残缺 → 走全量重取）：多取一次是幂等重写，
    少取一次则是永久缺口（2026-11 事故的教训）。
    """
    table = data_type if data_type in FINANCIAL_TABLES else None
    if table is None:
        return 0
    try:
        rows = owner.duck.read_query(
            f"SELECT COUNT(DISTINCT report_date) AS periods FROM {table} WHERE stock_code = ?",
            [stock_code],
        )
        if rows and rows[0]["periods"] is not None:
            return int(rows[0]["periods"] or 0)
    except Exception as e:
        logger.debug(f"统计 {table} 报告期数失败，按 0 期处理: {e}")
    return 0


def fetch_num(periods: int) -> str:
    """一个财务请求该向源要几期：`"1"`（增量）或 `"1000"`（整段历史）。

    2026-11 事故的原始一行硬编码就是这里的反面教材：写死 `"num": "1"` 时，
    sina 对**首次入库的新股**只返回 1 期，历史当场被截断。判据是本地已有期数
    （见 :func:`count_financial_periods`），不是"这次是不是增量刷新"。
    """
    return "1" if periods >= FINANCIAL_HISTORY_READY_PERIODS else "1000"


def rows_to_write(
    periods: int,
    rows: list[dict[str, Any]],
    latest_local: str | None,
) -> list[dict[str, Any]]:
    """挑出该落库的行：历史够用时只写比本地更新的期。

    历史残缺（`periods < FINANCIAL_HISTORY_READY_PERIODS`）时**整段返回**：
    否则整段重取回来的旧期会被 `report_date > latest_local` 再过滤一次，
    38 只新股的历史永远停在 1 期。upsert 以 `(stock_code, report_date)` 为主键
    且空值走 `COALESCE(excluded.x, table.x)`，重写已有期是幂等且不会清空旧值。
    """
    if periods >= FINANCIAL_HISTORY_READY_PERIODS:
        return [
            row for row in rows
            if not latest_local or str(row.get("report_date") or "") > latest_local
        ]
    return list(rows)


# ─── 定期报告更正/重述（restatement）──────────────────────────────────────
#
# 2026-12 现场（002714.SZ 2026Q3 interest_expense）：更正公告已发现、Sina 也
# 重新抓回 1 行，但 `rows_to_write` 只放行 report_date > latest_local 的行，
# 同报告期的更正值被整行丢弃；随后 `_refresh_financials` 又把"skipped 但本地
# 已有最新期"判成功，公告被永久标 seen。restatement 模式解决两件事：
#   1. 取全量历史（num=1000）并绕过日期水位过滤（含往年旧期更正）；
#   2. 与本地逐值比较，只落"确实变了"的行/列（源仍给旧值或同值就不落）。

#: restatement 瘦身行里保存完整源行的键。`_upsert_financial_row` 会忽略未知
#: 键；持久化 helper 在 upsert 后用它回填 `raw_data`，避免只用变化列覆盖原始材料。
RESTATEMENT_RAW_KEY = "_restatement_raw"
#: 瘦身行里保存"变更字段 → 本地旧值"的键（版本仓写旧值/新版本用）。
RESTATEMENT_OLD_KEY = "_restatement_old"
#: 不参与差异比较的簿记列。
_RESTATEMENT_BOOKKEEPING = frozenset({"stock_code", "report_date", "report_type", "raw_data"})


def _values_differ(current: Any, incoming: Any) -> bool:
    """incoming 为空 = 源未提供该列（COALESCE 保旧值），不算变化。"""
    if incoming is None:
        return False
    if current is None:
        return True
    if isinstance(current, bool) or isinstance(incoming, bool):
        return current != incoming
    if isinstance(current, (int, float)) and isinstance(incoming, (int, float)):
        try:
            return not math.isclose(
                float(current), float(incoming), rel_tol=1e-9, abs_tol=1e-6,
            )
        except (TypeError, ValueError, OverflowError):
            return current != incoming
    return current != incoming


def local_rows_by_date(
    owner: Any, stock_code: str, data_type: str,
) -> dict[str, dict[str, Any]]:
    """本地三表该股现行值（按 report_date 索引），供 restatement 逐值比较。"""
    if data_type not in FINANCIAL_TABLES:
        return {}
    rows = owner.duck.read_query(
        f"SELECT * FROM {data_type} WHERE stock_code = ?", [stock_code],
    )
    return {
        str(row.get("report_date") or "")[:10]: dict(row)
        for row in (rows or [])
        if row.get("report_date")
    }


def restatement_rows_to_write(
    rows: list[dict[str, Any]],
    local_rows: dict[str, dict[str, Any]],
    *,
    stock_code: str,
    target_report_date: str | None = None,
    ambiguous_period: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, list[str]]]:
    """更正公告专用的"变化行/列"挑选；返回 (瘦身行, 各期变化列)。

    2026-12 新证据：sina num=1000 返回 60 期，若全历史与本地比较，绝大多数
    "变化"是本地 NULL 的历史明细缺口，不能借更正公告当更正落库/写版本。
    因此：
    * 有目标报告期（标题解析）→ **只比较该期**，其余期一律不进入；
    * 无目标期 → 只比较本地本来就有行的期、且只比较本地本来非 NULL 的字段
      （不插入新期、不填 NULL、不扩散）；
    * 目标期本地无行或缺字段（旧值 NULL）→ 视为数据缺口，不落更正。
    * 变化行带 ``RESTATEMENT_OLD_KEY``（真实旧值）与 ``RESTATEMENT_RAW_KEY``。
    """
    if ambiguous_period:
        return [], {}
    target = str(target_report_date or "")[:10] or None
    changed_rows: list[dict[str, Any]] = []
    changed_fields: dict[str, list[str]] = {}
    for row in rows:
        report_date = str(row.get("report_date") or "")[:10]
        if not report_date:
            continue
        if target is not None and report_date != target:
            continue
        local = local_rows.get(report_date)
        if local is None:
            # 更正不是补历史缺口：本地没有这一期就不写。
            continue
        changed: dict[str, Any] = {}
        for key, value in row.items():
            if key in _RESTATEMENT_BOOKKEEPING or key in {
                RESTATEMENT_RAW_KEY, RESTATEMENT_OLD_KEY,
            }:
                continue
            if key not in local:
                continue  # 非主表列（如适配器内部字段）不参与比较
            current = local.get(key)
            if current is None:
                continue  # 本地本来 NULL：缺口 ≠ 更正，不得用源值悄悄填
            if _values_differ(local.get(key), value):
                changed[str(key)] = value
        if not changed:
            continue
        slim: dict[str, Any] = {
            "stock_code": str(row.get("stock_code") or stock_code),
            "report_date": row.get("report_date"),
            **changed,
            RESTATEMENT_OLD_KEY: {key: local.get(key) for key in changed},
            RESTATEMENT_RAW_KEY: dict(row),
        }
        changed_rows.append(slim)
        changed_fields[report_date] = sorted(changed)
    return changed_rows, changed_fields


def restatement_outcome_state(outcomes: list[dict[str, Any]]) -> str:
    """单只股票 restatement 的结算态：changed / no_diff / failed。

    只有三表全部成功且至少一张表实际写入变化行，才是 ``changed``。
    """
    if any(outcome.get("status") != "success" for outcome in outcomes):
        return "failed"
    if any(not outcome.get("skipped") for outcome in outcomes):
        return "changed"
    return "no_diff"


def persist_fetched_rows(
    initializer: Any,
    conn: Any,
    stock_code: str,
    fetched: dict[str, tuple[Any, list[dict[str, Any]]]],
    *,
    restatement_meta: dict[str, Any] | None = None,
    trading_dates: Any = None,
) -> None:
    """把本批 fetched 行与 fetch_batch/source_audit 血缘写进调用方事务。

    与 ``update.py::_persist_fetched_trio_in_connection`` 原实现等价；restatement
    瘦身行带 ``RESTATEMENT_RAW_KEY`` 时，upsert 后用完整源行回填 ``raw_data``。
    ``restatement_meta``（公告 id/日期/标题）非空时，在**同一事务**里追写字段级
    版本仓：版本写入失败会连同主表/审计一起回滚 → 不会出现"公告标成功但无版本"。
    """
    for data_type, (_, rows) in fetched.items():
        for row in rows:
            initializer._upsert_financial_row(conn, data_type, stock_code, row)
            raw_payload = row.get(RESTATEMENT_RAW_KEY)
            if raw_payload is not None and data_type in FINANCIAL_TABLES:
                conn.execute(
                    f"UPDATE {data_type} SET raw_data = ? "
                    f"WHERE stock_code = ? AND report_date = ?",
                    [json.dumps(raw_payload, ensure_ascii=False, default=str),
                     stock_code, row.get("report_date")],
                )
    for data_type, (result, rows) in fetched.items():
        batch_id = initializer._record_batch_in_connection(
            conn, result, data_type, len(rows),
        )
        initializer._record_field_audit_in_connection(
            conn, result, rows, stock_code, "report_date", batch_id,
        )
    if restatement_meta:
        from app.core.financial_versions.ingest import record_restatement_versions_in_connection

        record_restatement_versions_in_connection(
            conn,
            sqlite=getattr(initializer, "sqlite", None),
            stock_code=stock_code,
            fetched=fetched,
            announcement=restatement_meta,
            trading_dates=trading_dates,
        )


def persist_financial_trio(
    owner: Any,
    stock_code: str,
    outcomes: list[dict[str, Any]],
    fetched: dict[str, tuple[Any, list[dict[str, Any]]]],
    *,
    restatement_meta: dict[str, Any] | None = None,
    trading_dates: Any = None,
) -> list[dict[str, Any]]:
    """单股三表 + 版本落库（独立事务；原 update.IncrementalUpdater 实现搬入）。"""
    if not fetched:
        return outcomes
    from app.core.init import DataInitializer

    initializer = DataInitializer(
        duck=owner.duck, sqlite=owner.sqlite, adapter_mgr=owner.adapter_mgr,
    )
    try:
        with owner.duck.transaction() as conn:
            persist_fetched_rows(
                initializer, conn, stock_code, fetched,
                restatement_meta=restatement_meta, trading_dates=trading_dates,
            )
    except Exception as error:
        for outcome in outcomes:
            if outcome.get("status") == "success" and not outcome.get("skipped"):
                outcome["status"] = "failed"
                outcome["error"] = str(error)
        return outcomes
    balance = fetched.get("balance_sheet")
    if balance is not None:
        try:
            initializer._record_missing_financial_sector_fields(stock_code, balance[1])
        except Exception:
            logger.debug("记录 %s 金融业缺失字段失败（非致命）", stock_code)
    return outcomes


def persist_financial_batch(
    owner: Any,
    items: list[tuple[str, list[dict[str, Any]], dict[str, tuple[Any, list[dict[str, Any]]]]]],
    *,
    restatement_meta_by_code: dict[str, dict[str, Any]] | None = None,
    trading_dates: Any = None,
) -> None:
    """批量三表 + 版本落库（一个事务；失败退化逐股；原 update.py 实现搬入）。"""
    from app.core.init import DataInitializer

    if not items:
        return
    meta_by_code = restatement_meta_by_code or {}
    initializer = DataInitializer(
        duck=owner.duck, sqlite=owner.sqlite, adapter_mgr=owner.adapter_mgr,
    )
    try:
        with owner.duck.transaction() as conn:
            for code, _, fetched in items:
                persist_fetched_rows(
                    initializer, conn, code, fetched,
                    restatement_meta=meta_by_code.get(code),
                    trading_dates=trading_dates,
                )
    except Exception as error:
        logger.warning("财务批量写入失败，退化为逐股单事务: %s", error)
        for code, outcomes, fetched in items:
            persist_financial_trio(
                owner, code, outcomes, fetched,
                restatement_meta=meta_by_code.get(code), trading_dates=trading_dates,
            )
        return
    for code, _, fetched in items:
        balance = fetched.get("balance_sheet")
        if balance is None:
            continue
        try:
            initializer._record_missing_financial_sector_fields(code, balance[1])
        except Exception:
            logger.debug("记录 %s 金融业缺失字段失败（非致命）", code)


def thin_codes(owner: Any) -> list[str]:
    """已上市但**财报历史不足**的股票（某张表只有 1~4 期）。

    2026-11 事故的存量入口：那 38 只新股的**核心字段是齐的**（1 期数据足以让
    `has_core_financials` 为真），所以旧的"缺核心输入"判据永远选不到它们；
    但它们只有 1 期，TTM/同比都算不出。"缺历史"与"缺核心字段"是两件事。

    只取 1~4 期而不是 `< 5`（含 0 期）：0 期的股票已经由
    `has_core_financials = false` 那条路径覆盖，重复入列只会多花一轮请求。
    查询失败时**保守返回空**（宁可不补，也不把集合悄悄变成全市场）。
    """
    try:
        rows = owner.duck.read_query(
            f"""
            SELECT m.stock_code
            FROM stock_meta m
            LEFT JOIN (
                SELECT stock_code, COUNT(DISTINCT report_date) AS periods
                FROM balance_sheet GROUP BY stock_code
            ) bs ON bs.stock_code = m.stock_code
            LEFT JOIN (
                SELECT stock_code, COUNT(DISTINCT report_date) AS periods
                FROM income_statement GROUP BY stock_code
            ) ic ON ic.stock_code = m.stock_code
            LEFT JOIN (
                SELECT stock_code, COUNT(DISTINCT report_date) AS periods
                FROM cash_flow GROUP BY stock_code
            ) cf ON cf.stock_code = m.stock_code
            WHERE m.is_listed IS TRUE
              AND (
                COALESCE(bs.periods, 0) BETWEEN 1 AND {FINANCIAL_HISTORY_MIN_PERIODS - 1}
                OR COALESCE(ic.periods, 0) BETWEEN 1 AND {FINANCIAL_HISTORY_MIN_PERIODS - 1}
                OR COALESCE(cf.periods, 0) BETWEEN 1 AND {FINANCIAL_HISTORY_MIN_PERIODS - 1}
              )
            ORDER BY m.stock_code
            """
        )
        return [str(row["stock_code"]) for row in rows]
    except Exception as error:
        logger.warning(f"统计财报历史不足的股票失败（本轮不做历史补齐）: {error}")
        return []


def replenish_missing_core_data(owner: Any, max_stocks: int = 0) -> dict[str, Any]:
    """补齐已上市股票缺失的核心输入，并把"财报历史不足"的股票一并补上。

    原有判据只看"核心字段/日线是否**存在**"，于是 2026-11 那 38 只只有 1 期财报
    的新股永远不合格（它们样样都有，只是历史被截断）。这里把 :func:`thin_codes`
    并入同一批目标，并用 `owner.refetch_financial_trio`（三表整段重取 + 单事务
    落盘）复用既有写入路径，不新写一套写入。
    """
    rows = owner.duck.read_query(
        """
        SELECT
            m.stock_code,
            m.exchange,
            EXISTS (
                SELECT 1
                FROM balance_sheet bs
                JOIN income_statement ic
                  ON ic.stock_code = bs.stock_code AND ic.report_date = bs.report_date
                JOIN cash_flow cf
                  ON cf.stock_code = bs.stock_code AND cf.report_date = bs.report_date
                WHERE bs.stock_code = m.stock_code
                  AND bs.total_assets IS NOT NULL
                  AND bs.total_liabilities IS NOT NULL
                  AND COALESCE(bs.total_equity_parent, bs.total_equity) IS NOT NULL
                  AND ic.revenue IS NOT NULL
                  AND ic.parent_net_profit IS NOT NULL
                  AND cf.cf_from_operating IS NOT NULL
            ) AS has_core_financials,
            EXISTS (
                SELECT 1 FROM price_daily_raw raw
                WHERE raw.stock_code = m.stock_code AND raw.close IS NOT NULL
            ) AS has_raw_price,
            EXISTS (
                SELECT 1 FROM price_daily_qfq qfq
                WHERE qfq.stock_code = m.stock_code AND qfq.close IS NOT NULL
            ) AS has_qfq_price
        FROM stock_meta m
        WHERE m.is_listed IS TRUE
        ORDER BY m.stock_code
        """
    )
    targets = [
        row
        for row in rows
        if not (
            row["has_core_financials"]
            and row["has_raw_price"]
            and row["has_qfq_price"]
        )
    ]
    # 2026-11 存量补齐：财报历史不足的已上市股票并入同一批目标（核心字段齐但
    # 只有 1~4 期 → 旧判据认为"不缺"，不并入就永远补不回历史）。
    thin = set(thin_codes(owner))
    targeted_codes = {str(row["stock_code"]) for row in targets}
    for code in sorted(thin - targeted_codes):
        targets.append({
            "stock_code": code,
            "has_core_financials": True,
            "has_raw_price": True,
            "has_qfq_price": True,
        })
    targets.sort(key=lambda row: str(row["stock_code"]))
    if max_stocks > 0:
        targets = targets[:max_stocks]

    completed = 0
    completed_codes: list[str] = []
    failed_codes: list[str] = []
    history_candidates: list[str] = []
    history_succeeded: list[str] = []
    history_failed: list[str] = []
    for target in targets:
        code = str(target["stock_code"])
        results: list[dict[str, Any]] = []
        history_results: list[dict[str, Any]] = []
        if code in thin and target["has_core_financials"]:
            history_results = list(owner.refetch_financial_trio(code))
            results.extend(history_results)
        data_types: list[str] = []
        if not target["has_core_financials"]:
            data_types.extend(FINANCIAL_TABLES)
        if not target["has_raw_price"] or not target["has_qfq_price"]:
            data_types.append("price_daily")
        results.extend(owner.refetch_one(code, data_type) for data_type in data_types)
        if all(result["status"] == "success" for result in results):
            completed += 1
            completed_codes.append(code)
        else:
            failed_codes.append(code)
        if history_results:
            history_candidates.append(code)
            if all(result["status"] == "success" for result in history_results):
                history_succeeded.append(code)
            else:
                history_failed.append(code)

    return {
        "status": "success" if not failed_codes else "partial",
        "targeted": len(targets),
        "completed": completed,
        "completed_codes": completed_codes,
        "failed": len(failed_codes),
        "failed_codes": failed_codes[:20],
        # 可观测性：本次有多少只属于"历史残缺"、其中几成几败（job_logs 可见）
        "history_backfill": {
            "candidates": len(history_candidates),
            "succeeded": len(history_succeeded),
            "failed": history_failed[:20],
        },
    }
