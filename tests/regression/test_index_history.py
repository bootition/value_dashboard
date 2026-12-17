"""基准指数日线 / 历史成分（baostock）纯函数回归（task-17，2026-12-17）。

覆盖：
1. `parse_index_kline_rows`：字段归一、升序、重复日/未知指数拒绝。
2. `parse_trade_dates` + `plan_membership_query_dates`：起始交易日 + 月月末 + 6/12 月
   10/20 日窗口，覆盖 2006-01-04..2026-12-14 形态。
3. `parse_constituent_snapshot`：300/500 行数校验、重复代码拒绝、updateDate 众数作生效日。
4. `membership_change_events` / `membership_intervals`：新增、移除、移除后再进入多段、
   首快照入池下界、末快照 open；生效日倒退拒绝。
5. `membership_summary`：覆盖/换样/区间计数。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.core import index_history as idx


def _member_rows(codes: list[str], update_date: str = "2024-06-17") -> list[list[str]]:
    return [[update_date, f"sh.{code}", f"股票{code}"] for code in codes]


def test_kline_parse_normalizes_and_validates() -> None:
    rows = [
        ["2024-01-04", "sh.000300", "3400.1", "3420.2", "3380.3", "3410.5", "1000", "2000000", "1.23"],
        ["2024-01-02", "sh.000300", "3350.0", "3370.0", "3340.0", "3360.0", "900", "1800000", "-0.50"],
    ]
    parsed = idx.parse_index_kline_rows(rows, index_code="000300")
    assert [row["trade_date"] for row in parsed] == [date(2024, 1, 2), date(2024, 1, 4)]
    assert parsed[0]["close"] == 3360.0
    assert parsed[0]["pct_chg"] == -0.5
    assert parsed[0]["open"] == 3350.0
    assert parsed[0]["baostock_code"] == "sh.000300"
    assert parsed[0]["source"] == "baostock"

    with pytest.raises(ValueError):
        idx.parse_index_kline_rows(rows + rows[:1], index_code="000300")  # 重复日
    with pytest.raises(ValueError):
        idx.parse_index_kline_rows(rows, index_code="999999")  # 未知指数
    with pytest.raises(ValueError):
        idx.parse_index_kline_rows([["2024-01-02", "sh.000300", "1", "2", "3", "", "1", "1", "0"]], index_code="000300")


def test_index_specs_match_observed_first_dates() -> None:
    assert idx.BENCHMARK_INDEX_SPECS["000300"].baostock_code == "sh.000300"
    assert idx.BENCHMARK_INDEX_SPECS["000300"].price_start_date == date(2005, 4, 1)
    assert idx.BENCHMARK_INDEX_SPECS["000905"].baostock_code == "sh.000905"
    assert idx.BENCHMARK_INDEX_SPECS["000905"].price_start_date == date(2007, 1, 15)
    assert idx.BENCHMARK_INDEX_SPECS["000852"].price_start_date == date(2014, 10, 8)
    assert idx.BENCHMARK_INDEX_SPECS["000016"].price_start_date == date(2004, 1, 2)
    assert idx.BENCHMARK_INDEX_SPECS["399006"].baostock_code == "sz.399006"
    assert idx.BENCHMARK_INDEX_SPECS["399006"].price_start_date == date(2010, 6, 1)
    assert idx.BENCHMARK_INDEX_SPECS["000300"].membership_start_date == date(2006, 1, 4)
    assert idx.BENCHMARK_INDEX_SPECS["000300"].membership_expected == 300
    assert idx.BENCHMARK_INDEX_SPECS["000905"].membership_start_date == date(2007, 1, 15)
    assert idx.BENCHMARK_INDEX_SPECS["000905"].membership_expected == 500
    assert idx.BENCHMARK_INDEX_SPECS["000852"].membership_expected is None


def test_parse_trade_dates_filters_flag() -> None:
    rows = [["2024-01-02", "1"], ["2024-01-03", "0"], ["2024-01-04", "1"], ["bad", "1"]]
    assert idx.parse_trade_dates(rows) == [date(2024, 1, 2), date(2024, 1, 4)]


def test_plan_membership_query_dates_month_end_and_rebalance_windows() -> None:
    # 2006-01-02..2006-03-31 的工作日近似（不剔节假日，仅测算法）
    days = []
    cursor = date(2006, 1, 2)
    while cursor <= date(2006, 12, 31):
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor += timedelta(days=1)
    plan = idx.plan_membership_query_dates(days, "2006-01-04", "2006-12-31")
    assert plan[0] == date(2006, 1, 4)  # 起始交易日
    assert plan[-1] == date(2006, 12, 29)  # 区间内最后一个交易日
    assert date(2006, 1, 31) in plan  # 月末
    assert date(2006, 6, 9) in plan  # 6 月 10 日截断前的最后交易日
    assert date(2006, 6, 20) in plan  # 6 月 20 日
    assert date(2006, 12, 8) in plan and date(2006, 12, 20) in plan
    assert date(2006, 3, 31) in plan  # 3 月只有月末一个探针
    assert plan == sorted(set(plan))
    assert len(plan) == 12 + 4 + 1  # 12 个月末 + 6/12 月各 2 个 10/20 日探针 + 起始日 2006-01-04
    with pytest.raises(ValueError):
        idx.plan_membership_query_dates(days, "2007-01-01", "2007-12-31")  # 无交易日


def test_parse_constituent_snapshot_validates_count_and_update_date() -> None:
    snap = idx.parse_constituent_snapshot(
        "000300", "2024-06-03", _member_rows(["600000", "000001"], "2024-06-03"), expected_count=2
    )
    assert snap["as_of_date"] == date(2024, 6, 3)
    assert snap["update_date"] == date(2024, 6, 3)
    assert snap["expected_count"] == 2
    assert [m["stock_code"] for m in snap["members"]] == ["000001", "600000"]
    exchanges = {m["stock_code"]: m["exchange"] for m in snap["members"]}
    # 输入 test helper 全为 sh. 前缀；真实数据会按 sh./sz. 归一
    assert exchanges["000001"] == "SH"
    assert snap["members"][0]["name"] == "股票000001"

    with pytest.raises(idx.ConstituentCountError):
        idx.parse_constituent_snapshot("000300", "2024-06-03", _member_rows(["600000"]), expected_count=2)
    with pytest.raises(idx.ConstituentCountError):
        idx.parse_constituent_snapshot(
            "000300", "2024-06-03", _member_rows(["600000", "600000"]), expected_count=2
        )


def test_parse_constituent_snapshot_mode_update_date() -> None:
    rows = [
        ["2024-06-17", "sh.600000", "A"],
        ["2024-06-17", "sz.000001", "B"],
        ["2024-06-03", "sz.000002", "C"],
    ]
    snap = idx.parse_constituent_snapshot("000300", "2024-06-20", rows, expected_count=3)
    assert snap["update_date"] == date(2024, 6, 17)  # 众数，不是最早/最晚


def _snapshot(
    *,
    index_code: str,
    as_of: str,
    update_date: str,
    codes: list[str],
) -> dict:
    return {
        "index_code": index_code,
        "as_of_date": date.fromisoformat(as_of),
        "update_date": date.fromisoformat(update_date),
        "expected_count": len(codes),
        "members": [
            {"stock_code": code, "exchange": "SH", "name": f"股票{code}", "update_date": date.fromisoformat(update_date)}
            for code in codes
        ],
    }


def test_membership_events_and_intervals_with_reentry() -> None:
    snapshots = [
        _snapshot(index_code="000300", as_of="2024-01-31", update_date="2024-01-02", codes=["000001", "000002"]),
        _snapshot(index_code="000300", as_of="2024-06-28", update_date="2024-06-17", codes=["000002", "000003"]),
        _snapshot(index_code="000300", as_of="2024-12-31", update_date="2024-12-16", codes=["000001", "000002", "000003"]),
    ]
    events = idx.membership_change_events(snapshots)
    assert [(e["event_type"], e["stock_code"], e["change_date"]) for e in events] == [
        ("add", "000003", date(2024, 6, 17)),
        ("remove", "000001", date(2024, 6, 17)),
        ("add", "000001", date(2024, 12, 16)),
    ]
    intervals = idx.membership_intervals(snapshots)
    by_stock: dict[str, list[dict]] = {}
    for row in intervals:
        by_stock.setdefault(row["stock_code"], []).append(row)
    # 000001 两段：首快照入池→2024-06-17 出；2024-12-16 再入→仍 open
    assert len(by_stock["000001"]) == 2
    first, second = by_stock["000001"]
    assert first["in_date"] == date(2024, 1, 2)
    assert first["in_basis"] == "first_snapshot_lower_bound"
    assert first["out_date"] == date(2024, 6, 17)
    assert first["out_basis"] == "observed_removal"
    assert first["snapshots_seen"] == 1
    assert second["in_date"] == date(2024, 12, 16)
    assert second["in_basis"] == "observed_change_snapshot"
    assert second["out_date"] is None
    assert second["out_basis"] == "open_at_last_snapshot"
    # 000002 全程在池；000003 2024-06-17 进、open
    assert len(by_stock["000002"]) == 1
    assert by_stock["000002"][0]["in_date"] == date(2024, 1, 2)
    assert by_stock["000002"][0]["out_date"] is None
    assert by_stock["000002"][0]["snapshots_seen"] == 3
    assert len(by_stock["000003"]) == 1
    assert by_stock["000003"][0]["in_date"] == date(2024, 6, 17)
    assert by_stock["000003"][0]["out_date"] is None

    summary = idx.membership_summary(snapshots, intervals, events)
    assert summary["snapshot_count"] == 3
    assert summary["first_as_of_date"] == "2024-01-31"
    assert summary["last_as_of_date"] == "2024-12-31"
    assert summary["first_update_date"] == "2024-01-02"
    assert summary["last_update_date"] == "2024-12-16"
    assert summary["change_events_add"] == 2
    assert summary["change_events_remove"] == 1
    assert summary["intervals_total"] == 4
    assert summary["intervals_open"] == 3
    assert summary["intervals_closed"] == 1
    assert summary["stocks_ever_member"] == 3


def test_membership_intervals_rejects_update_date_regression() -> None:
    snapshots = [
        _snapshot(index_code="000300", as_of="2024-01-31", update_date="2024-01-02", codes=["000001", "000002"]),
        _snapshot(index_code="000300", as_of="2024-06-28", update_date="2023-12-16", codes=["000002", "000003"]),
    ]
    with pytest.raises(idx.MembershipTimelineError):
        idx.membership_intervals(snapshots)
    with pytest.raises(idx.MembershipTimelineError):
        idx.membership_change_events(snapshots)


def test_membership_rejects_duplicate_as_of_and_bad_row_count() -> None:
    base = _snapshot(index_code="000300", as_of="2024-01-31", update_date="2024-01-02", codes=["000001", "000002"])
    dup = _snapshot(index_code="000300", as_of="2024-01-31", update_date="2024-01-02", codes=["000001", "000002"])
    with pytest.raises(ValueError):
        idx.membership_intervals([base, dup])
    broken = dict(base, members=base["members"][:1], expected_count=2)
    with pytest.raises(idx.ConstituentCountError):
        idx.membership_intervals([broken])
