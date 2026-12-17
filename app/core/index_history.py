"""基准指数日线与历史成分（baostock）纯函数：解析、查询日计划、in/out 区间重建。

来源与实测（2026-12-17，`industry-benchmark-baostock-probe2.py` / `probe3.py`）
----------------------------------------------------------------------------
- 指数日线：`query_history_k_data_plus`，分别为
  `sh.000300`（2005-04-01 起）、`sh.000905`（2007-01-15 起）、`sh.000852`（2014-10-08 起）、
  `sh.000016`（2004-01-02 起）、`sz.399006`（2010-06-01 起）。价格指数（非全收益），
  字段 OHLC + volume + amount + pctChg，无换手率。
- 历史成分：`query_hs300_stocks(date)` / `query_zz500_stocks(date)` 真能按日返回历史名单；
  HS300 实测最早 2006-01-04（2005 年测试日期为空），ZZ500 自 2007-01-15。每行
  `updateDate, code, code_name`。
- **`updateDate` 实测是厂商名单快照的更新标记日，不是交易所换样生效日**：连续探测的
  2006-01-04→2006-01-02、2006-01-25→2006-01-23、2006-04-28→2006-04-24、2007-07-31→
  2007-07-31、2025-06-03→2025-06-02，多为该周周一/查询日。它只能作"首次观察到名单变化"
  的近似边界；6/12 月加 10/20 日探测可把常规换样误差压到数日，其他月份临时调整误差
  最大约一个月。**官方换样生效日必须另找公告核验**。
- 只覆盖 hs300/zz500；权重不由此源提供；**当前** 名单（2026-12-17）不得回填历史。

时间轴语义
----------
- 查询日 `as_of_date` 是"我在该日看到的名单"；快照 `update_date` = 该快照 `updateDate`
  众数（厂商更新标记日）。
- 相邻快照差集：新增股票的 `in_date` = 当前快照 `update_date`；移除股票的 `out_date`
  = 当前快照 `update_date`。首快照成员 `in_basis='first_snapshot_lower_bound'`（真实
  入池日可能更早，厂商历史只到 2006-01-04/2007-01-15）；末快照仍在池者 `out_date=None`
  （`out_basis='open_at_last_snapshot'`）。中间曾移除后再进入 → 多段区间，不并成一段。
- 月度末探测 + 6/12 月换样窗口内 10/20 日探测；若一个月内多次临时调整，只能按首次
  观察到变化的那次快照 `update_date` 归因，属近似，须在报告披露。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

__all__ = [
    "BENCHMARK_INDEX_SPECS",
    "BenchmarkIndexSpec",
    "ConstituentCountError",
    "MembershipTimelineError",
    "KLINE_FIELDS",
    "membership_change_events",
    "membership_intervals",
    "membership_probe_plan_size",
    "membership_summary",
    "parse_constituent_snapshot",
    "parse_index_kline_rows",
    "parse_trade_dates",
    "plan_membership_query_dates",
]

KLINE_FIELDS: tuple[str, ...] = (
    "date", "code", "open", "high", "low", "close", "volume", "amount", "pctChg",
)


@dataclass(frozen=True)
class BenchmarkIndexSpec:
    """基准指数规范：baostock 原索引码、日线起始边界、成分能力。"""

    index_code: str
    name: str
    baostock_code: str
    price_start_date: date
    membership_start_date: date | None = None
    membership_expected: int | None = None


BENCHMARK_INDEX_SPECS: dict[str, BenchmarkIndexSpec] = {
    "000300": BenchmarkIndexSpec(
        index_code="000300", name="沪深300", baostock_code="sh.000300",
        price_start_date=date(2005, 4, 1), membership_start_date=date(2006, 1, 4),
        membership_expected=300,
    ),
    "000905": BenchmarkIndexSpec(
        index_code="000905", name="中证500", baostock_code="sh.000905",
        price_start_date=date(2007, 1, 15), membership_start_date=date(2007, 1, 15),
        membership_expected=500,
    ),
    "000852": BenchmarkIndexSpec(
        index_code="000852", name="中证1000", baostock_code="sh.000852",
        price_start_date=date(2014, 10, 8),
    ),
    "000016": BenchmarkIndexSpec(
        index_code="000016", name="上证50", baostock_code="sh.000016",
        price_start_date=date(2004, 1, 2),
    ),
    "399006": BenchmarkIndexSpec(
        index_code="399006", name="创业板指", baostock_code="sz.399006",
        price_start_date=date(2010, 6, 1),
    ),
}


class ConstituentCountError(ValueError):
    """成分行数不符合预期（300/500）或出现重复代码。"""


class MembershipTimelineError(ValueError):
    """快照时间线不单调（生效日倒退）等异常。"""


def _to_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text or text.lower() in {"none", "nan", "nat", "null"}:
        return None
    try:
        return datetime.fromisoformat(text[:19]).date()
    except ValueError:
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").date()
        except ValueError:
            return None


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"none", "nan", "null"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _normalize_exchange_code(raw: Any) -> tuple[str | None, str | None]:
    """`sh.600000` → (`600000`, `SH`)；裸 6 位代码 → (`600000`, None)。"""
    text = "" if raw is None else str(raw).strip()
    if not text:
        return None, None
    if "." in text:
        prefix, code = text.split(".", 1)
        exchange = prefix.strip().upper()
        return code.strip().zfill(6), exchange
    return text.zfill(6), None


# ─── 指数日线 ──────────────────────────────────────────────────────


def parse_index_kline_rows(
    rows: Iterable[Sequence[Any]],
    *,
    index_code: str,
) -> list[dict[str, Any]]:
    """baostock 指数日线原始行 → 规范行（日期/浮点/去重校验）。"""
    if index_code not in BENCHMARK_INDEX_SPECS:
        raise ValueError(f"未知基准指数代码: {index_code}")
    spec = BENCHMARK_INDEX_SPECS[index_code]
    out: list[dict[str, Any]] = []
    seen: set[date] = set()
    for raw in rows:
        if len(raw) < len(KLINE_FIELDS):
            raise ValueError(f"指数 {index_code} 日线字段不足: {raw!r}")
        trade_date = _to_date(raw[0])
        if trade_date is None:
            raise ValueError(f"指数 {index_code} 日线日期非法: {raw[0]!r}")
        if trade_date in seen:
            raise ValueError(f"指数 {index_code} 日线日期重复: {trade_date.isoformat()}")
        seen.add(trade_date)
        close = _to_float(raw[5])
        if close is None:
            raise ValueError(f"指数 {index_code} {trade_date.isoformat()} close 为空")
        out.append(
            {
                "index_code": index_code,
                "trade_date": trade_date,
                "baostock_code": spec.baostock_code,
                "open": _to_float(raw[2]),
                "high": _to_float(raw[3]),
                "low": _to_float(raw[4]),
                "close": close,
                "volume": _to_float(raw[6]),
                "amount": _to_float(raw[7]),
                "pct_chg": _to_float(raw[8]),
                "source": "baostock",
            }
        )
    out.sort(key=lambda row: row["trade_date"])
    return out


# ─── 交易日历与探测日计划 ──────────────────────────────────────────


def parse_trade_dates(rows: Iterable[Sequence[Any]]) -> list[date]:
    """baostock `query_trade_dates` 行 → 交易日列表（升序去重）。"""
    days: set[date] = set()
    for raw in rows:
        if len(raw) < 2:
            raise ValueError(f"交易日字段不足: {raw!r}")
        day = _to_date(raw[0])
        flag = str(raw[1]).strip() if raw[1] is not None else ""
        if day is not None and flag == "1":
            days.add(day)
    return sorted(days)


def plan_membership_query_dates(
    trading_days: Iterable[date | str],
    start_date: date | str,
    end_date: date | str,
    *,
    midmonth_months: Sequence[int] = (6, 12),
    midmonth_days: Sequence[int] = (10, 20),
) -> list[date]:
    """生成成分探测日：起始交易日 + 每月最后交易日 + 6/12 月 10/20 日附近。

    目的：月度末覆盖全部历史；6/12 月（沪深300/中证500 常规调整窗口）加两次
    月中探测，降低"同一月内多次调整被并成一次"的近似误差。末尾显式包含
    `end_date` 之前最后一个交易日。
    """
    start = _to_date(start_date)
    end = _to_date(end_date)
    if start is None or end is None or start > end:
        raise ValueError(f"非法探测区间: {start_date!r}..{end_date!r}")
    days = sorted({d for d in (_to_date(x) for x in trading_days) if d is not None and start <= d <= end})
    if not days:
        raise ValueError(f"区间内没有交易日: {start.isoformat()}..{end.isoformat()}")
    out: set[date] = {days[0], days[-1]}
    by_month: dict[tuple[int, int], list[date]] = {}
    for day in days:
        by_month.setdefault((day.year, day.month), []).append(day)
    for month_days in by_month.values():
        out.add(month_days[-1])
    for (_, month), month_days in by_month.items():
        if month not in set(midmonth_months):
            continue
        for cutoff in midmonth_days:
            candidates = [d for d in month_days if d.day <= cutoff]
            if candidates:
                out.add(candidates[-1])
    return sorted(out)


# ─── 成分快照解析 ──────────────────────────────────────────────────


def parse_constituent_snapshot(
    index_code: str,
    query_date: date | str,
    rows: Iterable[Sequence[Any]],
    *,
    expected_count: int | None = None,
) -> dict[str, Any]:
    """baostock 成分名单行 → 快照（校验期望行数 + 无重复 + 生效日众数）。"""
    if index_code not in BENCHMARK_INDEX_SPECS:
        raise ValueError(f"未知基准指数代码: {index_code}")
    spec = BENCHMARK_INDEX_SPECS[index_code]
    expected = expected_count if expected_count is not None else spec.membership_expected
    if expected is None:
        raise ValueError(f"指数 {index_code} 未定义成分能力")
    as_of = _to_date(query_date)
    if as_of is None:
        raise ValueError(f"非法查询日: {query_date!r}")
    materialized = [list(item) for item in rows]
    if len(materialized) != expected:
        raise ConstituentCountError(
            f"{index_code} {as_of.isoformat()} 成分行数 {len(materialized)} != 期望 {expected}"
        )
    members: list[dict[str, Any]] = []
    update_counts: Counter[date] = Counter()
    seen: set[str] = set()
    for raw in materialized:
        if len(raw) < 3:
            raise ValueError(f"{index_code} 成分字段不足: {raw!r}")
        stock_code, exchange = _normalize_exchange_code(raw[1])
        if stock_code is None:
            raise ValueError(f"{index_code} 成分代码非法: {raw[1]!r}")
        if stock_code in seen:
            raise ConstituentCountError(f"{index_code} {as_of.isoformat()} 成分代码重复: {stock_code}")
        seen.add(stock_code)
        update_date = _to_date(raw[0])
        if update_date is None:
            update_date = as_of
        update_counts[update_date] += 1
        members.append(
            {
                "stock_code": stock_code,
                "exchange": exchange,
                "name": (str(raw[2]).strip() if raw[2] is not None else None),
                "update_date": update_date,
            }
        )
    # updateDate 众数（并列取最早）作为该快照的厂商更新标记日（近似边界，非官方生效日）。
    update_date = min(update_counts, key=lambda d: (-update_counts[d], d))
    members.sort(key=lambda member: member["stock_code"])
    return {
        "index_code": index_code,
        "as_of_date": as_of,
        "update_date": update_date,
        "expected_count": expected,
        "members": members,
    }


# ─── 相邻快照 → 换样事件 / in-out 区间 ──────────────────────────────


def _validate_snapshots(snapshots: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(snapshots, key=lambda snap: snap["as_of_date"])
    if not ordered:
        return []
    index_code = ordered[0]["index_code"]
    seen_as_of: set[date] = set()
    prev_eff: date | None = None
    for snap in ordered:
        if snap["index_code"] != index_code:
            raise ValueError(f"快照指数不一致: {ordered[0]['index_code']} vs {snap['index_code']}")
        as_of = snap["as_of_date"]
        if as_of in seen_as_of:
            raise ValueError(f"快照日期重复: {as_of.isoformat()}")
        seen_as_of.add(as_of)
        expected = snap.get("expected_count")
        if expected is not None and len(snap["members"]) != expected:
            raise ConstituentCountError(
                f"{index_code} {as_of.isoformat()} 快照成员 {len(snap['members'])} != 期望 {expected}"
            )
        eff = snap["update_date"]
        if prev_eff is not None and eff < prev_eff:
            raise MembershipTimelineError(
                f"{index_code} 更新标记日倒退: {prev_eff.isoformat()} → {eff.isoformat()} (as_of {as_of.isoformat()})"
            )
        prev_eff = eff
    return ordered


def membership_change_events(snapshots: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """相邻快照差集 → 换样事件（add/remove，变化边界=当前快照 update_date 近似值）。

    首快照只建立基线，不产生事件（其入池日不可由本数据证明）。
    """
    ordered = _validate_snapshots(snapshots)
    events: list[dict[str, Any]] = []
    for prev, curr in zip(ordered, ordered[1:], strict=False):
        prev_members = {m["stock_code"]: m for m in prev["members"]}
        curr_members = {m["stock_code"]: m for m in curr["members"]}
        change_date = curr["update_date"]
        for code in sorted(set(curr_members) - set(prev_members)):
            events.append(
                {
                    "index_code": curr["index_code"],
                    "stock_code": code,
                    "event_type": "add",
                    "change_date": change_date,
                    "name": curr_members[code]["name"],
                    "prev_as_of_date": prev["as_of_date"],
                    "curr_as_of_date": curr["as_of_date"],
                }
            )
        for code in sorted(set(prev_members) - set(curr_members)):
            events.append(
                {
                    "index_code": curr["index_code"],
                    "stock_code": code,
                    "event_type": "remove",
                    "change_date": change_date,
                    "name": prev_members[code]["name"],
                    "prev_as_of_date": prev["as_of_date"],
                    "curr_as_of_date": curr["as_of_date"],
                }
            )
    events.sort(key=lambda row: (row["change_date"], row["event_type"], row["stock_code"]))
    return events


def membership_intervals(snapshots: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """相邻快照 → 每股在池区间（支持移除后再进入的多段）。"""
    ordered = _validate_snapshots(snapshots)
    intervals: list[dict[str, Any]] = []
    state: dict[str, dict[str, Any]] = {}
    prev_set: set[str] = set()
    for position, snap in enumerate(ordered):
        as_of = snap["as_of_date"]
        boundary = snap["update_date"]
        members = {m["stock_code"]: m for m in snap["members"]}
        current = set(members)
        if position == 0:
            for code in sorted(current):
                state[code] = {
                    "in_date": boundary,
                    "in_basis": "first_snapshot_lower_bound",
                    "first_seen_as_of": as_of,
                    "last_seen_as_of": as_of,
                    "snapshots_seen": 1,
                }
            prev_set = current
            continue
        added = current - prev_set
        removed = prev_set - current
        for code in sorted(added):
            state[code] = {
                "in_date": boundary,
                "in_basis": "observed_change_snapshot",
                "first_seen_as_of": as_of,
                "last_seen_as_of": as_of,
                "snapshots_seen": 1,
            }
        for code in sorted(removed):
            entry = state.pop(code)
            intervals.append(
                {
                    "index_code": snap["index_code"],
                    "stock_code": code,
                    "in_date": entry["in_date"],
                    "out_date": boundary,
                    "in_basis": entry["in_basis"],
                    "out_basis": "observed_removal",
                    "first_seen_as_of": entry["first_seen_as_of"],
                    "last_seen_as_of": entry["last_seen_as_of"],
                    "snapshots_seen": entry["snapshots_seen"],
                }
            )
        for code in current & prev_set:
            state[code]["last_seen_as_of"] = as_of
            state[code]["snapshots_seen"] += 1
        prev_set = current
    for code, entry in state.items():
        intervals.append(
            {
                "index_code": ordered[-1]["index_code"],
                "stock_code": code,
                "in_date": entry["in_date"],
                "out_date": None,
                "in_basis": entry["in_basis"],
                "out_basis": "open_at_last_snapshot",
                "first_seen_as_of": entry["first_seen_as_of"],
                "last_seen_as_of": entry["last_seen_as_of"],
                "snapshots_seen": entry["snapshots_seen"],
            }
        )
    intervals.sort(key=lambda row: (row["index_code"], row["in_date"], row["stock_code"], row["out_date"] or date.max))
    return intervals


def membership_summary(
    snapshots: Sequence[dict[str, Any]],
    intervals: Sequence[dict[str, Any]],
    events: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """成分 staging 摘要：覆盖日期、换样数、区间数、成分波动。"""
    ordered = _validate_snapshots(snapshots)
    if not ordered:
        return {"index_code": None, "snapshot_count": 0}
    counts = [len(snap["members"]) for snap in ordered]
    added = sum(1 for e in events if e["event_type"] == "add")
    removed = sum(1 for e in events if e["event_type"] == "remove")
    return {
        "index_code": ordered[0]["index_code"],
        "snapshot_count": len(ordered),
        "first_as_of_date": ordered[0]["as_of_date"].isoformat(),
        "last_as_of_date": ordered[-1]["as_of_date"].isoformat(),
        "first_update_date": ordered[0]["update_date"].isoformat(),
        "last_update_date": ordered[-1]["update_date"].isoformat(),
        "distinct_update_dates": len({snap["update_date"] for snap in ordered}),
        "boundary_semantics": "updateDate=baostock名单快照更新标记日(多为周一/查询日),非官方换样生效日; in/out_date为近似边界",
        "member_count_min": min(counts),
        "member_count_max": max(counts),
        "member_count_expected": ordered[0].get("expected_count"),
        "change_events_add": added,
        "change_events_remove": removed,
        "intervals_total": len(intervals),
        "intervals_open": sum(1 for row in intervals if row["out_date"] is None),
        "intervals_closed": sum(1 for row in intervals if row["out_date"] is not None),
        "stocks_ever_member": len({row["stock_code"] for row in intervals}),
    }


def membership_probe_plan_size(plan: Sequence[date]) -> dict[str, Any]:
    """探测日计划规模统计（供脚本 dry-run/摘要）。"""
    return {
        "probes": len(plan),
        "first": plan[0].isoformat() if plan else None,
        "last": plan[-1].isoformat() if plan else None,
    }
