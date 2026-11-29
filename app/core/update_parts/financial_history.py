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

import logging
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
