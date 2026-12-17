"""CSMAR 1990–2014 as-reported 年度面板 staging 的纯函数/样本回归测试。

覆盖：
* 字段映射（DTA 列号/标签/主库列）与 A 股/合并报表过滤；
* 12-31 原始行 → 当年 Annodt；01-01 比较行 → 所在年度（下一期）Annodt；保守下一交易日；
* IfCorrect/DeclareDate 只生成更正事件，不改变原始值 available_at；
* 主库对照分类 close_only/open_only_restated/both_equal/neither/main_missing、前视 flag；
* 000001 1999 三层（原始→2000 年报比较→2001 年报再调整）与 2000 两层；
* 000507 1994 quarantine；
* 若 `.planning/.../long-history-cn` 已有构建产物，额外校验实际 parquet/summary。
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest

from app.core.csmar_long_history import (
    CNINFO_2001_SUMMARY_ROWS,
    CNINFO_ANN_ID,
    FIELD_MAPPING,
    FIELD_ORDER,
    MAIN_COMPARISON,
    build_annodt_map,
    build_long_history,
    build_versions,
    check_known_samples,
    is_a_share_code,
    mapping_table,
    normalize_statement,
    summarize_long_history,
)

ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = ROOT / ".planning" / "2026-12-17-global-markets" / "long-history-cn"

# 测试用交易日历：包含样本涉及的公告日与下一交易日（排除周末/假期；只用于确定性断言）
TRADING_DATES = sorted({
    date(1995, 4, 25), date(1995, 4, 26),
    date(2000, 3, 31), date(2000, 4, 3),
    date(2000, 4, 19), date(2000, 4, 20),
    date(2001, 4, 13), date(2001, 4, 14), date(2001, 4, 16),
    date(2002, 4, 18), date(2002, 4, 19), date(2002, 4, 22),
    date(2007, 4, 27), date(2007, 4, 30),
    date(2008, 4, 30), date(2008, 5, 5),
})

BALANCE_COLUMNS = ["stkcd", "accper", "typrep", "ifcorrect", "declaredate",
                   "a001000000", "a002000000", "a003000000", "a003100000"]
INCOME_COLUMNS = ["stkcd", "accper", "typrep", "ifcorrect", "declaredate",
                  "b001100000", "b001101000", "b001300000", "b001000000",
                  "b002100000", "b002000000", "b002000101"]


def _balance(rows: list[dict]) -> pd.DataFrame:
    out = pd.DataFrame(rows, columns=BALANCE_COLUMNS)
    out["typrep"] = out["typrep"].fillna("A")
    out["ifcorrect"] = out["ifcorrect"].fillna(0)
    return out


def _income(rows: list[dict]) -> pd.DataFrame:
    out = pd.DataFrame(rows, columns=INCOME_COLUMNS)
    out["typrep"] = out["typrep"].fillna("A")
    out["ifcorrect"] = out["ifcorrect"].fillna(0)
    return out


def _far(rows: list[tuple[str, str, str]]) -> pd.DataFrame:
    return pd.DataFrame(rows, columns=["Stkcd", "Accper", "Annodt"])


def _fixture() -> dict:
    """000001 1999/2000/2001 + 000507 1994 的真实源值（取自实际 staging 核对）。"""
    balance = _balance([
        # 000001 1999 原始 / 2000 期初比较
        {"stkcd": "000001", "accper": "1999-12-31", "a001000000": 45868972050.0,
         "a002000000": 42968141344.0, "a003000000": 2900830706.0, "a003100000": 2900830706.0},
        {"stkcd": "000001", "accper": "2000-01-01", "a001000000": 43912394151.0,
         "a002000000": 42770790266.0, "a003000000": 1141603885.0, "a003100000": 1141603885.0},
        # 000001 2000 原始 / 2001 期初比较
        {"stkcd": "000001", "accper": "2000-12-31", "a001000000": 67227499769.0,
         "a002000000": 62488616114.0, "a003000000": 4738883655.0, "a003100000": 4738883655.0},
        {"stkcd": "000001", "accper": "2001-01-01", "a001000000": 66006167607.0,
         "a002000000": 62488616114.0, "a003000000": 3517551493.0, "a003100000": 3517551493.0},
        # 000001 2001 原始
        {"stkcd": "000001", "accper": "2001-12-31", "a001000000": 120126983351.0,
         "a002000000": 116499314559.0, "a003000000": 3627668792.0, "a003100000": 3627668792.0},
        # 000507 1994 原始（无 1995-01-01 比较行）；主库值完全不同 → neither/quarantine
        {"stkcd": "000507", "accper": "1994-12-31", "a001000000": 1337650590.64,
         "a002000000": 110676822.16, "a003000000": 1226973768.48, "a003100000": 1225558283.9},
        # 过滤样本：B 股、母公司报表、非年报日期
        {"stkcd": "900901", "accper": "1999-12-31", "a001000000": 1.0,
         "a002000000": 1.0, "a003000000": 1.0, "a003100000": 1.0},
        {"stkcd": "000001", "accper": "1999-12-31", "typrep": "B", "a001000000": 9.0,
         "a002000000": 9.0, "a003000000": 9.0, "a003100000": 9.0},
        {"stkcd": "000001", "accper": "1999-06-30", "a001000000": 8.0,
         "a002000000": 8.0, "a003000000": 8.0, "a003100000": 8.0},
    ])
    income = _income([
        {"stkcd": "000001", "accper": "1999-12-31", "b001100000": 1471220690.0,
         "b001300000": 606373989.0, "b001000000": 605184420.0, "b002100000": 49993328.0,
         "b002000000": 555191092.0, "b002000101": 555191092.0},
        {"stkcd": "000001", "accper": "2000-01-01", "b001100000": 1079657853.0,
         "b001300000": 273806872.0, "b001000000": 274708676.0, "b002100000": 51169466.0,
         "b002000000": 223539210.0, "b002000101": 223539210.0},
        {"stkcd": "000001", "accper": "2000-12-31", "b001100000": 1431286264.0,
         "b001300000": 553631449.0, "b001000000": 546768142.0, "b002100000": 40216357.0,
         "b002000000": 506551785.0, "b002000101": 506551785.0},
        {"stkcd": "000001", "accper": "2001-01-01", "b001100000": 1431286266.0,
         "b001300000": 510055227.0, "b001000000": 503191920.0, "b002100000": 40216357.0,
         "b002000000": 462975563.0, "b002000101": 462975563.0},
        {"stkcd": "000001", "accper": "2001-12-31", "b001100000": 2118441363.0,
         "b001300000": 561748514.0, "b001000000": 558955598.0, "b002100000": 156595170.0,
         "b002000000": 402360428.0, "b002000101": 402360428.0},
        {"stkcd": "000507", "accper": "1994-12-31", "b001100000": 158853039.0,
         "b001300000": 94610619.93, "b001000000": 94701708.38, "b002100000": 5897746.77,
         "b002000000": 92547729.99, "b002000101": 92564609.42},
    ])
    far = _far([
        ("000001", "1999-12-31", "2000-04-19"),
        ("000001", "2000-12-31", "2001-04-14"),
        ("000001", "2001-12-31", "2002-04-19"),
        ("000507", "1994-12-31", "1995-04-25"),
    ])
    return {"balance": balance, "income": income, "far": far}


def _main_fixture() -> tuple[dict[str, pd.DataFrame], pd.DataFrame]:
    balance = pd.DataFrame([
        # stock_code, report_date, total_assets, total_liabilities, total_equity, total_equity_parent
        ("000001", "1999-12-31", 43912394151.0, 42770790266.0, 1141603885.0, 1141603885.0),
        ("000001", "2000-12-31", 66006167607.0, 62488616114.0, 3517551493.0, 3517551493.0),
        ("000001", "2001-12-31", 120126983351.0, 116499314559.0, 3627668792.0, 3627668792.0),
        ("000507", "1994-12-31", 187852000.0, 150787000.0, 37065000.0, 37065000.0),
    ], columns=["stock_code", "report_date", "total_assets", "total_liabilities",
                "total_equity", "total_equity_parent"])
    income = pd.DataFrame([
        # 1999: 营业总收入/所得税取原始，营业利润/利润总额/净利润取 2000 年报重述比较数（字段级混合）
        ("000001", "1999-12-31", 1471220690.0, 1344088943.0, 273806872.0, 274708676.0,
         49993328.0, 223539210.0, 223539210.0),
        ("000001", "2000-12-31", 1431286264.0, 1812893483.0, 510055227.0, 503191920.0,
         40216357.0, 462975563.0, 462975563.0),
        ("000001", "2001-12-31", 2118441363.0, 3593941360.0, 561748514.0, 558955598.0,
         156595170.0, 402360428.0, 402360428.0),
        ("000507", "1994-12-31", 283154000.0, 280802000.0, float("nan"), float("nan"),
         float("nan"), 15160000.0, 15160000.0),
    ], columns=["stock_code", "report_date", "total_operating_revenue", "revenue",
                "operating_profit", "total_profit", "income_tax", "net_profit", "parent_net_profit"])
    metadata = pd.DataFrame([
        ("000001", "1999-12-31", "2000-04-19"),
        ("000001", "2000-12-31", "2001-04-14"),
        ("000001", "2001-12-31", "2002-04-19"),
        ("000507", "1994-12-31", "1995-04-25"),
    ], columns=["stock_code", "report_date", "declare_date"])
    return {"balance_sheet": balance, "income_statement": income}, metadata


def _run_fixture(cninfo_layers=None) -> dict:
    f = _fixture()
    main_tables, metadata = _main_fixture()
    raw = {"balance_sheet": f["balance"], "income_statement": f["income"]}
    return build_long_history(
        raw, f["far"], trading_dates=TRADING_DATES, main_tables=main_tables,
        main_metadata=metadata, cninfo_layers=cninfo_layers,
    )


def _cmp(comparison: pd.DataFrame, stock: str, statement: str, field: str, period_end: str) -> pd.Series:
    rows = comparison.loc[
        comparison["stock_code"].eq(stock) & comparison["statement"].eq(statement)
        & comparison["field_name"].eq(field) & comparison["period_end"].eq(period_end)
    ]
    assert len(rows) == 1, f"comparison 组应唯一: {stock}/{statement}/{field}/{period_end} -> {len(rows)}"
    return rows.iloc[0]


def _versions(result: dict, stock: str, statement: str, field: str, period_end: str) -> pd.DataFrame:
    key = result["comparison"].loc[
        result["comparison"]["stock_code"].eq(stock)
        & result["comparison"]["statement"].eq(statement)
        & result["comparison"]["field_name"].eq(field)
        & result["comparison"]["period_end"].eq(period_end),
        "version_group_key",
    ].iloc[0]
    return result["versions"].loc[result["versions"]["version_group_key"] == key].sort_values("version_order")


# ---------------------------------------------------------------------------
# 映射 / 过滤
# ---------------------------------------------------------------------------


def test_field_mapping_column_indices_and_main_links() -> None:
    assert FIELD_ORDER[0] == ("balance_sheet", "total_assets")
    assert FIELD_MAPPING["balance_sheet"]["total_assets"]["column"] == "A001000000"
    assert FIELD_MAPPING["balance_sheet"]["total_assets"]["column_index"] == 81
    assert FIELD_MAPPING["balance_sheet"]["total_liabilities"]["column_index"] == 135
    assert FIELD_MAPPING["balance_sheet"]["total_equity"]["column_index"] == 153
    assert FIELD_MAPPING["balance_sheet"]["total_equity_parent"]["column_index"] == 151
    assert FIELD_MAPPING["income_statement"]["total_operating_revenue"]["column_index"] == 7
    assert FIELD_MAPPING["income_statement"]["revenue"]["column_index"] == 8
    assert FIELD_MAPPING["income_statement"]["operating_profit"]["column_index"] == 57
    assert FIELD_MAPPING["income_statement"]["total_profit"]["column_index"] == 63
    assert FIELD_MAPPING["income_statement"]["income_tax"]["column_index"] == 64
    assert FIELD_MAPPING["income_statement"]["net_profit"]["column_index"] == 67
    assert FIELD_MAPPING["income_statement"]["parent_net_profit"]["column_index"] == 70
    assert FIELD_MAPPING["cash_flow"]["operating_cash_flow_net"]["column_index"] == 41
    assert FIELD_MAPPING["cash_flow"]["operating_cash_flow_net"]["main_column"] == "cf_from_operating"
    assert MAIN_COMPARISON["balance_sheet"]["total_assets"] == ("balance_sheet", "total_assets")
    table = mapping_table()
    assert len(table) == 12
    assert all(row["source_column_index"] > 0 and row["unit"] == "CNY" for row in table)


def test_a_share_prefix_and_filters() -> None:
    for code in ["000001", "001979", "002594", "300750", "600602", "688981"]:
        assert is_a_share_code(code), code
    for code in ["900901", "200002", "430047", "830799", "831010", "920001", "302132"]:
        assert not is_a_share_code(code), code

    f = _fixture()
    obs, stats = normalize_statement(
        "balance_sheet", f["balance"], {}, trading_dates=TRADING_DATES, source_file="FS_Combas.dta"
    )
    assert stats["typrep_not_a"] == 1
    assert stats["non_a_share"] == 1
    assert stats["non_annual_dates"] == 1
    assert set(obs["stock_code"]) == {"000001", "000507"}
    assert set(obs["typrep"]) == {"A"}
    assert not obs["period_end"].dt.strftime("%m-%d").isin(["06-30"]).any()
    assert not obs["stock_code"].isin(["900901"]).any()


# ---------------------------------------------------------------------------
# 日期 / 更正事件
# ---------------------------------------------------------------------------


def test_dates_conservative_next_trading_day_and_correction_events() -> None:
    raw = _balance([
        {"stkcd": "000922", "accper": "1999-12-31", "ifcorrect": 1,
         "declaredate": "2007-04-27,2008-05-01", "a001000000": 730974100.0,
         "a002000000": 1.0, "a003000000": 546778000.0, "a003100000": 546778000.0},
    ])
    far = _far([("000922", "1999-12-31", "2000-03-31")])
    obs, stats = normalize_statement(
        "balance_sheet", raw, build_annodt_map(far), trading_dates=TRADING_DATES,
    )
    row = obs.loc[obs["field_name"] == "total_assets"].iloc[0]
    # 2000-03-31 是周五 → 保守下一交易日 2000-04-03；DeclareDate 不能把可见时间提前/后移
    assert row["announcement_date"].date() == date(2000, 3, 31)
    assert row["available_at"].date() == date(2000, 4, 3)
    assert bool(row["if_correct"]) is True
    assert int(row["correction_date_count"]) == 2
    assert str(row["correction_date"].date()) == "2007-04-27"
    assert stats["multiple_correction_date_rows"] == 1

    versions = build_versions(obs, trading_dates=TRADING_DATES, cninfo_layers=[])
    v = versions.loc[versions["field_name"] == "total_assets"].sort_values("version_order")
    assert list(v["version_kind"]) == ["original", "correction_value_unknown", "correction_value_unknown"]
    assert v.iloc[0]["available_at"].date() == date(2000, 4, 3)
    assert v.iloc[1]["value_known"] == False  # noqa: E712
    assert v.iloc[1]["available_at"].date() == date(2007, 4, 30)
    assert v.iloc[2]["available_at"].date() == date(2008, 5, 5)
    assert all(pd.isna(v.iloc[1:]["value"]))
    assert all(v["pit_certified"] == False)  # noqa: E712


# ---------------------------------------------------------------------------
# 000001 三层 / 2000 两层 / 主库前视
# ---------------------------------------------------------------------------


def test_000001_1999_three_layers_and_2000_two_layers() -> None:
    result = _run_fixture()
    obs, comparison = result["observations"], result["comparison"]

    # 1999 总资产：原始 → 2000 年报比较(01-01) → 2001 年报再调整(CNINFO)
    v = _versions(result, "000001", "balance_sheet", "total_assets", "1999-12-31")
    assert list(v["version_kind"]) == ["original", "restatement_comparative", "restatement_cninfo"]
    assert list(v["value"]) == [45868972050.0, 43912394151.0, 42734638211.0]
    assert [str(x.date()) for x in v["announcement_date"]] == ["2000-04-19", "2001-04-14", "2002-04-19"]
    assert [str(x.date()) for x in v["available_at"]] == ["2000-04-20", "2001-04-16", "2002-04-22"]
    assert list(v["announcement_id"]) == ["", "", CNINFO_ANN_ID]
    assert v.iloc[2]["cninfo_verification"] == "cninfo_2001_summary_adjusted_layer"
    assert v.iloc[0]["cninfo_verification"] == "matches_cninfo_2001_summary_pre_adjust"

    # 1999 净利润同样三层（原始 555,191,092 → 2000 年比较 223,539,210 → 2001 年再调 105,149,665）
    vn = _versions(result, "000001", "income_statement", "net_profit", "1999-12-31")
    assert list(vn["value"]) == [555191092.0, 223539210.0, 105149665.0]
    assert list(vn["version_kind"]) == ["original", "restatement_comparative", "restatement_cninfo"]

    # 2000 总资产：原始 → 2001 年报调整（与 01-01 比较行同值；CNINFO 只核对不重复造层）
    v0 = _versions(result, "000001", "balance_sheet", "total_assets", "2000-12-31")
    assert list(v0["version_kind"]) == ["original", "restatement_comparative"]
    assert list(v0["value"]) == [67227499769.0, 66006167607.0]
    assert [str(x.date()) for x in v0["available_at"]] == ["2001-04-16", "2002-04-22"]
    assert v0.iloc[1]["announcement_id"] == CNINFO_ANN_ID
    assert v0.iloc[1]["cninfo_verification"] == "matches_cninfo_2001_summary_adjusted"

    v0n = _versions(result, "000001", "income_statement", "net_profit", "2000-12-31")
    assert list(v0n["value"]) == [506551785.0, 462975563.0]
    assert [str(x.date()) for x in v0n["available_at"]] == ["2001-04-16", "2002-04-22"]

    # 观察行：1999 原始 12-31 的 Annodt=2000-04-19；2000-01-01 比较行的包含报告=2000-12-31
    raw_o = obs.loc[
        obs["stock_code"].eq("000001") & obs["field_name"].eq("total_assets")
        & obs["period_end"].eq(pd.Timestamp("1999-12-31"))
    ].sort_values("source_accper")
    assert list(raw_o["source_accper"].dt.strftime("%Y-%m-%d")) == ["1999-12-31", "2000-01-01"]
    assert list(raw_o["containing_report_date"].dt.strftime("%Y-%m-%d")) == ["1999-12-31", "2000-12-31"]
    assert raw_o.iloc[0]["available_at"].date() == date(2000, 4, 20)
    assert raw_o.iloc[1]["available_at"].date() == date(2001, 4, 16)

    # 主库字段级混合：1999 总资产/权益/净利/营业利润/利润总额取 2000 年报比较 → 前视；
    # 营业总收入、所得税仍为原始值 → close_only 无前视；2000 所得税原/比较同值 → both_equal。
    for field in ["total_assets", "total_equity", "total_equity_parent"]:
        c = _cmp(comparison, "000001", "balance_sheet", field, "1999-12-31")
        assert c["main_compare_status"] == "open_only_restated", field
        assert bool(c["main_lookahead_flag"]) is True, field
        assert bool(c["quarantine_flag"]) is False, field
    for field in ["net_profit", "parent_net_profit", "operating_profit", "total_profit"]:
        c = _cmp(comparison, "000001", "income_statement", field, "1999-12-31")
        assert c["main_compare_status"] == "open_only_restated", field
        assert bool(c["main_lookahead_flag"]) is True, field
    c_rev = _cmp(comparison, "000001", "income_statement", "total_operating_revenue", "1999-12-31")
    assert c_rev["main_compare_status"] == "close_only"
    assert bool(c_rev["main_lookahead_flag"]) is False
    c_tax = _cmp(comparison, "000001", "income_statement", "income_tax", "1999-12-31")
    assert c_tax["main_compare_status"] == "close_only"
    assert bool(c_tax["main_lookahead_flag"]) is False

    c2000 = _cmp(comparison, "000001", "balance_sheet", "total_assets", "2000-12-31")
    assert c2000["main_compare_status"] == "open_only_restated"
    assert bool(c2000["main_lookahead_flag"]) is True
    assert str(c2000["main_declare_date"].date()) == "2001-04-14"
    c2000tax = _cmp(comparison, "000001", "income_statement", "income_tax", "2000-12-31")
    assert c2000tax["main_compare_status"] == "both_equal"
    assert bool(c2000tax["main_lookahead_flag"]) is False
    c2000rev = _cmp(comparison, "000001", "income_statement", "total_operating_revenue", "2000-12-31")
    assert c2000rev["main_compare_status"] == "close_only"  # 1431286264 vs 1431286266（差 2 元）

    checks = check_known_samples(result)
    s = checks["000001_1999_total_assets"]
    assert s["max_version_count"] == 3 and s["main_lookahead_flag"] is True
    assert s["original_available_at"] == "2000-04-20" and s["comparative_available_at"] == "2001-04-16"
    assert checks["000001_2000_total_assets"]["max_version_count"] == 2
    assert checks["000001_1999_net_profit"]["versions"][2]["value"] == 105149665.0
    summary = summarize_long_history(result)
    assert summary["versions"]["by_kind"]["restatement_cninfo"] == 3
    assert summary["main_comparison"]["field_status_counts"]["balance_sheet.total_assets"]["open_only_restated"] == 2
    assert summary["main_comparison"]["field_status_counts"]["balance_sheet.total_assets"]["neither"] == 1


# ---------------------------------------------------------------------------
# 000507 quarantine
# ---------------------------------------------------------------------------


def test_000507_1994_quarantine_and_single_original_layer() -> None:
    result = _run_fixture(cninfo_layers=[])
    comparison = result["comparison"]
    c = _cmp(comparison, "000507", "balance_sheet", "total_assets", "1994-12-31")
    assert c["main_compare_status"] == "neither"
    assert bool(c["quarantine_flag"]) is True
    assert bool(c["main_lookahead_flag"]) is False
    assert float(c["original_value"]) == 1337650590.64
    assert float(c["main_value"]) == 187852000.0
    assert pd.isna(c["comparative_open_value"])

    v = _versions(result, "000507", "balance_sheet", "total_assets", "1994-12-31")
    assert list(v["version_kind"]) == ["original"]  # 没有 01-01 比较行，不臆造重述层
    assert v.iloc[0]["value"] == 1337650590.64
    assert str(v.iloc[0]["available_at"].date()) == "1995-04-26"

    cn = _cmp(comparison, "000507", "income_statement", "net_profit", "1994-12-31")
    assert cn["main_compare_status"] == "neither"
    assert bool(cn["quarantine_flag"]) is True

    checks = check_known_samples(result)["000507_1994_total_assets"]
    assert checks["quarantine_flag"] is True and checks["main_compare_status"] == "neither"
    assert checks["original_available_at"] == "1995-04-26"
    assert summary_quarantine_count(result) >= 2


def summary_quarantine_count(result: dict) -> int:
    return int(result["comparison"]["quarantine_flag"].astype(bool).sum())


# ---------------------------------------------------------------------------
# 实际构建产物（有则校验；新克隆无 .planning 时跳过）
# ---------------------------------------------------------------------------


@pytest.mark.data_dependent
def test_actual_staging_artifacts_and_summary() -> None:
    summary_path = ARTIFACTS / "csmar_long_summary.json"
    obs_path = ARTIFACTS / "csmar_long_financial_observations.parquet"
    ver_path = ARTIFACTS / "csmar_long_financial_versions.parquet"
    cmp_path = ARTIFACTS / "csmar_long_main_comparison.parquet"
    if not all(p.exists() for p in [summary_path, obs_path, ver_path, cmp_path]):
        pytest.skip("staging artifacts 未构建（需先运行 scripts/prepare_csmar_long_history.py）")

    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    obs = pd.read_parquet(obs_path)
    versions = pd.read_parquet(ver_path)
    comparison = pd.read_parquet(cmp_path)

    assert summary["observations"]["rows"] == len(obs) == 686340
    assert summary["versions"]["rows"] == len(versions) == 743197
    assert summary["main_comparison"]["groups"] == len(comparison) == 375816
    assert summary["versions"]["by_kind"]["restatement_cninfo"] == 3
    assert summary["versions"]["by_kind"]["correction_value_unknown"] == 56854
    assert summary["observations"]["pit_certified_rows"] == 0
    assert summary["observations"]["timing_uncertified_rows"] == 1281
    assert summary["observations"]["timing_uncertified_stocks"] == 44
    assert summary["known_samples"]["000001_1999_total_assets"]["max_version_count"] == 3
    assert summary["known_samples"]["000001_2000_total_assets"]["max_version_count"] == 2
    assert summary["known_samples"]["000507_1994_total_assets"]["quarantine_flag"] is True

    # task-38 P0 回归：主库对照必须纳入所有年度 12-31 行（report_type NULL/annual/年报），
    # 不能退回 report_type='annual' 的 25,147 行假缺口口径。
    snap = summary["main_snapshot"]
    assert snap["balance_sheet_rows"] == 45030
    assert snap["balance_sheet_report_type_counts"] == {"annual": 25147, "<NULL>": 19314, "年报": 569}
    assert snap["income_statement_rows"] == 45060
    assert snap["income_statement_report_type_counts"] == {"annual": 25157, "<NULL>": 19334, "年报": 569}
    assert snap["cash_flow_rows"] == 39789
    assert snap["cash_flow_report_type_counts"] == {"annual": 23423, "<NULL>": 15801, "年报": 565}
    mc = summary["main_comparison"]
    assert mc["status_counts"] == {
        "both_equal": 236520, "close_only": 58553, "main_missing": 3051,
        "neither": 17281, "open_only_restated": 60411,
    }
    assert mc["lookahead_groups"] == 36534
    assert mc["lookahead_stock_year_count"] == 5090
    assert mc["quarantine_groups"] == 17281
    assert mc["quarantine_stock_year_count"] == 9294
    assert mc["lookahead_stock_year_count_by_statement"] == {
        "balance_sheet": 4377, "income_statement": 3957, "cash_flow": 1581,
    }
    assert mc["quarantine_stock_year_count_by_statement"] == {
        "balance_sheet": 333, "income_statement": 9229, "cash_flow": 67,
    }
    assert mc["main_missing_original_stock_year_count"] == 233
    assert mc["main_missing_comparative_only_stock_year_count"] == 331
    assert mc["main_missing_original_field_counts"] == {
        "balance_sheet.total_assets": 1, "balance_sheet.total_equity": 1,
        "balance_sheet.total_equity_parent": 87, "balance_sheet.total_liabilities": 1,
        "income_statement.income_tax": 233, "income_statement.total_operating_revenue": 155,
    }
    assert mc["main_row_absence"]["balance_sheet"]["absent_from_main"] == 0
    assert mc["main_row_absence"]["balance_sheet"]["matched"] == 29702
    assert mc["main_row_absence"]["income_statement"]["absent_from_main"] == 0
    assert mc["main_row_absence"]["cash_flow"]["absent_from_main"] == 0
    assert mc["field_status_counts"]["balance_sheet.total_assets"] == {
        "both_equal": 20269, "close_only": 5504, "main_missing": 209,
        "neither": 174, "open_only_restated": 5535,
    }
    assert mc["open_only_restated_without_main_declare_groups"] == 17401
    assert mc["main_declare_missing_groups"] == 20805
    assert mc["main_declare_before_original_groups"] == 372
    # 旧错误数字：main_missing 8,982只年/主库缺6,888/前视3,555只年 不得再出现
    assert mc["main_missing_stock_year_count"] == 564
    flags = pd.read_csv(ARTIFACTS / "csmar_long_main_flags.csv", dtype={"stock_code": str})
    assert len(flags) == 12628
    assert int(flags["lookahead"].sum()) == 5090
    assert int(flags["quarantine"].sum()) == 9294

    # 直接从 parquet 复核 000001 1999 三层与 000507 quarantine
    key = comparison.loc[
        comparison["stock_code"].eq("000001") & comparison["field_name"].eq("total_assets")
        & comparison["period_end"].eq("1999-12-31"), "version_group_key"
    ].iloc[0]
    v = versions.loc[versions["version_group_key"] == key].sort_values("version_order")
    assert list(v["version_kind"]) == ["original", "restatement_comparative", "restatement_cninfo"]
    assert list(v["available_at"].dt.strftime("%Y-%m-%d")) == ["2000-04-20", "2001-04-16", "2002-04-22"]
    key507 = comparison.loc[
        comparison["stock_code"].eq("000507") & comparison["field_name"].eq("total_assets")
        & comparison["period_end"].eq("1994-12-31"), "version_group_key"
    ].iloc[0]
    row507 = comparison.loc[comparison["version_group_key"] == key507].iloc[0]
    assert row507["main_compare_status"] == "neither" and bool(row507["quarantine_flag"]) is True

    # 字段级映射/日期口径在真实产物中保持
    assert obs.loc[obs["row_kind"] == "original_period_end", "available_at"].notna().mean() > 0.99
    assert obs.loc[obs["if_correct"].astype(bool), "correction_date"].notna().all()
    assert (obs["typrep"] == "A").all()
    assert not obs["stock_code"].str[:3].isin(["900", "200"]).any()
    assert obs.loc[obs["stock_code"].eq("000001") & obs["period_end"].eq(pd.Timestamp("1999-12-31"))
               & obs["field_name"].eq("total_assets"), "source_column_index"].eq(81).all()
    assert CNINFO_2001_SUMMARY_ROWS[0]["adjusted_value"] == 42734638211.0
