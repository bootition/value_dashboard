"""准备 AlphaPilot financials/cn 字段级 observation staging（只写 .planning，不改正式库）。

用法（在仓库根目录；会自动找向上层的 data/valuedashboard.duckdb）：

    uv run --locked python scripts/prepare_alpha_history.py
    uv run --locked python scripts/prepare_alpha_history.py --mapping-only
    # 显式指定正式库（只读）与输出目录：
    uv run --locked python scripts/prepare_alpha_history.py \
        --main-db D:/.../data/valuedashboard.duckdb \
        --staging-dir .planning/2026-12-17-backtest-completion/alpha-history-staging

产物（默认 .planning/2026-12-17-backtest-completion/alpha-history-staging/）：
  item_mapping.json / item_mapping.csv      27 个 item 的安全映射表
  mapping_validation.json                   最新观测 vs 当前主表的逐项差异率 + 推导核对
  normalized/financial_observations.parquet 全量规范化观测（5,279,510 行；字段见 README）
  summary.json                              行数 / 版本分布 / 缺口 / 已知样本核对 / 限制
  README.md                                 字段字典、语义与导入建议（脚本不改它）

本脚本只读正式库（duckdb read_only）与 AlphaPilot opendata；不写数据库、不改 schema/docs。

⚠️ task-28 起：本脚本只生成基础 normalized（无返工 flags）；生成后必须再跑
``uv run --locked python scripts/rework_alpha_history_quarantine.py`` 才会得到
修订版（mapped_candidate/quarantine/usable_pit_candidate/period_report_flag 等）。
当前 staging 已是修订版；不要只重跑本脚本而忘了 rework。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.alpha_financial_history import (  # noqa: E402
    NORMALIZED_COLUMNS,
    build_trading_calendar,
    check_known_samples,
    compare_latest_to_main,
    latest_versions,
    mapping_table,
    normalize_observations,
    summarize_normalized,
)
from app.core.financial_period import cn_now  # noqa: E402

PLANNING_ROOT = PROJECT_ROOT / ".planning" / "2026-12-17-backtest-completion"
DEFAULT_INPUT_DIR = PLANNING_ROOT / "alpha-opendata" / "financials" / "cn"
DEFAULT_KLINE_DIR = PLANNING_ROOT / "alpha-opendata" / "kline" / "1d" / "cn"
DEFAULT_STAGING_DIR = PLANNING_ROOT / "alpha-history-staging"
DEFAULT_MANIFEST = PLANNING_ROOT / "alpha-opendata-manifest.json"

MAIN_COLUMNS: dict[str, list[str]] = {
    "income_statement": [
        "stock_code", "report_date",
        "revenue", "total_operating_revenue", "parent_net_profit", "net_profit",
        "operating_profit", "total_profit", "cost_of_revenue", "income_tax",
        "interest_expense", "rd_expenses", "deducted_net_profit",
        "selling_expenses", "administrative_expenses", "interest_income",
    ],
    "balance_sheet": [
        "stock_code", "report_date",
        "total_assets", "total_liabilities", "total_equity_parent", "total_equity",
        "total_current_assets", "total_current_liabilities", "monetary_funds",
        "paid_in_capital",
    ],
    "cash_flow": ["stock_code", "report_date", "cf_from_operating"],
}

CAVEATS: list[str] = [
    "announced 是「该值所在定期报告的公告日」（原报告或后续报告里的比较数），不是中间更正"
    "公告的生效日。AlphaPilot financials/cn 不返回中间更正公告本身：603398 2024 三轮更正"
    "（2025-03-01/2025-04-30/2025-08-28）只返回原报告 + 2025-08-28 比较数两版；600518 更正"
    "公告 1207936092 本身无行，重述值挂在 2019 年报 1207936073 下。因此绝不能把 announced "
    "当更正生效日。",
    "revision_kind 只有 original / restatement：restatement = 后续定期报告里的比较数与上一版不同；"
    "它不是「更正公告」的证明，本 staging 不输出 correction。完整逐次更正生效日仍需 CNINFO "
    "公告时间轴/PDF 校准。",
    "available_at = announced 日后的下一个交易日 00:00（北京时间 naive）是**保守可见下界**，"
    "仅表示 AlphaPilot 的定期报告来源中该值此时可见；pit_certified 全部为 false，不能当公告级"
    " PIT 认证。date-only 无时分秒：不假设公告日盘中可用。",
    "定期报告 item 中 announced <= period_end 的 95 行（如业绩预告/快报或元数据异常）不按 "
    "announced 放行：available_at 取 period_end 后下一个交易日（period_end_floor，timing_flag="
    "period_end_floor_applied）。净利预告区间 net_income_low/high 是 forecast，非三表事实，"
    "mapping_kind=forecast，不可混入主表。",
    "同一公告日出现多个 announcement ID 时（2,848 个 group-day 桶，其中 2,810 桶值不同）Alpha "
    "没有时分秒；version_order 只能按 announcement ID 数值升序作为确定性的同日 tie-break，"
    "真实先后无法从该源证明（same_announced_multiple_announcements=True）。",
    "Symbol 只有 .SZ/.SS（无 .BJ）；5,477 只 Alpha 代码全在 stock_meta 中，主表/元数据另有 812 "
    "个代码没有 Alpha 财报。最早 end=2009-12-31 只来自 2014 公告年的比较数；2014 公告年之前"
    "没有原始版本；2009–2011 仅 343 个最新 group。",
    "revenue 为条件映射（金融业→revenue，非金融→total_operating_revenue），差异行命中 88.3%、"
    "全量规则命中 98.76%；sga/net_interest_income 为 derived（96–98% 级），不直接写入 field_name；"
    "其余 unmapped（capex/debt/shareholders/shares_outstanding/net_fee_income/"
    "dividends_interest_paid）不硬拼主表列。差异率见 mapping_validation.json。",
    "同一主表字段的最新观测 vs 当前主表仍有约 0.5%–3% 差异（逐项见 mapping_validation.json）；"
    "可能来自主表口径/源差异、主表未同步的更正或 Alpha 版本不全。差异只作审计，不自动改主表。",
]


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def resolve_main_db(explicit: str | None) -> Path | None:
    if explicit:
        path = Path(explicit).resolve()
        if not path.is_file():
            raise FileNotFoundError(f"--main-db 不存在: {path}")
        return path
    env = os.environ.get("VD_MAIN_DUCKDB") or os.environ.get("VD_FORMAL_DUCKDB")
    if env and Path(env).is_file():
        return Path(env).resolve()
    for base in (PROJECT_ROOT, *PROJECT_ROOT.parents):
        candidate = base / "data" / "valuedashboard.duckdb"
        if candidate.is_file():
            return candidate.resolve()
    return None


def load_manifest(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    out: dict[str, str] = {}
    for key, meta in payload.items():
        if isinstance(meta, dict) and meta.get("sha256"):
            out[str(key)] = str(meta["sha256"])
    return out


def load_financials(input_dir: Path, manifest: dict[str, str]) -> pd.DataFrame:
    files = sorted(input_dir.glob("*.parquet"))
    if not files:
        raise FileNotFoundError(f"未找到 financials parquet: {input_dir}")
    frames: list[pd.DataFrame] = []
    for path in files:
        frame = pd.read_parquet(path)
        frame["_source_file"] = f"financials/cn/{path.name}"
        frame["_source_sha256"] = manifest.get(frame["_source_file"].iloc[0], "")
        frame["_source_row_no"] = np.arange(len(frame), dtype="int64")
        frames.append(frame)
    return pd.concat(frames, ignore_index=True)


def load_main_snapshot(main_db: Path) -> tuple[dict[str, pd.DataFrame], dict[str, Any], list[Any]]:
    """只读正式库：主表列（不含 raw_data）、stock_meta 行业、price_daily_raw 交易日。"""
    con = duckdb.connect(str(main_db), read_only=True)
    try:
        tables: dict[str, pd.DataFrame] = {}
        for table, cols in MAIN_COLUMNS.items():
            frame = con.execute(f"SELECT {', '.join(cols)} FROM {table}").df()
            frame["report_date"] = pd.to_datetime(frame["report_date"])
            tables[table] = frame
        meta = con.execute("SELECT stock_code, csrc_l1, is_listed FROM stock_meta").df()
        price_dates = [row[0] for row in con.execute("SELECT DISTINCT trade_date FROM price_daily_raw").fetchall()]
    finally:
        con.close()
    meta["stock_code"] = meta["stock_code"].astype(str)
    financial_codes = set(
        meta.loc[meta["csrc_l1"].fillna("").astype(str).str.contains("金融"), "stock_code"].astype(str)
    )
    info = {
        "main_db": str(main_db),
        "stock_meta_codes": int(meta["stock_code"].nunique()),
        "financial_codes": len(financial_codes),
        "price_trade_dates": int(len(set(price_dates))),
        "tables": {name: int(len(frame)) for name, frame in tables.items()},
    }
    return tables, {"info": info, "financial_codes": financial_codes, "meta": meta}, price_dates


def load_alpha_kline_dates(kline_dir: Path) -> list[Any]:
    files = sorted(kline_dir.glob("*.parquet"))
    if not files:
        return []
    dates: list[Any] = []
    for path in files:
        frame = pd.read_parquet(path, columns=["datetime"])
        dates.append(pd.to_datetime(frame["datetime"]).dt.normalize())
    return pd.concat(dates, ignore_index=True).drop_duplicates().tolist()


def compute_gaps(norm: pd.DataFrame, main_tables: dict[str, pd.DataFrame], meta: pd.DataFrame) -> dict[str, Any]:
    alpha_codes = set(norm["stock_code"].astype(str))
    main_codes = set(meta["stock_code"].astype(str))
    main_only = sorted(main_codes - alpha_codes)
    listed_flags = meta.set_index("stock_code")["is_listed"]
    latest = latest_versions(norm)
    alpha_keys = latest[["stock_code", "period_end"]].drop_duplicates().rename(columns={"period_end": "report_date"})
    gaps: dict[str, Any] = {
        "alpha_stock_codes": len(alpha_codes),
        "main_meta_codes": len(main_codes),
        "alpha_only_codes": len(alpha_codes - main_codes),
        "main_only_codes": len(main_only),
        "main_only_listed": int(sum(bool(listed_flags.get(code, False)) for code in main_only)),
        "main_only_unlisted": int(sum(not bool(listed_flags.get(code, False)) for code in main_only)),
        "alpha_bj_rows": int(norm["source_symbol"].str.endswith(".BJ").sum()),
        "main_tables": {},
    }
    cutoff = pd.Timestamp("2014-01-01")
    for table, frame in main_tables.items():
        main_keys = frame.loc[frame["report_date"] >= cutoff, ["stock_code", "report_date"]].drop_duplicates()
        merged = main_keys.merge(alpha_keys, on=["stock_code", "report_date"], how="left", indicator=True)
        gaps["main_tables"][table] = {
            "main_distinct_stock_date_keys_since_2014": int(len(main_keys)),
            "matched_alpha_latest_keys": int((merged["_merge"] == "both").sum()),
            "main_keys_without_alpha_latest": int((merged["_merge"] == "left_only").sum()),
            "main_keys_covered_pct": round(float((merged["_merge"] == "both").mean()) * 100, 2) if len(merged) else None,
        }
    return gaps


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT_DIR)
    parser.add_argument("--kline-dir", type=Path, default=DEFAULT_KLINE_DIR)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--main-db", default=None)
    parser.add_argument("--mapping-only", action="store_true", help="只写 item_mapping，不做全量 normalize")
    parser.add_argument("--skip-main-validation", action="store_true", help="正式库不可读时跳过对比/日历回退")
    args = parser.parse_args(argv)

    staging: Path = args.staging_dir
    staging.mkdir(parents=True, exist_ok=True)

    mapping = mapping_table()
    write_json(staging / "item_mapping.json", mapping)
    pd.DataFrame(mapping).to_csv(staging / "item_mapping.csv", index=False, encoding="utf-8-sig")
    print(f"[mapping] {len(mapping)} items -> {staging / 'item_mapping.json'}", flush=True)
    if args.mapping_only:
        return 0

    manifest = load_manifest(args.manifest)
    raw = load_financials(args.input_dir, manifest)
    print(f"[load] raw rows={len(raw)} files={raw['_source_file'].nunique()}", flush=True)

    main_db = None if args.skip_main_validation else resolve_main_db(args.main_db)
    main_tables: dict[str, pd.DataFrame] = {}
    meta = None
    financial_codes: set[str] = set()
    price_dates: list[Any] = []
    main_info: dict[str, Any] = {"skipped": main_db is None}
    if main_db is not None:
        main_tables, payload, price_dates = load_main_snapshot(main_db)
        meta = payload["meta"]
        financial_codes = payload["financial_codes"]
        main_info = payload["info"]
        print(f"[main] db={main_db} financial_codes={len(financial_codes)} price_dates={len(price_dates)}", flush=True)
    kline_dates = load_alpha_kline_dates(args.kline_dir)
    calendar = build_trading_calendar(price_dates, kline_dates)
    if not calendar:
        raise RuntimeError("交易日历为空：需要 price_daily_raw 或 Alpha kline dates")
    print(f"[calendar] price={len(price_dates)} kline={len(kline_dates)} union={len(calendar)}", flush=True)

    norm, stats = normalize_observations(
        raw,
        trading_dates=calendar,
        financial_codes=financial_codes,
        source_sha256_by_file=manifest,
    )
    del raw
    print(f"[normalize] rows={len(norm)} groups={stats['groups']} restatement_rows={stats['restatement_rows']}", flush=True)

    norm_dir = staging / "normalized"
    norm_dir.mkdir(parents=True, exist_ok=True)
    out_parquet = norm_dir / "financial_observations.parquet"
    norm.to_parquet(out_parquet, index=False, compression="zstd")
    parquet_bytes = out_parquet.stat().st_size
    parquet_sha = _sha256_file(out_parquet)
    print(f"[write] {out_parquet} rows={len(norm)} bytes={parquet_bytes}", flush=True)

    summary = summarize_normalized(norm, stats)
    summary["generated_at"] = cn_now().isoformat()
    summary["source"] = {
        "name": "AlphaPilot opendata financials/cn",
        "url": "https://alphapilot.tech/zh-CN/data",
        "input_dir": str(args.input_dir),
        "input_files": sorted(manifest) if manifest else sorted(raw_path.name for raw_path in args.input_dir.glob("*.parquet")),
        "manifest_sha256": _sha256_file(args.manifest) if args.manifest.is_file() else None,
        "kline_dir": str(args.kline_dir),
        "kline_files": len(list(args.kline_dir.glob("*.parquet"))),
        "main_db_read_only": str(main_db) if main_db else None,
    }
    summary["main_snapshot"] = main_info
    summary["calendar"] = {
        "price_daily_raw_dates": len(set(price_dates)),
        "alpha_kline_dates": len(kline_dates),
        "union_trading_dates": len(calendar),
        "min": str(calendar[0]),
        "max": str(calendar[-1]),
        "rule": "announced 日后严格大于 announced 的第一个交易日 00:00（北京时间）",
    }
    summary["artifacts"] = {
        "normalized_parquet": str(out_parquet),
        "normalized_rows": int(len(norm)),
        "normalized_bytes": int(parquet_bytes),
        "normalized_sha256": parquet_sha,
        "normalized_columns": list(NORMALIZED_COLUMNS),
        "item_mapping_json": str(staging / "item_mapping.json"),
        "item_mapping_csv": str(staging / "item_mapping.csv"),
        "mapping_validation_json": str(staging / "mapping_validation.json"),
        "summary_json": str(staging / "summary.json"),
    }
    summary["caveats"] = CAVEATS
    summary["import_guidance"] = {
        "importable_items": "mapping_kind in {'exact','conditional'} 且 field_name 非空",
        "not_directly_importable": "derived（sga/net_interest_income，仅核对公式）、unmapped（capex/debt/"
                                  "shareholders/shares_outstanding/net_fee_income/dividends_interest_paid）、"
                                  "forecast（net_income_low/high，须过滤）",
        "version_fields": "observation_key 可作业务幂等键；previous_observation_key 对应 previous_version_key；"
                          "revision_kind ∈ {original,restatement}；pit_certified=false；"
                          "statement/field_name/period_start/period_end/value/unit/announcement_id/"
                          "announcement_date/available_at/available_precision 与 financial_statement_version 对齐",
        "recommended_filter": "先按 mapping_kind IN ('exact','conditional') AND field_name IS NOT NULL，"
                              "再按 statement/field_name 分批 INSERT ... ON CONFLICT(version_key) DO NOTHING；"
                              "不要把 forecast/unmapped/derived 直接塞进主表投影",
    }

    if main_tables and meta is not None:
        validation = compare_latest_to_main(norm, main_tables)
        known = check_known_samples(norm)
        gaps = compute_gaps(norm, main_tables, meta)
        write_json(staging / "mapping_validation.json", validation)
        summary["mapping_validation"] = validation
        summary["known_sample_checks"] = known
        summary["gaps"] = gaps
        print(
            "[validate] exact/conditional close="
            + ", ".join(
                f"{item}={entry.get('close_rate')}"
                for item, entry in validation["by_item"].items()
                if entry.get("close_rate") is not None
            ),
            flush=True,
        )
        print("[known] " + ", ".join(f"{k}={'OK' if v['all_match'] else 'FAIL'}" for k, v in known.items()), flush=True)
    else:
        print("[validate] skipped (no main db available)", flush=True)

    write_json(staging / "summary.json", summary)
    print(f"[done] summary -> {staging / 'summary.json'}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
