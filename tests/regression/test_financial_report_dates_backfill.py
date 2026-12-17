"""`financial_report_dates` 2026Q3 公告日回填：纯函数 + 幂等写入 + PIT 联调。

背景（2026-12-17，reports/211 / task-6）
----------------------------------------
`financial_report_dates` 表停在 **2026-06-30**（369,648 行）；2026-09-30 三张
主表已有 **5,580** 只，但该表 0 行 → `point_in_time.latest_visible_period` 在
2026-11 之后仍退回 2026-06-30。`announcement_registry` 里已有 2026Q3 名期
定期报告公告，本文件钉死回填口径与幂等性：

1. 只认「第三季度报告 / 三季度报告 / 三季报」正期报告正文；摘要、更正、
   修订、英文、H股/港股公告/境外/同步披露、业绩、预约/预计、更新版等全排除；
2. `announcement_time` 是 **UTC**（CNINFO 的 `16:00:00+00:00` = 北京**次日** 00:00）；
   必须按北京时间归日，绝不能把 UTC 日期当公告日；
3. 同一股票多个候选：同日重复取 `announcement_id` 最小；不同日期 → ambiguous
   不自动回填；标题写他家公司全称（中国平安：平安银行…）→ 剔除；
4. 只回填三表齐全股票池；缺候选不补；不覆盖其它 source（csmar/eastmoney_f10）；
5. 默认 dry-run（脚本无 `--yes` 不写）；同 source 幂等 upsert；重跑 0 行。
"""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from app.core.financial_report_dates import (
    BACKFILL_SOURCE,
    PeriodReportSelection,
    apply_report_date_plan,
    backfill_financial_report_dates,
    beijing_announcement_date,
    classify_period_report_title,
    is_regular_period_report_title,
    plan_report_date_backfill,
    report_date_coverage,
    select_period_report_announcements,
    summarize_plan,
)
from app.core.point_in_time import latest_visible_period, was_visible
from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.sqlite_store import SQLiteStore

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import backfill_financial_report_dates as script  # noqa: E402

Q3 = date(2026, 9, 30)
Q3_TEXT = "CAST('2026-09-30' AS DATE)"


def _t(day: str) -> str:
    """CNINFO 的 UTC 16:00（= 北京次日 00:00）时间戳。"""
    return f"{day} 16:00:00+00:00"


def _seed_universe(duck: DuckDBStore, codes: list[str], report_date: str = "2026-09-30") -> None:
    with duck.transaction() as conn:
        for code in codes:
            conn.execute(
                "INSERT INTO income_statement (stock_code, report_date) VALUES (?, CAST(? AS DATE))",
                [code, report_date],
            )
            conn.execute(
                "INSERT INTO balance_sheet (stock_code, report_date) VALUES (?, CAST(? AS DATE))",
                [code, report_date],
            )
            conn.execute(
                "INSERT INTO cash_flow (stock_code, report_date) VALUES (?, CAST(? AS DATE))",
                [code, report_date],
            )


def _seed_registry(
    sqlite: SQLiteStore, rows: list[tuple[str, str, str, str]]
) -> None:
    with sqlite.transaction() as conn:
        conn.executemany(
            "INSERT INTO announcement_registry "
            "(announcement_id, stock_code, announcement_time, title) VALUES (?, ?, ?, ?)",
            rows,
        )


def _seed_org(duck: DuckDBStore, code: str, org_name: str, name: str = "") -> None:
    duck.write_query(
        """INSERT INTO company_profile
               (stock_code, name, org_name, source, fetch_time, raw_hash, confidence, batch_id)
           VALUES (?, ?, ?, 'fixture', now(), 'fixture', 'strict', 'fixture')""",
        [code, name or None, org_name],
    )


def _seed_frd(
    duck: DuckDBStore, code: str, announce_date: str, source: str, *, report_date: str = "2026-09-30"
) -> None:
    duck.write_query(
        """INSERT INTO financial_report_dates
               (stock_code, report_date, announce_date, source, fetch_time, batch_id)
           VALUES (?, CAST(? AS DATE), CAST(? AS DATE), ?, now(), 'fixture')""",
        [code, report_date, announce_date, source],
    )


# ─── 纯函数：北京时间归日 ──────────────────────────────────────────────────


def test_beijing_day_rollover_utc16_to_next_day() -> None:
    # 2026Q3 5,592 条候选全部是 16:00:00+00:00；UTC 日期是 10-09，北京是 10-10。
    assert beijing_announcement_date("2026-10-09 16:00:00+00:00") == date(2026, 10, 10)
    assert beijing_announcement_date("2026-10-09T16:00:00Z") == date(2026, 10, 10)
    assert beijing_announcement_date("2026-10-09T16:00:00+08:00") == date(2026, 10, 9)
    # 15:59:59Z 仍在北京当天；必须按自然日归日，不能按“加一天”。
    assert beijing_announcement_date("2026-10-09 15:59:59+00:00") == date(2026, 10, 9)
    # naive 值按列约定视为 UTC（列注释是 UTC datetime）；空/坏值 → None 不采用。
    assert beijing_announcement_date("2026-10-09 16:00:00") == date(2026, 10, 10)
    assert beijing_announcement_date("") is None
    assert beijing_announcement_date(None) is None
    assert beijing_announcement_date("not-a-time") is None


# ─── 纯函数：标题筛选 ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "title",
    [
        "2026年第三季度报告",
        "2026年三季度报告",
        "公司2026年第三季度报告",
        "陕西黑猫：2026年第三季度报告",
        "中国西电第三季度报告",  # 无年份，但 2026Q3 窗口内是正期报告
        "江阴海达橡塑股份有限公司2026年第三季度报告（1）",
        "公告2026-044（中国第一重型机械股份公司2026年第三季度报告）",
        "603031_安孚科技_2026年_三季度报告",
        "《2026年第三季度报告》",
        "日照港股份有限公司2026年第三季度报告",  # “港股”子串陷阱：必须保留
        "空港股份2026年第三季度报告",  # 同上
        "浙江出版传媒股份有限公司2026年第三季度报告",
    ],
)
def test_regular_q3_report_titles_are_accepted(title: str) -> None:
    assert is_regular_period_report_title(title, Q3) is True


@pytest.mark.parametrize(
    "title,reason",
    [
        ("2026年第三季度报告摘要", "excluded:摘要"),
        ("2026年第三季度报告（更正后）", "excluded:更正"),
        ("2026年第三季度报告（英文版）", "excluded:英文"),
        ("2026年第三季度报告（修订版）", "excluded:修订"),
        ("工商银行H股公告-2026年第三季度报告", "excluded:H股"),
        ("港股公告：2026年第三季度报告", "excluded:港股公告"),
        ("境内同步披露公告-2026年第三季度报告（H股）", "excluded:H股"),
        ("2026年半年度报告", "not_period_report"),
        ("2025年第三季度报告", "wrong_year"),
        ("2024年第三季度报告（更新后）", "excluded:更新后"),
        ("2026年第三季度报告业绩说明会", "excluded:业绩"),
        ("关于2026年第三季度报告预约披露的公告", "excluded:预约"),
        ("2026年第三季度利润分配预案的公告", "not_period_report"),
        ("", "empty_title"),
    ],
)
def test_noise_titles_are_excluded_with_reason(title: str, reason: str) -> None:
    ok, actual = classify_period_report_title(title, Q3)
    assert ok is False
    assert actual == reason


def test_half_year_title_is_not_annual_report() -> None:
    """「年度报告」是「半年度报告」的子串——年报季不能把半年报当成年报。"""
    assert is_regular_period_report_title("2026年年度报告", date(2026, 12, 31)) is True
    assert is_regular_period_report_title("2026年半年度报告", date(2026, 12, 31)) is False


# ─── 纯函数：事件挑选 ──────────────────────────────────────────────────────


def test_select_excludes_correction_and_handles_same_day_duplicates_and_ambiguity() -> None:
    rows = [
        {"announcement_id": "A1", "stock_code": "000001",
         "announcement_time": _t("2026-10-09"), "title": "2026年第三季度报告"},
        {"announcement_id": "A2", "stock_code": "000001",
         "announcement_time": _t("2026-10-12"), "title": "2026年第三季度报告（更正后）"},
        {"announcement_id": "D2", "stock_code": "000004",
         "announcement_time": _t("2026-10-29"), "title": "2026年第三季度报告"},
        {"announcement_id": "D1", "stock_code": "000004",
         "announcement_time": _t("2026-10-29"), "title": "2026年第三季度报告"},
        {"announcement_id": "C1", "stock_code": "000003",
         "announcement_time": _t("2026-10-20"), "title": "2026年第三季度报告"},
        {"announcement_id": "C2", "stock_code": "000003",
         "announcement_time": _t("2026-10-28"), "title": "2026年三季度报告"},
        {"announcement_id": "Z9", "stock_code": "000009",
         "announcement_time": "", "title": "2026年第三季度报告"},
    ]
    sel = select_period_report_announcements(rows, Q3)

    assert sel.chosen["000001"].announcement_id == "A1"
    assert sel.chosen["000001"].announce_date == date(2026, 10, 10)
    assert "000001" not in sel.ambiguous  # 更正的 10-12 已被排除，不构成多日期歧义
    assert sel.chosen["000004"].announcement_id == "D1"  # 同日两条取 min id
    assert sel.chosen["000004"].announce_date == date(2026, 10, 30)
    assert [c.announcement_id for c in sel.ambiguous["000003"]] == ["C1", "C2"]
    assert "000003" not in sel.chosen  # 多日期歧义 → 不自动选
    assert "000009" not in sel.chosen and "000009" not in sel.ambiguous
    assert sel.skipped_no_time == 1
    assert sel.excluded_by_token == {"更正": 1}
    assert sel.duplicate_same_date["000004"][0].announcement_id == "D1"


def test_select_drops_subsidiary_report_with_other_company_org_name() -> None:
    rows = [
        {"announcement_id": "P1", "stock_code": "601318",
         "announcement_time": _t("2026-10-23"),
         "title": "中国平安：平安银行股份有限公司2026年第三季度报告"},
        {"announcement_id": "P2", "stock_code": "601318",
         "announcement_time": _t("2026-10-28"), "title": "中国平安2026年第三季度报告"},
    ]
    orgs = {"601318": "中国平安保险(集团)股份有限公司", "000001": "平安银行股份有限公司"}
    sel = select_period_report_announcements(rows, Q3, company_org_names=orgs)

    assert [c.announcement_id for c in sel.dropped_other_company] == ["P1"]
    assert sel.chosen["601318"].announcement_id == "P2"
    assert sel.chosen["601318"].announce_date == date(2026, 10, 29)
    assert sel.ambiguous == {}


# ─── 计划：缺漏 / 歧义 / 池外 / 同日重复 ──────────────────────────────────


def test_plan_reports_missing_ambiguous_duplicates_and_outside_universe(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore
) -> None:
    _seed_universe(duckdb_store, ["000001", "000002", "000003", "000004", "000005"])
    _seed_registry(sqlite_store, [
        ("A1", "000001", _t("2026-10-09"), "2026年第三季度报告"),
        ("A2", "000001", _t("2026-10-12"), "2026年第三季度报告（更正后）"),
        ("B1", "000002", _t("2026-10-20"), "2026年第三季度报告摘要"),
        ("B2", "000002", _t("2026-10-21"), "2026年第三季度报告（英文版）"),
        ("B3", "000002", _t("2026-10-22"), "2026年半年度报告"),
        ("C1", "000003", _t("2026-10-20"), "2026年第三季度报告"),
        ("C2", "000003", _t("2026-10-28"), "2026年三季度报告"),
        ("D2", "000004", _t("2026-10-29"), "2026年第三季度报告"),
        ("D1", "000004", _t("2026-10-29"), "2026年第三季度报告"),
        ("E1", "000005", "", "2026年第三季度报告"),
        ("X1", "200001", _t("2026-10-20"), "2026年三季度报告"),
    ])

    plan = plan_report_date_backfill(duckdb_store, sqlite_store, Q3)
    by_code = {write.stock_code: write for write in plan.writes}

    assert plan.universe_size == 5
    assert set(by_code) == {"000001", "000004"}
    assert by_code["000001"].announcement_id == "A1"
    assert by_code["000001"].announce_date == date(2026, 10, 10)
    assert by_code["000004"].announcement_id == "D1"
    assert by_code["000004"].announce_date == date(2026, 10, 30)
    assert plan.missing == ["000002", "000005"]
    assert list(plan.ambiguous) == ["000003"]
    assert [c.announcement_id for c in plan.ambiguous["000003"]] == ["C1", "C2"]
    assert plan.outside_universe == ["200001"]
    assert plan.selection.excluded_by_token == {"摘要": 1, "更正": 1, "英文": 1}
    assert plan.selection.skipped_no_time == 1
    assert set(plan.selection.duplicate_same_date) == {"000004"}

    summary = summarize_plan(plan)
    assert summary["universe_size"] == 5
    assert summary["matched_in_universe"] == 2
    assert summary["to_insert"] == 2
    assert summary["to_update"] == 0
    assert summary["missing"] == ["000002", "000005"]
    assert summary["ambiguous"]["000003"][0]["announcement_id"] == "C1"
    assert summary["outside_universe"] == ["200001"]


def test_plan_requires_quarter_end(duckdb_store: DuckDBStore, sqlite_store: SQLiteStore) -> None:
    with pytest.raises(ValueError):
        plan_report_date_backfill(duckdb_store, sqlite_store, date(2026, 9, 29))


# ─── 公司全称过滤（含全角括号归一）────────────────────────────────────────


def test_company_name_guard_uses_org_name_and_normalizes_parentheses(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore
) -> None:
    _seed_universe(duckdb_store, ["601318", "601992", "600001"])
    _seed_org(duckdb_store, "601318", "中国平安保险(集团)股份有限公司", "中国平安")
    _seed_org(duckdb_store, "601992", "北京金隅集团股份有限公司", "金隅集团")
    # 生产库 org_name 是半角括号、标题是全角括号 → 必须归一后比较，不能误杀。
    _seed_org(duckdb_store, "600001", "五矿新能源材料(湖南)股份有限公司", "五矿新能")
    _seed_registry(sqlite_store, [
        ("P1", "601318", _t("2026-10-23"),
         "中国平安：平安银行股份有限公司2026年第三季度报告"),
        ("P2", "601318", _t("2026-10-28"), "中国平安2026年第三季度报告"),
        ("J1", "601992", _t("2026-10-30"),
         "金隅冀东水泥集团股份有限公司2026年第三季度报告"),
        ("J2", "601992", _t("2026-10-30"), "北京金隅集团股份有限公司2026年第三季度报告"),
        ("W1", "600001", _t("2026-10-28"),
         "五矿新能源材料（湖南）股份有限公司2026年第三季度报告"),
    ])

    plan = plan_report_date_backfill(duckdb_store, sqlite_store, Q3)
    by_code = {write.stock_code: write for write in plan.writes}

    assert by_code["601318"].announcement_id == "P2"
    assert by_code["601318"].announce_date == date(2026, 10, 29)
    assert by_code["601992"].announcement_id == "J2"
    assert by_code["601992"].announce_date == date(2026, 10, 31)
    assert by_code["600001"].announcement_id == "W1"
    assert {c.announcement_id for c in plan.selection.dropped_other_company} == {"P1", "J1"}
    assert plan.ambiguous == {}
    assert plan.missing == []


# ─── 写入：幂等 + PIT 联调 ────────────────────────────────────────────────


def test_apply_is_idempotent_and_makes_2026q3_visible(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore
) -> None:
    _seed_universe(duckdb_store, ["000001", "000004"])
    _seed_registry(sqlite_store, [
        ("A1", "000001", _t("2026-10-09"), "2026年第三季度报告"),
        ("A2", "000001", _t("2026-10-12"), "2026年第三季度报告（更正后）"),
        ("D1", "000004", _t("2026-10-29"), "2026年第三季度报告"),
    ])

    # 回填前：三表有 2026-09-30，但 PIT 看不到该期（无 financial_report_dates 行）。
    assert latest_visible_period(duckdb_store, "000001", date(2026, 10, 30)) is None

    plan = plan_report_date_backfill(duckdb_store, sqlite_store, Q3)
    assert len(plan.writes) == 2
    applied = apply_report_date_plan(
        duckdb_store,
        plan,
        fetch_time=datetime(2026, 12, 17, 12, 0, tzinfo=UTC),
        batch_id="test-batch",
    )
    assert applied == {
        "written": 2,
        "inserted": 2,
        "updated": 0,
        "batch_id": "test-batch",
        "fetch_time": "2026-12-17T12:00:00+00:00",
        "source": BACKFILL_SOURCE,
    }
    rows = duckdb_store.read_query(
        "SELECT stock_code, announce_date, source, batch_id FROM financial_report_dates "
        f"WHERE report_date = {Q3_TEXT} ORDER BY stock_code"
    )
    assert [(r["stock_code"], str(r["announce_date"]), r["source"], r["batch_id"]) for r in rows] == [
        ("000001", "2026-10-10", BACKFILL_SOURCE, "test-batch"),
        ("000004", "2026-10-30", BACKFILL_SOURCE, "test-batch"),
    ]

    # 同一计划重放：upsert 不增行（主键 stock_code, report_date, source）。
    assert apply_report_date_plan(duckdb_store, plan)["written"] == 2
    count = duckdb_store.read_query(
        f"SELECT COUNT(*) AS n FROM financial_report_dates WHERE report_date = {Q3_TEXT}"
    )[0]["n"]
    assert count == 2

    # 重规划：全进 already_covered，writes=0（幂等第二判据）。
    replan = plan_report_date_backfill(duckdb_store, sqlite_store, Q3)
    assert replan.writes == []
    assert {row["stock_code"] for row in replan.already_covered} == {"000001", "000004"}
    assert replan.conflicts == []

    # PIT 联调：2026-10-09 看不到，2026-10-10 当天可见。
    assert was_visible(duckdb_store, "000001", Q3, date(2026, 10, 9)) is False
    assert was_visible(duckdb_store, "000001", Q3, date(2026, 10, 10)) is True
    visible = latest_visible_period(duckdb_store, "000001", date(2026, 10, 10))
    assert visible is not None
    assert visible.report_date == Q3
    assert visible.announce_date == date(2026, 10, 10)
    assert latest_visible_period(duckdb_store, "000004", date(2026, 10, 29)) is None
    assert latest_visible_period(duckdb_store, "000004", date(2026, 10, 30)) is not None


def test_existing_rows_are_respected_and_conflicts_are_not_overwritten(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore
) -> None:
    _seed_universe(duckdb_store, ["000010", "000011", "000012", "000013"])
    for code in ["000010", "000011", "000012", "000013"]:
        _seed_registry(sqlite_store, [
            (f"{code}-A", code, _t("2026-10-19"), "2026年第三季度报告"),
        ])
    # 000010：别的 source 同日 → already_covered（不重复写）
    _seed_frd(duckdb_store, "000010", "2026-10-20", "eastmoney_f10")
    # 000011：别的 source 不同日期 → conflict（不覆盖）
    _seed_frd(duckdb_store, "000011", "2026-10-25", "eastmoney_f10")
    # 000013：同一（本）source 旧日期更晚 → update 为更早的 10-20
    _seed_frd(duckdb_store, "000013", "2026-10-25", BACKFILL_SOURCE)

    plan = plan_report_date_backfill(duckdb_store, sqlite_store, Q3)
    actions = {write.stock_code: write.action for write in plan.writes}
    assert actions == {"000012": "insert", "000013": "update"}
    assert [c["stock_code"] for c in plan.already_covered] == ["000010"]
    assert [c["stock_code"] for c in plan.conflicts] == ["000011"]

    apply_report_date_plan(duckdb_store, plan, batch_id="fix-test")
    rows = {
        r["stock_code"]: (str(r["announce_date"]), r["source"])
        for r in duckdb_store.read_query(
            "SELECT stock_code, announce_date, source FROM financial_report_dates "
            f"WHERE report_date = {Q3_TEXT}"
        )
    }
    assert rows["000010"] == ("2026-10-20", "eastmoney_f10")
    assert rows["000011"] == ("2026-10-25", "eastmoney_f10")
    assert rows["000012"] == ("2026-10-20", BACKFILL_SOURCE)
    assert rows["000013"] == ("2026-10-20", BACKFILL_SOURCE)


# ─── 高层 API（dry-run / apply / 读数）与 CLI 默认 dry-run ─────────────────


def test_high_level_api_dry_run_then_apply(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore
) -> None:
    _seed_universe(duckdb_store, ["000001"])
    _seed_registry(sqlite_store, [
        ("A1", "000001", _t("2026-10-09"), "2026年第三季度报告"),
    ])

    dry = backfill_financial_report_dates(duckdb_store, sqlite_store, Q3, apply=False)
    assert dry["apply"] is False
    assert "applied" not in dry
    assert dry["coverage_before"]["total_rows"] == 0
    assert dry["coverage_after"]["total_rows"] == 0  # dry-run 绝不写库
    assert dry["plan"]["to_insert"] == 1

    live = backfill_financial_report_dates(
        duckdb_store,
        sqlite_store,
        Q3,
        apply=True,
        fetch_time=datetime(2026, 12, 17, 12, 0, tzinfo=UTC),
        batch_id="api-test",
    )
    assert live["applied"]["written"] == 1
    assert live["coverage_after"]["total_rows"] == 1
    assert live["coverage_after"]["by_source"][0]["source"] == BACKFILL_SOURCE
    assert live["after_replan"]["writes"] == 0
    assert live["after_replan"]["already_covered"] == 1
    assert live["after_replan"]["missing"] == []
    assert live["after_replan"]["ambiguous"] == []

    coverage = report_date_coverage(duckdb_store, Q3)
    assert coverage["total_rows"] == 1
    assert coverage["by_source"][0]["stocks"] == 1


def test_cli_defaults_to_2026q3_dry_run() -> None:
    """脚本默认必须 dry-run：不传 --yes 时 args.yes=False；默认报告期 2026-09-30。"""
    args = script.build_parser().parse_args([])
    assert args.report_date == "2026-09-30"
    assert args.yes is False
    assert args.source == BACKFILL_SOURCE


def test_empty_selection_returns_typed_empty_result() -> None:
    sel = select_period_report_announcements([], Q3)
    assert sel == PeriodReportSelection(report_date=Q3)
