"""行业协会口径（Indcd1）观测纯函数与 staging 导入回归（task-17，2026-12-17）。

覆盖：
1. `parse_csmar_indcd1_rows`：只留 Typrep=A / Indcd1 非空；独立 taxonomy；L1 门类名；
   `available_at` 用法定披露截止日（不把报告期当公告日）；2023Q2 起 `in_new_scope`。
2. `mapping_audit`：同码 / 同门类异码 / 跨门类异码 / 同名异名 / 双向多映射。
3. `parse_baostock_industry_rows` / `reconcile_snapshot_against_csmar`：continuation 轴
   的归一与 2025Q1 对账状态。
4. staging Parquet 读回 + 通用 DuckDB upsert 幂等（仅内存库，不碰正式库）。
"""

from __future__ import annotations

from datetime import date

import duckdb
import pandas as pd
import pytest

from app.core import industry_observations as io


def test_availability_at_uses_statutory_deadlines() -> None:
    assert io.availability_at(date(2024, 3, 31)) == date(2024, 4, 30)
    assert io.availability_at(date(2024, 6, 30)) == date(2024, 8, 31)
    assert io.availability_at(date(2024, 9, 30)) == date(2024, 10, 31)
    assert io.availability_at(date(2024, 12, 31)) == date(2025, 4, 30)
    with pytest.raises(ValueError):
        io.availability_at(date(2024, 5, 31))


def test_parse_csmar_indcd1_rows_filters_and_taxonomy() -> None:
    frame = pd.DataFrame(
        {
            "Stkcd": ["000001", "000002", "600519", "000003", "000004"],
            "Accper": ["2023-03-31", "2023-06-30", "2024-03-31", "2024-06-30", "2023-12-31"],
            "Typrep": ["A", "A", "A", "B", "A"],
            "Source": ["0.0", "0.0", "1.0", "0.0", "0.0"],
            "Indcd": ["J66", None, "C15", "C39", "C39"],
            "Indnme": ["货币金融服务", None, "酒、饮料和精制茶制造业", "计算机", "计算机"],
            "Indcd1": ["J66", "K70", "C15", "C39", None],
            "Indnme1": ["货币金融服务", "房地产业", "酒、饮料和精制茶制造业", "计算机", None],
        }
    )
    counters: dict[str, int] = {}
    rows = io.parse_csmar_indcd1_rows(frame, counters)
    # 000003 非合并报表、000004 协会码为空 → 跳过；其余 3 行
    assert [r["stock_code"] for r in rows] == ["000001", "000002", "600519"]
    assert counters["skipped_non_consolidated"] == 1
    assert counters["skipped_empty_indcd1"] == 1
    assert counters["rows_emitted"] == 3

    first, second, third = rows
    assert first["taxonomy"] == io.TAXONOMY_CAPCO_ASSOCIATION
    assert first["taxonomy_version"] == io.CAPCO_TAXONOMY_VERSION
    assert first["level2_code"] == "J66"
    assert first["level1_code"] == "J"
    assert first["level1_name"] == "金融业"
    assert first["legacy_indcd"] == "J66"
    assert first["legacy_same_code"] is True
    assert first["in_new_scope"] is False  # 2023-03-31 仍属旧口径交界

    # 2023-06-30 起进入协会新口径；悬空 legacy 不伪造
    assert second["report_date"] == date(2023, 6, 30)
    assert second["legacy_indcd"] is None
    assert second["legacy_same_code"] is None
    assert second["in_new_scope"] is True
    assert second["available_at"] == date(2023, 8, 31)
    assert second["availability_basis"] == "statutory_report_deadline"
    assert second["disclosure_source"] == "periodic_report"

    # 年报 → 次年 4 月 30 日才可知；IPO 来源单独保留
    assert third["report_date"] == date(2024, 3, 31)
    assert third["available_at"] == date(2024, 4, 30)
    assert third["disclosure_source"] == "ipo_announcement"
    assert third["in_new_scope"] is True


def test_mapping_audit_counts_and_multi_mapping() -> None:
    frame = pd.DataFrame(
        {
            "Stkcd": ["000001", "000001", "000002", "000003", "000004", "000005", "000006", "000007"],
            "Accper": ["2020-12-31"] * 8,
            "Typrep": ["A"] * 8,
            "Source": ["0.0"] * 8,
            "Indcd": ["J66", "J66", "S90", "C37", "C35", "C39", "C35", "C36"],
            "Indnme": ["货币金融服务", "货币金融服务", "综合", "铁路船舶", "其他", "计算机", "其他", "电子"],
            "Indcd1": ["J66", "J66", "S91", "H61", "C37", "I65", "C38", "C37"],
            "Indnme1": ["货币金融服务", "货币金融服务", "综合", "住宿业", "铁路船舶", "软件", "专用设备", "铁路船舶"],
        }
    )
    rows = io.parse_csmar_indcd1_rows(frame)
    pairs, summary = io.mapping_audit(rows)
    assert summary["overlap_rows"] == 8
    assert summary["equal_code_rows"] == 2
    assert summary["different_code_rows"] == 6
    assert summary["different_same_l1_letter_rows"] == 4  # S90→S91, C35→C37, C35→C38, C36→C37
    assert summary["different_different_l1_letter_rows"] == 2  # C37→H61, C39→I65
    assert summary["different_same_name_rows"] == 1  # 仅 S90→S91（综合）
    assert summary["different_different_name_rows"] == 5
    assert summary["distinct_legacy_codes"] == 6
    assert summary["distinct_capco_codes"] == 6
    assert summary["mismatched_pair_groups"] == 6
    # 旧 C35 同时对 C37/C38；新 C37 同时来自旧 C35/C36
    assert summary["old_codes_mapping_to_multiple_new"] == {"C35": 2}
    assert summary["new_codes_mapping_to_multiple_old"] == {"C37": 2}
    by_pair = {(p["legacy_indcd"], p["capco_code"]): p for p in pairs}
    assert by_pair[("S90", "S91")]["same_l1_letter"] is True
    assert by_pair[("C37", "H61")]["same_l1_letter"] is False
    assert by_pair[("S90", "S91")]["same_name"] is True
    assert by_pair[("C35", "C37")]["same_name"] is False
    assert by_pair[("J66", "J66")]["rows"] == 2
    assert by_pair[("J66", "J66")]["stocks"] == 1


def test_parse_baostock_industry_rows_normalizes_and_skips_blank() -> None:
    rows = [
        ["2026-11-30", "sh.600000", "浦发银行", "J66货币金融服务", "证监会行业分类"],
        ["2026-11-30", "sz.000004", "*ST国华", "", "证监会行业分类"],
        ["2026-11-30", "sz.000005", "世纪星源", "N77生态保护和环境治理业", "证监会行业分类"],
        ["2026-11-30", "sh.600001", "邯郸钢铁", "????", "证监会行业分类"],
    ]
    counters: dict[str, int] = {}
    parsed = io.parse_baostock_industry_rows(rows, as_of_date="2026-12-01", counters=counters)
    assert [row["stock_code"] for row in parsed] == ["600000", "000005"]
    assert counters["skipped_empty_industry"] == 1
    assert counters["skipped_unparsed_industry"] == 1
    first = parsed[0]
    assert first["taxonomy"] == io.TAXONOMY_CSRC_CONTINUATION_BAOSTOCK
    assert first["level2_code"] == "J66"
    assert first["level2_name"] == "货币金融服务"
    assert first["level1_code"] == "J"
    assert first["level1_name"] == "金融业"
    assert first["update_date"] == date(2026, 11, 30)
    assert first["as_of_date"] == date(2026, 12, 1)
    assert first["available_at"] == date(2026, 12, 1)
    assert first["availability_basis"] == "vendor_snapshot_asof"
    assert first["classification"] == "证监会行业分类"


def test_reconcile_snapshot_statuses() -> None:
    cs = [
        {"stock_code": "000001", "taxonomy": io.TAXONOMY_CAPCO_ASSOCIATION, "level2_code": "J66", "level2_name": "货币金融服务"},
        {"stock_code": "000002", "taxonomy": io.TAXONOMY_CAPCO_ASSOCIATION, "level2_code": "K70", "level2_name": "房地产业"},
        {"stock_code": "000003", "taxonomy": io.TAXONOMY_CAPCO_ASSOCIATION, "level2_code": "C39", "level2_name": "计算机"},
        {"stock_code": "000004", "taxonomy": io.TAXONOMY_CAPCO_ASSOCIATION, "level2_code": "I65", "level2_name": "软件"},
    ]
    bs = [
        {"stock_code": "000001", "taxonomy": io.TAXONOMY_CSRC_CONTINUATION_BAOSTOCK, "level2_code": "J66", "level2_name": "货币金融服务", "industry_raw": "J66货币金融服务", "as_of_date": date(2026, 12, 1)},
        {"stock_code": "000002", "taxonomy": io.TAXONOMY_CSRC_CONTINUATION_BAOSTOCK, "level2_code": "K70", "level2_name": "房地产业", "industry_raw": "K70房地产业", "as_of_date": date(2026, 12, 1)},
        {"stock_code": "000003", "taxonomy": io.TAXONOMY_CSRC_CONTINUATION_BAOSTOCK, "level2_code": "I65", "level2_name": "软件", "industry_raw": "I65软件", "as_of_date": date(2026, 12, 1)},
        {"stock_code": "000005", "taxonomy": io.TAXONOMY_CSRC_CONTINUATION_BAOSTOCK, "level2_code": "C38", "level2_name": "专用设备", "industry_raw": "C38专用设备", "as_of_date": date(2026, 12, 1)},
    ]
    diffs, summary = io.reconcile_snapshot_against_csmar(bs, cs)
    by_code = {row["stock_code"]: row for row in diffs}
    assert by_code["000001"]["status"] == "same"
    assert by_code["000002"]["status"] == "same"
    assert by_code["000003"]["status"] == "diff"
    assert by_code["000003"]["csmar_code"] == "C39"
    assert by_code["000003"]["baostock_code"] == "I65"
    assert by_code["000004"]["status"] == "csmar_only"
    assert by_code["000005"]["status"] == "baostock_only"
    assert summary == {
        "baostock_rows": 4, "csmar_rows": 4, "overlap": 3,
        "same": 2, "diff": 1, "csmar_only": 1, "baostock_only": 1,
    }


def test_staging_frame_parquet_roundtrip_and_upsert_idempotent(tmp_path) -> None:
    frame = pd.DataFrame(
        {
            "Stkcd": ["000001", "000001"],
            "Accper": ["2023-06-30", "2023-09-30"],
            "Typrep": ["A", "A"],
            "Source": ["0.0", "0.0"],
            "Indcd": [None, None],
            "Indnme": [None, None],
            "Indcd1": ["J66", "J66"],
            "Indnme1": ["货币金融服务", "货币金融服务"],
        }
    )
    rows = io.parse_csmar_indcd1_rows(frame)
    df = io.observations_frame(rows)
    path = tmp_path / "industry_capco.parquet"
    df.to_parquet(path, index=False)
    loaded = io.read_observations(path)
    assert list(loaded.columns) == list(io.INDUSTRY_OBSERVATION_COLUMNS)
    assert len(loaded) == 2
    assert str(loaded["report_date"].dtype).startswith("datetime64")
    assert loaded["legacy_same_code"].isna().all()

    # 通用 upsert 只作用在内存库；重复导入不增行、字段不重复
    conn = duckdb.connect(":memory:")
    try:
        assert io.upsert_industry_observations(conn, loaded) == 2
        assert io.upsert_industry_observations(conn, loaded) == 2
        assert conn.execute("SELECT COUNT(*) FROM industry_observation").fetchone()[0] == 2
        # 同股票同报告期不同 taxonomy 可并存（独立轴，不覆盖）
        other = loaded.copy()
        other["taxonomy"] = io.TAXONOMY_CSRC_2012
        assert io.upsert_industry_observations(conn, other, create_table=False) == 4
    finally:
        conn.close()


def test_read_observations_missing_file_raises(tmp_path) -> None:
    with pytest.raises(FileNotFoundError):
        io.read_observations(tmp_path / "missing.parquet")
