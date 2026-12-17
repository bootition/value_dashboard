r"""构建 1990–2014 A 股 CSMAR as-reported 年度字段观测/版本/主库对照 staging。

用法（在 global-markets-expansion worktree 根目录）：

    python scripts/prepare_csmar_long_history.py
    # 或指定路径 / 跳过主库对照：
    python scripts\prepare_csmar_long_history.py --main-db <duckdb> --out-dir <dir>
    python scripts\prepare_csmar_long_history.py --skip-main

只读本地 CSMAR DTA 与正式库（duckdb read_only）；不写数据库/不改 schema/docs。
输出到 `.planning/2026-12-17-global-markets/long-history-cn/`：
  csmar_long_financial_observations.parquet  字段级观测（保留原值、available_at、flags）
  csmar_long_financial_versions.parquet      版本链（original→comparative→cninfo/correction）
  csmar_long_main_comparison.parquet         字段级主库对照（close_only/open_only_restated/both_equal/neither）
  csmar_long_coverage_by_year.csv            1990–2014 各年只数/字段覆盖
  csmar_long_main_flags.csv                  主库前视/quarantine 股票-年清单
  csmar_long_summary.json                    汇总（含 known_samples、字段映射、限制）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
VENDOR = ROOT / ".planning" / "2026-12-17-global-markets" / "long-history-cn-vendor"
if VENDOR.exists() and str(VENDOR) not in sys.path:
    sys.path.insert(0, str(VENDOR))

import pyreadstat  # noqa: E402

from app.core.csmar_long_history import (  # noqa: E402
    FIELD_MAPPING,
    STATEMENT_FILES,
    build_long_history,
    summarize_long_history,
)

DEFAULT_OUT_DIR = ROOT / ".planning" / "2026-12-17-global-markets" / "long-history-cn"
DTA_REL = Path("额外资料") / "C17 a股上市公司财务数据合集（90-25年）" / "原始数据（dta格式）"
MAIN_DB_REL = Path("data") / "valuedashboard.duckdb"
MAIN_TABLES = {
    "balance_sheet": ["total_assets", "total_liabilities", "total_equity", "total_equity_parent"],
    "income_statement": [
        "total_operating_revenue", "revenue", "operating_profit", "total_profit",
        "income_tax", "net_profit", "parent_net_profit",
    ],
    "cash_flow": ["cf_from_operating"],
}


def _ancestors(path: Path) -> list[Path]:
    return [path, *path.parents]


def resolve_dta_dir(explicit: str | None) -> Path:
    env = os.environ.get("VD_CSMAR_LONG_DTA")
    if explicit:
        candidate = Path(explicit).expanduser()
        if candidate.exists():
            return candidate
        raise FileNotFoundError(f"指定的 DTA 目录不存在: {candidate}")
    for base in ([Path(env).expanduser()] if env else []) + _ancestors(ROOT):
        candidate = base / DTA_REL
        if candidate.is_dir():
            return candidate
    raise FileNotFoundError(
        "找不到本地 CSMAR DTA 目录；请用 --dta-dir 或 VD_CSMAR_LONG_DTA 指定 "
        "额外资料/C17 a股上市公司财务数据合集（90-25年）/原始数据（dta格式）"
    )


def resolve_main_db(explicit: str | None) -> Path | None:
    env = os.environ.get("VD_MAIN_DUCKDB") or os.environ.get("VD_FORMAL_DUCKDB")
    if explicit:
        candidate = Path(explicit).expanduser()
        if not candidate.exists():
            raise FileNotFoundError(f"指定的主库不存在: {candidate}")
        return candidate
    for base in ([Path(env).expanduser()] if env else []) + _ancestors(ROOT):
        candidate = base / MAIN_DB_REL
        if candidate.is_file():
            return candidate
    return None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def read_dta_columns(path: Path, columns: list[str]) -> pd.DataFrame:
    """按列名读 DTA；pyreadstat 返回文件顺序，统一小写列名后按真实列名使用。"""
    frame, _ = pyreadstat.read_dta(str(path), usecols=columns, apply_value_formats=False)
    frame.columns = [str(c).strip().lower() for c in frame.columns]
    frame["_source_row_no"] = np.arange(len(frame), dtype="int64")
    return frame


def load_csmar_sources(dta_dir: Path) -> tuple[dict[str, pd.DataFrame], pd.DataFrame, dict[str, Any]]:
    meta_cols = ["Stkcd", "Accper", "Typrep", "IfCorrect", "DeclareDate"]
    raw_by_statement: dict[str, pd.DataFrame] = {}
    file_info: dict[str, Any] = {}

    def _locate(filename: str) -> Path:
        direct = dta_dir / filename
        if direct.is_file():
            return direct
        matches = sorted(dta_dir.rglob(filename))
        if not matches:
            raise FileNotFoundError(f"DTA 目录下找不到 {filename}: {dta_dir}")
        return matches[0]

    for statement, filename in STATEMENT_FILES.items():
        path = _locate(filename)
        columns = meta_cols + [spec["column"] for spec in FIELD_MAPPING[statement].values()]
        frame = read_dta_columns(path, columns)
        raw_by_statement[statement] = frame
        file_info[filename] = {
            "path": str(path), "bytes": int(path.stat().st_size),
            "sha256": sha256_file(path), "rows_read": int(len(frame)),
        }
        print(f"[load] {filename}: rows={len(frame)} cols={len(frame.columns)}", flush=True)

    far_path = _locate("FAR_Finidx.dta")
    far = read_dta_columns(far_path, ["Stkcd", "Accper", "Annodt"])
    file_info["FAR_Finidx.dta"] = {
        "path": str(far_path), "bytes": int(far_path.stat().st_size),
        "sha256": sha256_file(far_path), "rows_read": int(len(far)),
    }
    print(f"[load] FAR_Finidx.dta: rows={len(far)} cols={len(far.columns)}", flush=True)
    return raw_by_statement, far, file_info


def load_main_snapshot(main_db: Path) -> tuple[dict[str, pd.DataFrame], pd.DataFrame, dict[str, Any]]:
    con = duckdb.connect(str(main_db), read_only=True)
    tables: dict[str, pd.DataFrame] = {}
    info: dict[str, Any] = {"path": str(main_db), "read_only": True}
    # task-38 P0 修复：主库 1990–2014 年度 12-31 行中 report_type 既有 'annual'，也有
    # NULL 19,314 与 '年报' 569；原 `report_type='annual'` 过滤造成假缺口/低估前视。
    # 现按"所有年度 12-31 行"取数（含 NULL / 'annual' / '年报' / '年度报告'），
    # 仅显式排除明显的季度/半年类型（12-31 上实测无此类，保留防御）。
    annual_1231_filter = (
        "year(report_date) between 1990 and 2014 "
        "and strftime(report_date, '%m-%d') = '12-31' "
        "and (report_type is null or cast(report_type as varchar) not in "
        "('quarterly', 'semi_annual', '一季报', '中报', '三季报', '半年报'))"
    )
    info["annual_1231_filter"] = annual_1231_filter
    try:
        for table_name, cols in MAIN_TABLES.items():
            try:
                select_cols = ", ".join(cols)
                df = con.execute(
                    f"select stock_code, strftime(report_date, '%Y-%m-%d') as report_date, {select_cols} "
                    f"from {table_name} where {annual_1231_filter}"
                ).df()
                tables[table_name] = df
                info[f"{table_name}_rows"] = int(len(df))
                type_rows = con.execute(
                    f"select coalesce(cast(report_type as varchar), '<NULL>') as rt, count(*) as n "
                    f"from {table_name} where {annual_1231_filter} group by 1 order by n desc"
                ).fetchall()
                info[f"{table_name}_report_type_counts"] = {str(k): int(n) for k, n in type_rows}
                distinct_years = con.execute(
                    f"select count(distinct (stock_code, report_date)) from {table_name} "
                    f"where {annual_1231_filter}"
                ).fetchone()[0]
                info[f"{table_name}_distinct_stock_years"] = int(distinct_years)
            except Exception as exc:  # noqa: BLE001
                print(f"[warn] main table {table_name} unavailable: {exc}", flush=True)
                info[f"{table_name}_error"] = str(exc)
        meta = con.execute(
            "select stock_code, strftime(report_date, '%Y-%m-%d') as report_date, declare_date "
            "from report_metadata where report_type = 'consolidated' "
            "and year(report_date) between 1990 and 2014"
        ).df()
        info["report_metadata_rows"] = int(len(meta))
        try:
            cal = con.execute(
                "select distinct trade_date from price_daily_raw "
                "where trade_date between date '1989-01-01' and date '2027-12-31' order by 1"
            ).df()
            trading_dates = [d.date() if hasattr(d, "date") else d for d in cal["trade_date"]]
            info["trading_calendar_source"] = "price_daily_raw"
            info["trading_dates"] = len(trading_dates)
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] price_daily_raw calendar unavailable: {exc}; fallback business days", flush=True)
            trading_dates = [d.date() for d in pd.bdate_range("1990-12-19", "2027-12-31")]
            info["trading_calendar_source"] = "business_day_fallback"
            info["trading_dates"] = len(trading_dates)
    finally:
        con.close()
    print(f"[main] tables={list(tables)} metadata_rows={len(meta)} calendar={len(trading_dates)}", flush=True)
    return tables, meta, {"info": info, "trading_dates": trading_dates}


def build_coverage_csv(summary: dict[str, Any], path: Path) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    field_keys: list[str] = []
    coverage = summary.get("coverage_by_year", {})
    for year in sorted(coverage):
        for field in coverage[year].get("fields", {}):
            if field not in field_keys:
                field_keys.append(field)
    for year in sorted(coverage):
        row: dict[str, Any] = {
            "year": int(year), "stocks": coverage[year]["stocks"],
            "original_rows": coverage[year]["original_rows"],
            "observations": coverage[year]["observations"],
        }
        for field in field_keys:
            row[f"{field}.rows"] = coverage[year]["fields"].get(field, {}).get("rows", 0)
            row[f"{field}.stocks"] = coverage[year]["fields"].get(field, {}).get("stocks", 0)
        rows.append(row)
    df = pd.DataFrame(rows).sort_values("year").reset_index(drop=True)
    df.to_csv(path, index=False, encoding="utf-8-sig")
    return df


def write_main_flags_csv(result: dict[str, Any], path: Path) -> pd.DataFrame:
    comparison = result["comparison"]
    if comparison is None or len(comparison) == 0:
        df = pd.DataFrame(columns=["stock_code", "period_end", "lookahead", "quarantine"])
        df.to_csv(path, index=False, encoding="utf-8-sig")
        return df
    g = comparison.groupby(["stock_code", "period_end"], as_index=False).agg(
        lookahead=("main_lookahead_flag", "any"),
        quarantine=("quarantine_flag", "any"),
        fields=("field_name", lambda s: ",".join(sorted(set(s)))),
        fields_lookahead=("field_name", lambda s: ",".join(sorted(set(s[comparison.loc[s.index, "main_lookahead_flag"]])))),
        fields_quarantine=("field_name", lambda s: ",".join(sorted(set(s[comparison.loc[s.index, "quarantine_flag"]])))),
    )
    g = g.loc[g["lookahead"] | g["quarantine"]].sort_values(["period_end", "stock_code"])
    g["period_end"] = pd.to_datetime(g["period_end"]).dt.strftime("%Y-%m-%d")
    g.to_csv(path, index=False, encoding="utf-8-sig")
    return g


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="prepare CSMAR 1990–2014 long-history staging")
    parser.add_argument("--dta-dir", default=None)
    parser.add_argument("--main-db", default=None)
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--skip-main", action="store_true")
    args = parser.parse_args(argv)

    dta_dir = resolve_dta_dir(args.dta_dir)
    out_dir = Path(args.out_dir).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    raw_by_statement, far, file_info = load_csmar_sources(dta_dir)

    main_db = None if args.skip_main else resolve_main_db(args.main_db)
    main_tables: dict[str, pd.DataFrame] = {}
    main_metadata = None
    main_info: dict[str, Any] = {"skipped": main_db is None}
    if main_db is not None:
        snap = load_main_snapshot(main_db)
        main_tables, main_metadata, extra = snap
        main_info = {"skipped": False, **extra["info"]}
        trading_dates = extra["trading_dates"]
    else:
        trading_dates = [d.date() for d in pd.bdate_range("1990-12-19", "2027-12-31")]
        main_info["trading_calendar_source"] = "business_day_fallback"
        main_info["trading_dates"] = len(trading_dates)

    result = build_long_history(
        raw_by_statement, far, trading_dates=trading_dates,
        main_tables=main_tables, main_metadata=main_metadata,
    )
    obs, versions, comparison = result["observations"], result["versions"], result["comparison"]
    print(f"[build] observations={len(obs)} versions={len(versions)} comparison={len(comparison)}", flush=True)

    # 硬校验：样本值/日期/分类（失败则退出，避免落坏数据）
    summary = summarize_long_history(result)
    if main_db is not None:
        gap_by_statement: dict[str, Any] = {}
        stmt_tables = {
            "balance_sheet": "balance_sheet", "income_statement": "income_statement",
            "cash_flow": "cash_flow",
        }
        for statement, table_name in stmt_tables.items():
            obs_keys = set(
                zip(
                    obs.loc[(obs["statement"] == statement) & (obs["row_kind"] == "original_period_end"), "stock_code"],
                    pd.to_datetime(obs.loc[(obs["statement"] == statement) & (obs["row_kind"] == "original_period_end"), "period_end"]).dt.strftime("%Y-%m-%d"),
                    strict=True,
                )
            )
            mt = main_tables.get(table_name)
            main_keys: set[tuple[str, str]] = set()
            if mt is not None and len(mt):
                main_keys = set(
                    zip(
                        mt["stock_code"].astype(str).str.zfill(6),
                        pd.to_datetime(mt["report_date"]).dt.strftime("%Y-%m-%d"),
                        strict=True,
                    )
                )
            gap_by_statement[statement] = {
                "csmar_original_stock_years": len(obs_keys),
                "main_1231_stock_years": len(main_keys),
                "matched": len(obs_keys & main_keys),
                "absent_from_main": len(obs_keys - main_keys),
            }
        summary["main_comparison"]["main_row_absence"] = gap_by_statement
    ks = summary["known_samples"]
    assert ks["000001_1999_total_assets"]["max_version_count"] == 3, ks["000001_1999_total_assets"]
    assert ks["000001_2000_total_assets"]["max_version_count"] == 2, ks["000001_2000_total_assets"]
    assert ks["000001_1999_total_assets"]["original_available_at"] == "2000-04-20"
    assert ks["000001_1999_total_assets"]["comparative_available_at"] == "2001-04-16"
    assert ks["000001_1999_total_assets"]["versions"][2]["available_at"] == "2002-04-22"
    if main_db is not None:
        assert ks["000507_1994_total_assets"]["quarantine_flag"] is True, ks["000507_1994_total_assets"]
        assert ks["000001_1999_total_assets"]["main_lookahead_flag"] is True
        assert ks["000507_1994_total_assets"]["main_compare_status"] == "neither"

    obs_path = out_dir / "csmar_long_financial_observations.parquet"
    ver_path = out_dir / "csmar_long_financial_versions.parquet"
    cmp_path = out_dir / "csmar_long_main_comparison.parquet"
    obs.to_parquet(obs_path, index=False, compression="zstd")
    versions.to_parquet(ver_path, index=False, compression="zstd")
    comparison.to_parquet(cmp_path, index=False, compression="zstd")
    for label, path in [("observations", obs_path), ("versions", ver_path), ("comparison", cmp_path)]:
        print(f"[write] {label}: {path} rows={pq.read_metadata(path).num_rows} bytes={path.stat().st_size}", flush=True)

    coverage_df = build_coverage_csv(summary, out_dir / "csmar_long_coverage_by_year.csv")
    flags_df = write_main_flags_csv(result, out_dir / "csmar_long_main_flags.csv")

    summary["generated_at"] = datetime.now().astimezone().isoformat()
    summary["generated_by"] = "scripts/prepare_csmar_long_history.py"
    summary["source_files"] = file_info
    summary["main_snapshot"] = main_info
    summary["outputs"] = {
        "observations_parquet": {"file": obs_path.name, "rows": int(len(obs)), "bytes": int(obs_path.stat().st_size), "sha256": sha256_file(obs_path)},
        "versions_parquet": {"file": ver_path.name, "rows": int(len(versions)), "bytes": int(ver_path.stat().st_size), "sha256": sha256_file(ver_path)},
        "main_comparison_parquet": {"file": cmp_path.name, "rows": int(len(comparison)), "bytes": int(cmp_path.stat().st_size), "sha256": sha256_file(cmp_path)},
        "coverage_csv": {"file": "csmar_long_coverage_by_year.csv", "rows": int(len(coverage_df))},
        "main_flags_csv": {"file": "csmar_long_main_flags.csv", "rows": int(len(flags_df))},
    }
    summary["main_flags"] = {
        "lookahead_stock_years": int(summary["main_comparison"]["lookahead_stock_year_count"]),
        "quarantine_stock_years": int(summary["main_comparison"]["quarantine_stock_year_count"]),
        "csv": "csmar_long_main_flags.csv",
    }
    # 全量名单放在 CSV；summary 只保留样例，避免 JSON 过大
    la_all = summary["main_comparison"].pop("lookahead_stock_years", [])
    q_all = summary["main_comparison"].pop("quarantine_stock_years", [])
    summary["main_comparison"]["lookahead_stock_year_samples"] = la_all[:30]
    summary["main_comparison"]["quarantine_stock_year_samples"] = q_all[:30]

    summary_path = out_dir / "csmar_long_summary.json"
    with open(summary_path, "w", encoding="utf-8") as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2, default=str)
    print(f"[write] summary: {summary_path}", flush=True)
    print(json.dumps({
        "observations": summary["observations"],
        "versions": {k: summary["versions"][k] for k in ["rows", "by_kind", "multi_version_groups", "changed_from_previous_rows"]},
        "main_status": summary["main_comparison"]["status_counts"],
        "lookahead_groups": summary["main_comparison"]["lookahead_groups"],
        "quarantine_groups": summary["main_comparison"]["quarantine_groups"],
        "lookahead_stock_years": summary["main_comparison"]["lookahead_stock_year_count"],
        "quarantine_stock_years": summary["main_comparison"]["quarantine_stock_year_count"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
