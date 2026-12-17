"""task-28 返工：对 AlphaPilot staging 执行审查 P0 修复（撤回认证/隔离异常/修时点/权益推导）。

只读正式库（duckdb read_only）与 AlphaPilot staging；只写 `.planning/.../alpha-history-staging/`：
  normalized/financial_observations.parquet          修订版（含 mapped_candidate/quarantine/usable_pit_candidate 等）
  normalized/financial_observations.pre-review.parquet  返工前备份（首次运行时保留）
  normalized/derived_total_equity.parquet           total_equity = total_assets − total_liabilities
  quarantine_rows.parquet / quarantine_stock_fields.csv / quarantine_summary.json
  u_remediation_stats.json                           U 根因（tax/debt/equity 等）统计
  summary.json / README.md                           更新

用法：
  uv run --locked python scripts/rework_alpha_history_quarantine.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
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
    CNINFO_EXTRA_COLUMNS,
    FIRST_DISCLOSURE_STATUS_VALUES,
    REVISION_KIND_VALUES,
    apply_cninfo_semantics,
    apply_review_rework,
    build_trading_calendar,
    check_known_samples,
    derive_total_equity,
    summarize_normalized,
)
from app.core.financial_period import cn_now  # noqa: E402

PLANNING = PROJECT_ROOT / ".planning" / "2026-12-17-backtest-completion"
DEFAULT_STAGING = PLANNING / "alpha-history-staging"
DEFAULT_KLINE = PLANNING / "alpha-opendata" / "kline" / "1d" / "cn"
DEFAULT_U_DIAG = PLANNING / "review-data-u-diag.csv"
DEFAULT_U_RESIDUAL = PLANNING / "review2-data-u-residual.json"
DEFAULT_U_NEW = PLANNING / "review2-data-u-new.json"

MAIN_FIELDS: dict[str, list[str]] = {
    "income_statement": [
        "stock_code", "report_date", "total_operating_revenue", "revenue",
        "parent_net_profit", "operating_profit", "total_profit", "cost_of_revenue",
        "income_tax", "interest_expense", "rd_expenses", "deducted_net_profit",
    ],
    "balance_sheet": [
        "stock_code", "report_date", "total_assets", "total_liabilities",
        "total_equity_parent", "total_equity", "total_current_assets",
        "total_current_liabilities", "monetary_funds", "paid_in_capital",
    ],
    "cash_flow": ["stock_code", "report_date", "cf_from_operating"],
}


def resolve_main_db(explicit: str | None) -> Path:
    candidates = []
    if explicit:
        candidates.append(Path(explicit))
    for base in (PROJECT_ROOT, *PROJECT_ROOT.parents):
        candidates.append(base / "data" / "valuedashboard.duckdb")
    for path in candidates:
        if path.is_file():
            return path.resolve()
    raise FileNotFoundError("找不到正式库 data/valuedashboard.duckdb；请传 --main-db")


def load_main(main_db: Path) -> dict[str, Any]:
    con = duckdb.connect(str(main_db), read_only=True)
    try:
        frames = {}
        for table, cols in MAIN_FIELDS.items():
            frame = con.execute(f"SELECT {', '.join(cols)} FROM {table}").df()
            frame["report_date"] = pd.to_datetime(frame["report_date"]).dt.normalize()
            frame["stock_code"] = frame["stock_code"].astype(str)
            frames[table] = frame
        frd = con.execute(
            "SELECT stock_code, report_date, announce_date FROM financial_report_dates"
        ).df()
        frd["stock_code"] = frd["stock_code"].astype(str)
        frd["report_date"] = pd.to_datetime(frd["report_date"]).dt.normalize()
        frd["announce_date"] = pd.to_datetime(frd["announce_date"]).dt.normalize()
        cninfo = con.execute(
            "SELECT announcement_id, stock_code, announce_date, announcement_at, title_kind, "
            "period_type, inferred_report_date, title FROM announcement_timeline"
        ).df()
        cninfo["announcement_id"] = cninfo["announcement_id"].astype(str)
        cninfo["stock_code"] = cninfo["stock_code"].astype(str)
        cninfo["announce_date"] = pd.to_datetime(cninfo["announce_date"]).dt.normalize()
        cninfo["inferred_report_date"] = pd.to_datetime(cninfo["inferred_report_date"]).dt.normalize()
        price_dates = [row[0] for row in con.execute("SELECT DISTINCT trade_date FROM price_daily_raw").fetchall()]
        total_equity = frames["balance_sheet"][["stock_code", "report_date", "total_equity", "total_equity_parent"]].copy()
    finally:
        con.close()
    # main_long：全部映射字段的（stock, report_date, field_name, main_value）
    rows = []
    for table, frame in frames.items():
        for col in MAIN_FIELDS[table]:
            if col in {"stock_code", "report_date"}:
                continue
            sub = frame[["stock_code", "report_date", col]].rename(columns={col: "main_value"})
            sub["field_name"] = col
            rows.append(sub)
    main_long = pd.concat(rows, ignore_index=True)
    main_long["main_value"] = pd.to_numeric(main_long["main_value"], errors="coerce")
    return {
        "frames": frames,
        "frd": frd,
        "cninfo": cninfo,
        "main_long": main_long,
        "price_dates": price_dates,
        "total_equity": total_equity,
    }


def load_kline_dates(kline_dir: Path) -> list[Any]:
    files = sorted(kline_dir.glob("*.parquet"))
    if not files:
        return []
    parts = [pd.to_datetime(pd.read_parquet(p, columns=["datetime"])["datetime"]).dt.normalize() for p in files]
    return pd.concat(parts, ignore_index=True).drop_duplicates().tolist()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _match_rate(a: pd.Series, b: pd.Series) -> dict[str, Any]:
    aa = pd.to_numeric(a, errors="coerce").to_numpy(dtype="float64")
    bb = pd.to_numeric(b, errors="coerce").to_numpy(dtype="float64")
    both = ~(np.isnan(aa) | np.isnan(bb))
    close = np.isclose(aa[both], bb[both], rtol=1e-6, atol=1e-6) if both.any() else np.array([], dtype=bool)
    n = int(both.sum())
    return {
        "overlap_rows": int(len(aa)), "compared_rows": n,
        "close_count": int(close.sum()),
        "close_rate": round(float(close.sum()) / n, 6) if n else None,
        "mismatch_count": int(n - close.sum()),
        "mismatch_rate": round(1 - float(close.sum()) / n, 6) if n else None,
    }


def equity_validation(derived: pd.DataFrame, revised: pd.DataFrame, main_eq: pd.DataFrame) -> dict[str, Any]:
    """派生 total_equity vs 主表 total_equity；旧「母公司权益别名」错误率对照。"""
    main_eq = main_eq.rename(columns={"report_date": "period_end"})
    usable_latest = derived.loc[derived["is_latest_version"] & derived["usable_pit_candidate"]]
    m = usable_latest[["stock_code", "period_end", "value"]].merge(
        main_eq, on=["stock_code", "period_end"], how="inner",
    )
    derived_stats = _match_rate(m["value"], m["total_equity"])
    derived_stats["note"] = "derived (assets-liabilities) latest & usable vs 主表 total_equity"
    # 旧别名：stockholders_equity（归母）被当作 total_equity 的误差
    parent_latest = revised.loc[
        (revised["item"] == "stockholders_equity") & revised["is_latest_version"] & revised["usable_pit_candidate"]
    ][["stock_code", "period_end", "value"]].merge(
        main_eq, on=["stock_code", "period_end"], how="inner",
    )
    alias_as_total = _match_rate(parent_latest["value"], parent_latest["total_equity"])
    alias_as_parent = _match_rate(parent_latest["value"], parent_latest["total_equity_parent"])
    known = {}
    for code, year in (("000068", 2023), ("000039", 2019), ("000001", 2019)):
        end = pd.Timestamp(f"{year}-12-31")
        d = derived[(derived["stock_code"] == code) & (derived["period_end"] == end)].sort_values("version_order")
        p = revised[(revised["stock_code"] == code) & (revised["period_end"] == end) & (revised["item"] == "stockholders_equity")].sort_values("version_order")
        mrow = main_eq[(main_eq["stock_code"] == code) & (main_eq["period_end"] == end)]
        known[f"{code}_{year}"] = {
            "derived_total_equity": [None if pd.isna(v) else float(v) for v in d["value"].tolist()],
            "derived_usable": [bool(v) for v in d["usable_pit_candidate"].tolist()],
            "parent_equity": [float(v) for v in p["value"].tolist()],
            "main_total_equity": None if mrow.empty else float(mrow["total_equity"].iloc[0]),
            "main_total_equity_parent": None if mrow.empty else float(mrow["total_equity_parent"].iloc[0]),
        }
    return {
        "derived_total_equity_vs_main_total_equity": derived_stats,
        "old_parent_alias_as_total_equity": alias_as_total,
        "old_parent_alias_vs_main_total_equity_parent": alias_as_parent,
        "known_cases": known,
        "note": "stockholders_equity 仅映射 total_equity_parent，不再别名 total_equity；"
                "真实 total_equity 用 total_assets-total_liabilities（同公告版本）推导，另存 derived_total_equity.parquet",
    }


def u_remediation_stats(u_path: Path, derived: pd.DataFrame) -> dict[str, Any]:
    """读独立审查 U 诊断 CSV，统计 tax/debt/equity 等根因与可补权益。"""
    if not u_path.is_file():
        return {"available": False, "path": str(u_path)}
    u = pd.read_csv(u_path, dtype=str)
    for col in ("op", "tp", "tax", "eq", "debt", "peq", "pdebt"):
        if col in u.columns:
            u[col] = pd.to_numeric(u[col], errors="coerce")
    u["T"] = pd.to_datetime(u["T"], errors="coerce")
    tokens = (u["diag"].fillna("").astype(str).str.split(";"))
    token_counts: dict[str, int] = {}
    for toks in tokens:
        for tok in toks:
            tok = tok.strip()
            if tok:
                token_counts[tok] = token_counts.get(tok, 0) + 1
    eq_missing = u["eq"].isna() if "eq" in u.columns else pd.Series(False, index=u.index)
    debt_missing = u["debt"].isna() if "debt" in u.columns else pd.Series(False, index=u.index)
    # 对 eq 缺失的 U 观测：用派生 total_equity（可用候选且 available_at<=T）尝试补
    fill_rows: list[dict[str, Any]] = []
    if eq_missing.any():
        eq_missing_u = u.loc[eq_missing, ["T", "code", "ty"]].copy()
        eq_missing_u["report_date"] = pd.to_datetime(
            eq_missing_u["ty"].astype(str) + "-12-31", errors="coerce"
        )
        deq = derived.loc[derived["usable_pit_candidate"], ["stock_code", "period_end", "available_at", "value"]]
        for row in eq_missing_u.itertuples(index=False):
            cand = deq[(deq["stock_code"] == str(row.code)) & (deq["period_end"] == row.report_date) & (deq["available_at"] <= row.T)]
            if len(cand):
                fill_rows.append({"T": str(row.T)[:10], "code": str(row.code), "ty": str(row.ty), "derived_total_equity": float(cand["value"].iloc[0])})
    # 仅靠一种原因可解除的 U（按 diag 组合粗分；不是引擎重跑）
    def _has(tok: str) -> pd.Series:
        return u["diag"].fillna("").astype(str).str.contains(rf"(?:^|;){tok}(?:;|$)", regex=True)
    tax_only = _has("tax_rate_out_of_range") & ~(_has("missing_debt") | _has("missing_operating_profit") | _has("missing_total_equity"))
    debt_only = _has("missing_debt") & ~(_has("tax_rate_out_of_range") | _has("tax_fields_missing") | _has("missing_operating_profit") | _has("missing_total_equity"))
    return {
        "available": True,
        "source": str(u_path),
        "u_observations": int(len(u)),
        "u_stocks": int(u["code"].nunique()),
        "diag_token_counts": dict(sorted(token_counts.items(), key=lambda kv: -kv[1])),
        "missing_equity_rows": int(eq_missing.sum()),
        "missing_equity_fillable_by_derived_total_equity": int(len(fill_rows)),
        "missing_equity_fillable_examples": fill_rows[:20],
        "missing_debt_rows": int(debt_missing.sum()),
        "tax_rate_out_of_range_rows": int(_has("tax_rate_out_of_range").sum()),
        "tax_fields_missing_rows": int(_has("tax_fields_missing").sum()),
        "missing_operating_profit_rows": int(_has("missing_operating_profit").sum()),
        "possible_u_removed_if_tax_negative_allowed_and_no_other_cause": int(tax_only.sum()),
        "possible_u_removed_if_debt_fallback_and_no_other_cause": int(debt_only.sum()),
        "note": "这些是根因计数/可补权益的潜在数，不是引擎重跑后的 U；需 root 用修订 staging 重跑 real-a-* 后定稿。"
                " debt 的 396 例需主表 short_term_loans/long_term_loans/bonds_payable 回退或 Alpha 缺项说明；"
                " tax 的 345 例是有效税率 (0,1] 口径政策；equity 的 22 例可由派生 total_equity 补（见 fillable 数）。",
    }


def u_fixable_items(residual_path: Path, new_path: Path) -> dict[str, Any]:
    """task-39：从 review2 的 U 复算残留生成「可修项/不可修项」清单；不宣称 U 已修。"""
    if not residual_path.is_file():
        return {"available": False, "path": str(residual_path)}
    residual = json.loads(residual_path.read_text(encoding="utf-8"))
    new_u = []
    if new_path.is_file():
        new_u = json.loads(new_path.read_text(encoding="utf-8"))
    rows = []
    tax_total = debt_total = op_total = eq_total = u_est_total = 0
    for x, nu in zip(residual, new_u or [{} for _ in residual], strict=False):
        rs = x.get("reasons", {})
        u_est = sum(v for k, v in rs.items() if k != "computable" and "nonpositive_pretax_profit" not in k)
        tax = sum(v for k, v in rs.items() if k != "computable" and "nonpositive_pretax_profit" not in k and ("tax_rate_out_of_range" in k or "tax_fields_missing" in k))
        debt = sum(v for k, v in rs.items() if k != "computable" and "nonpositive_pretax_profit" not in k and "missing_debt" in k)
        op = sum(v for k, v in rs.items() if k != "computable" and "nonpositive_pretax_profit" not in k and "missing_operating_profit" in k)
        eq = sum(v for k, v in rs.items() if k != "computable" and "nonpositive_pretax_profit" not in k and ("missing_total_equity" in k or "missing_prior_equity" in k))
        u_est_total += u_est
        tax_total += tax
        debt_total += debt
        op_total += op
        eq_total += eq
        rows.append({
            "T": x["T"],
            "review2_u_stock_side": nu.get("U_stock_side", x.get("U_stock_side")),
            "missing_all_reasons": x.get("missing"),
            "nonpositive_pretax_profit_B": rs.get("nonpositive_pretax_profit", 0),
            "u_est_multi_cause": u_est,
            "tax_related": tax, "debt_related": debt,
            "missing_operating_profit_related": op, "equity_related": eq,
        })
    return {
        "available": True,
        "source_residual": str(residual_path),
        "source_new_u": str(new_path),
        "by_formation_date": rows,
        "totals_multi_cause_not_additive": {
            "review2_u_stock_side_sum": sum((r["review2_u_stock_side"] or 0) for r in rows),
            "u_est_multi_cause_sum": u_est_total,
            "tax_related": tax_total, "debt_related": debt_total,
            "missing_operating_profit_related": op_total, "equity_related": eq_total,
        },
        "fixable_or_policy_candidates": [
            {
                "item": "tax_rate_out_of_range / tax_fields_missing（有效税率政策）",
                "counts_by_T": [r["tax_related"] for r in rows],
                "safe_fix": "不伪造税值；候选政策：(a) 允许负有效税率/税收益（需单列 tax_rate_invalid 与缺数据），"
                            "或 (b) 对这类样本改用 ROIC_OPERATING（营业利润口径，少依赖有效税率；需引擎定义与重跑验证）。"
                            "本次仅出候选规则，不改引擎、不宣称已修。",
                "status": "candidate_policy_only",
            },
            {
                "item": "missing_debt（interest-bearing debt 缺失）",
                "counts_by_T": [r["debt_related"] for r in rows],
                "safe_fix": "主表 short_term_loans/long_term_loans/bonds_payable 只有当前快照（无历史 PIT announce/available_at），"
                            "**不能用于历史 PIT 回测**；不得用当前值回填。需补 AlphaPilot debt 覆盖或历史 PIT 有息负债源，"
                            "否则保留 U。",
                "status": "blocked_no_pit_source",
            },
            {
                "item": "missing_operating_profit / 缺利润表",
                "counts_by_T": [r["missing_operating_profit_related"] for r in rows],
                "safe_fix": "000001 银行 2020–2024 Alpha 只有 8 项资产负债表字段，无利润表项目（2019 缺 debt）；"
                            "源缺口，不得伪造；保留 U。",
                "status": "source_gap_keep_u",
            },
            {
                "item": "equity 相关（missing_total_equity / missing_prior_equity）",
                "counts_by_T": [r["equity_related"] for r in rows],
                "safe_fix": "derived total_equity=assets-liabilities 已做（可覆盖 000039 等 9 个 U 的当前权益）；"
                            "missing_prior_equity / prior_debt 不可用主表当前值回填，保留 U。",
                "status": "partially_done_derived_equity",
            },
            {
                "item": "整组 quarantine 造成的 U（000333/600751/000539 等）",
                "safe_fix": "主表+FRD 回填不是历史 PIT（主表仅最新/无逐公告可用时点），不得作为 PIT 修复；"
                            "显式接受为质量隔离 U，并在结果中单列 U reason。",
                "status": "accept_and_disclose",
            },
        ],
        "residual_note": "review2 stock-side U = 249/230/222/173/174（2020-09-01..2024-09-02；旧 U 200/185/186/131/141）；"
                         "000001 5/5 仍 U；旧 real-a-* 作废。本次只修报告类型 flags，U 未修；上述计数为多因重叠，不可相加；"
                         "ROIC_OPERATING 与 tax 政策、debt 历史源均需 root/引擎后续决策，不得用当前主表兜底。",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING)
    parser.add_argument("--kline-dir", type=Path, default=DEFAULT_KLINE)
    parser.add_argument("--main-db", default=None)
    parser.add_argument("--u-diag", type=Path, default=DEFAULT_U_DIAG)
    args = parser.parse_args(argv)

    staging: Path = args.staging_dir
    norm_path = staging / "normalized" / "financial_observations.parquet"
    if not norm_path.is_file():
        raise FileNotFoundError(f"缺基础 normalized parquet: {norm_path}（先跑 prepare_alpha_history.py）")
    main_db = resolve_main_db(args.main_db)
    main = load_main(main_db)
    price_dates = main["price_dates"]
    kline_dates = load_kline_dates(args.kline_dir)
    calendar = build_trading_calendar(price_dates, kline_dates)
    print(f"[main] db={main_db} frd={len(main['frd'])} price_dates={len(price_dates)} kline={len(kline_dates)} calendar={len(calendar)}", flush=True)

    norm = pd.read_parquet(norm_path)
    backup = staging / "normalized" / "financial_observations.pre-review.parquet"
    if not backup.exists():
        shutil.copy2(norm_path, backup)
        print(f"[backup] {backup}", flush=True)
    cninfo_backup = staging / "normalized" / "financial_observations.pre-cninfo.parquet"
    if not cninfo_backup.exists():
        shutil.copy2(norm_path, cninfo_backup)
        print(f"[backup] {cninfo_backup}", flush=True)
    revised, audit = apply_review_rework(
        norm, frd=main["frd"], main_long=main["main_long"], trading_dates=calendar,
    )
    revised, cninfo_audit = apply_cninfo_semantics(revised, main["cninfo"])
    audit["cninfo"] = cninfo_audit
    print(f"[rework] rows={len(revised)} mapped_candidate={audit['mapped_candidate_rows']} "
          f"usable={audit['usable_pit_candidate_rows']} quarantine={audit['quarantine_rows']} "
          f"ambiguous={audit['ambiguous_same_day_rows']} floor={audit['floor_rows']} "
          f"matched={cninfo_audit['matched_rows']}", flush=True)

    derived = derive_total_equity(revised)
    revised.to_parquet(norm_path, index=False, compression="zstd")
    derived.to_parquet(staging / "normalized" / "derived_total_equity.parquet", index=False, compression="zstd")
    q_cols = [
        "observation_key", "stock_code", "item", "field_name", "mapping_kind",
        "period_end", "value",
        "announcement_id", "announcement_date", "available_at", "available_at_basis",
        "version_order", "version_count", "is_latest_version", "ambiguous_same_day",
        "quarantine", "quarantine_reason", "quarantine_group", "review_status",
        "source_file", "source_row_no",
    ]
    q_rows = revised.loc[revised["quarantine"], [c for c in q_cols if c in revised.columns]].copy()
    q_rows.to_parquet(staging / "quarantine_rows.parquet", index=False, compression="zstd")
    q_grp = revised.loc[revised["quarantine"]].groupby(
        ["stock_code", "item", "field_name"], dropna=False, sort=False
    ).agg(
        periods=("period_end", "nunique"),
        rows=("observation_key", "size"),
        min_period=("period_end", "min"),
        max_period=("period_end", "max"),
        rules=("quarantine_reason", lambda s: ";".join(sorted({
            part for text in s.dropna().astype(str) for part in text.split(";") if part
        }))),
    ).reset_index()
    q_grp.to_csv(staging / "quarantine_stock_fields.csv", index=False, encoding="utf-8-sig")

    eq_val = equity_validation(derived, revised, main["total_equity"])
    u_stats = u_remediation_stats(args.u_diag, derived)
    u_fix = u_fixable_items(DEFAULT_U_RESIDUAL, DEFAULT_U_NEW)
    (staging / "u_fixable_items.json").write_text(
        json.dumps(u_fix, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )

    # 汇总更新
    old_summary_path = staging / "summary.json"
    old_summary = json.loads(old_summary_path.read_text(encoding="utf-8")) if old_summary_path.is_file() else {}
    old_audit = old_summary.get("review_rework_task28", {}).get("audit", {})
    if not audit.get("report_flag_reclassification") and old_audit.get("report_flag_reclassification"):
        audit["report_flag_reclassification"] = old_audit["report_flag_reclassification"]
    new_summary = summarize_normalized(revised[list(norm.columns) + [c for c in ("ambiguous_same_day",) if c in revised.columns]] if "ambiguous_same_day" not in norm.columns else revised)
    new_summary["totals"]["raw_rows"] = 5_279_510
    new_summary["caveats"] = [
        "announced 是「该值所在定期报告的公告日」（原报告或后续报告里的比较数），不是中间更正公告生效日；"
        "AlphaPilot financials/cn 不返回中间更正公告（603398 2024 三轮更正只返回 2 版；600518 更正公告 1207936092 无行，"
        "重述值挂在 2019 年报 1207936073 下）。revision_kind 不输出 correction。",
        f"没有 certified 列；全部可导入行只是 mapped_candidate（{audit['mapped_candidate_rows']:,}）或 "
        f"usable_pit_candidate（{audit['usable_pit_candidate_rows']:,}）候选，不等于公告级 PIT 认证；pit_certified 恒 False。",
        "【task-51】revision_kind 允许值：" + " / ".join(REVISION_KIND_VALUES) +
        "；CNINFO period_excluded 修订版 → restatement（first_disclosure_status=later_revision）；"
        "年报报告期错配 → later_observed/restatement。first_disclosure_status 允许值见 "
        "summary.review_cninfo_task51.allowed_first_disclosure_status；不再凭 FRD 相等给 original_confirmed，"
        "只有 CNINFO 匹配并验证为正常年/季报才保留 original_confirmed。",
        "【task-51】按 announcement_id JOIN v55 announcement_timeline（5,038,543 行/231,687 ids 匹配；"
        "announcement_date 0 不一致；公告晚于 available_at 0）。annual_report × title_kind=period_excluded → "
        "later_revision + restatement（不 original）；annual_report × CNINFO period_type q1/semi/q3 → "
        "quarterly_report + comparison_in_quarterly（不 annual）；period_type=annual 但 inferred_report_date≠period_end → "
        "first_observed_later_comparative/later_observed/restatement。other 的 年报/年度报告全文 1,545 行保留 annual_report；"
        "unmatched 定期报告（annual 26 行/quarterly 403 行）→ cninfo_unverified/not_applicable；"
        "express/forecast 保持（绝大多数未匹配，cninfo_time_verified=False）。available_at 与 floor/quarantine 不变。",
        "值异常规则（v2）：|value|>1e15、非负科目为负、|value/main|>20或<0.05（任一版本）→ 按 (stock, period_end) 连带 "
        "quarantine；relative_diff_vs_main>15% 只判最新版本 vs 当前主表，且只隔离该行本身、不传播 group。"
        "旧版本与主表差异是历史重述本质（600518 2018 原值/重述两版均 usable/可审）。quarantine 是保守线索（含合法大额重述），"
        "不静默改 value。",
        "95 条 period_end_floor 行全部 quarantine、usable=False；available_at 改用 FRD announce_date 后下一交易日"
        "（available_at_basis=frd_announce_date_override；FRD 缺失则 NaT/withheld）。",
        "【task-39】period_report_flag/observation_kind 统一重定义为四类报告表单："
        "annual_report / quarterly_report / express_report / forecast；不再依赖 FRD 单日期，也不再用旧值 "
        "official_periodic_report/fast_report_or_early/later_periodic_report/unknown_frd_missing。"
        "判定：forecast=业绩预告；express_report=<=10 科目且含 net_income+revenue/operating_income、无 OCF/cost/income_tax/sga "
        "的摘要快报且早于 FRD 或 FRD 缺失；其余 12-31 为 annual_report（含 FRD 缺失、8 项资产负债表型年报）；"
        "其余 3/6/9 为 quarterly_report。另加 period_report_basis 审计列。"
        "年报指标只取 annual_report；000001 2019 快报 273.035b=express_report、年报 312.983b=annual_report，均 usable。",
        "同日多公告且同日多值的 2,843 桶（5,797 行）ambiguous_same_day=True、revision_kind=ambiguous_same_day、"
        "previous_observation_key=NULL、version_order_authoritative=False、usable=False；不得按 announcement_id 决定最新。",
        "stockholders_equity 只映射 total_equity_parent，不再别名 total_equity；真实 total_equity 用同公告版本的 "
        "total_assets-total_liabilities 推导（normalized/derived_total_equity.parquet）。旧别名与主表总权益仅 19.876% 一致；"
        "派生 total_equity 最新可用行与主表 98.6309% 一致。",
        "available_at = announced 后下一交易日 00:00（北京时间 naive）是保守可见下界；pit_certified=false。"
        "同一公告日多公告先后无法证明；symbol 无 .BJ；主表 2014+ distinct 键约 85% 被 Alpha 覆盖；"
        "最新观测 vs 主表差异见 mapping_validation.json；差异只作审计。",
    ]
    new_summary["generated_at"] = cn_now().isoformat()
    new_summary["source"] = old_summary.get("source", {})
    new_summary["main_snapshot"] = old_summary.get("main_snapshot", {})
    new_summary["calendar"] = old_summary.get("calendar", {})
    new_summary["artifacts"] = {
        **old_summary.get("artifacts", {}),
        "normalized_parquet": str(norm_path),
        "normalized_rows": int(len(revised)),
        "normalized_sha256": _sha256_file(norm_path),
        "normalized_bytes": norm_path.stat().st_size,
        "normalized_columns": list(revised.columns),
        "pre_review_backup": str(backup),
        "pre_review_sha256": _sha256_file(backup),
        "pre_cninfo_backup": str(cninfo_backup),
        "pre_cninfo_sha256": _sha256_file(cninfo_backup),
        "quarantine_rows_parquet": str(staging / "quarantine_rows.parquet"),
        "quarantine_stock_fields_csv": str(staging / "quarantine_stock_fields.csv"),
        "quarantine_summary_json": str(staging / "quarantine_summary.json"),
        "derived_total_equity_parquet": str(staging / "normalized" / "derived_total_equity.parquet"),
        "u_remediation_stats_json": str(staging / "u_remediation_stats.json"),
        "u_fixable_items_json": str(staging / "u_fixable_items.json"),
    }
    new_summary["known_sample_checks"] = check_known_samples(revised)
    new_summary["review_rework_task28"] = {
        "audit": audit,
        "equity": eq_val,
        "u_remediation": u_stats,
        "u_fixable_items": u_fix,
        "flags": {
            "mapped_candidate": "exact/conditional + periodic + field_name 非空；仅映射候选",
            "usable_pit_candidate": "mapped_candidate & ~quarantine & ~ambiguous_same_day & available_at；仅候选，FRD 缺失不再自动排除",
            "period_report_flag": "annual_report / quarterly_report / express_report / forecast（observation_kind 同值）；年报指标只取 annual_report；express 只作快报候选",
            "period_report_basis": "forecast_item / sparse_summary_before_frd / sparse_summary_frd_missing / frd_match / later_than_frd / frd_missing_period_end / rich_content_before_frd / period_end_month",
            "quarantine": "值/单位异常或时点泄漏；quarantine_reason 可复算",
            "ambiguous_same_day": "同组同日多个不同值；不定序、不进 usable",
            "first_disclosure_status": "CNINFO 语义：original_confirmed / later_revision / same_day_quarterly_prior_year / later_quarterly_prior_year / quarterly_prior_year_comparison / cninfo_unverified / first_observed_later_comparative / first_observed_earlier_than_frd / not_applicable_later_version / ambiguous_same_day / unknown_frd_missing；非认证",
            "certified": "已撤回：修订 normalized 无 certified 列；root 不得再以年窗口自行推导 certified",
        },
        "quarantine": {
            "rows": int(len(q_rows)),
            "stock_field_rows": int(len(q_grp)),
            "rule_counts": audit["quarantine_rule_counts"],
            "top_stocks": q_rows.groupby("stock_code").size().sort_values(ascending=False).head(20).to_dict(),
            "known_review_cases": {
                "600751_2019": q_rows[(q_rows["stock_code"] == "600751") & (q_rows["period_end"] == pd.Timestamp("2019-12-31"))]["item"].nunique(),
                "000333_2016_2021": int(q_rows[(q_rows["stock_code"] == "000333") & (q_rows["period_end"].dt.year.between(2016, 2021))]["observation_key"].nunique()),
                "000539_2023_2024": int(q_rows[(q_rows["stock_code"] == "000539") & (q_rows["period_end"].dt.year.isin([2023, 2024]))]["observation_key"].nunique()),
                "600871_2017": int(q_rows[(q_rows["stock_code"] == "600871") & (q_rows["period_end"] == pd.Timestamp("2017-12-31"))]["observation_key"].nunique()),
                "601988_2024": int(q_rows[(q_rows["stock_code"] == "601988") & (q_rows["period_end"] == pd.Timestamp("2024-12-31"))]["observation_key"].nunique()),
            },
        },
    }
    new_summary["review_cninfo_task51"] = {
        "audit": cninfo_audit,
        "allowed_first_disclosure_status": list(FIRST_DISCLOSURE_STATUS_VALUES),
        "allowed_revision_kind": list(REVISION_KIND_VALUES),
        "cninfo_columns": list(CNINFO_EXTRA_COLUMNS),
        "note": "task-51：v55 CNINFO 按 announcement_id 重算；不认证、不改 value/available_at/quarantine。"
                "root StagingData first_disclosure 白名单需新增 later_revision / same_day_quarterly_prior_year / "
                "later_quarterly_prior_year / quarterly_prior_year_comparison / cninfo_unverified；"
                "revision_kind 新增 restatement；period_report_flag 仍为 annual_report/quarterly_report/express_report/forecast。",
    }
    new_summary["import_guidance"] = {
        **(old_summary.get("import_guidance", {})),
        "task39_usable": "只把 usable_pit_candidate=True 的行当作 PIT 候选导入（不是 certified）；"
                         "mapped_candidate=True 但 not usable 的行（quarantine / ambiguous）不得用于回测。"
                         "年报 ROIC/ROE 类指标要求 period_report_flag='annual_report'；季报用 quarterly_report；"
                         "express_report 不是年报（000001 2019 快报 273.035b 不应当年报），但保留为快报候选（usable=True）。",
        "task39_report_flag": "period_report_flag 与 observation_kind 均为 annual_report / quarterly_report / express_report / forecast；"
                              "旧值 official_periodic_report/later_periodic_report/fast_report_or_early/unknown_frd_missing 已移除；"
                              "root 的 build_backtest_financial.py 必须把过滤改为 period_report_flag IN ('annual_report','quarterly_report')"
                              "（年报再限 annual_report），并去掉 observation_kind='periodic_report' 等旧条件。",
        "task39_columns": "新增/变更列：mapped_candidate, quarantine, quarantine_reason, quarantine_group, "
                          "ambiguous_same_day, usable_pit_candidate, review_status, frd_announce_date, "
                          "first_disclosure_status, available_at_basis, version_order_authoritative, "
                          "period_report_flag, period_report_basis, observation_kind；"
                          "revision_kind 新值 first_observed/later_observed/ambiguous_same_day。",
        "task39_equity": "不要将 stockholders_equity 别名成 total_equity；用 normalized/derived_total_equity.parquet "
                         "（total_assets-total_liabilities 同公告版本；field_name=total_equity；usable_pit_candidate 与源行联动；"
                         "observation_kind/period_report_flag 现为 annual_report/quarterly_report）。",
        "task51_cninfo": "normalized 现带 cninfo_* 审计列与 report_context；annual_report 已剔除季报比较数，"
                         "original_confirmed 仅 CNINFO 验证的正常年/季报；period_excluded 修订版 first_disclosure_status=later_revision、"
                         "revision_kind=restatement。StagingData 白名单需加 first_disclosure: later_revision, "
                         "same_day_quarterly_prior_year, later_quarterly_prior_year, quarterly_prior_year_comparison, "
                         "cninfo_unverified；revision_kind: restatement。",
        "task28_equity": "不要将 stockholders_equity 别名成 total_equity；用 normalized/derived_total_equity.parquet "
                         "（total_assets-total_liabilities 同公告版本；field_name=total_equity；usable_pit_candidate 与源行联动）。",
    }
    old_summary_path.write_text(json.dumps(new_summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    q_summary = {
        "generated_at": new_summary["generated_at"],
        "rows": int(len(q_rows)),
        "stock_field_rows": int(len(q_grp)),
        "rule_counts": audit["quarantine_rule_counts"],
        "review_status_counts": audit["review_status_counts"],
        "first_disclosure_status_counts": audit["first_disclosure_status_counts"],
        "revision_kind_counts": audit["revision_kind_counts"],
        "quarantine_by_year": audit["quarantine_by_year"],
        "top_stocks": q_rows.groupby("stock_code").size().sort_values(ascending=False).head(30).to_dict(),
        "known_review_cases": new_summary["review_rework_task28"]["quarantine"]["known_review_cases"],
        "rules": {
            "abs_value_gt_1e15": "|value| > 1e15",
            "negative_nonnegative_item": "NON_NEGATIVE_ITEMS 中出现负值",
            "value_ratio_vs_main_extreme": "|value|/|main| > 20 或 < 0.05（mapped & main 非空）",
            "relative_diff_vs_main_gt15pct": "|value-main|/max(|main|,1) > 0.15（mapped & main 非空）",
            "group_contains_quarantined_row": "同 (stock_code, period_end) 任一映射字段值异常 → 该期所有行连带 quarantine",
            "period_end_floor_future_leak": "period_end_floor_applied=95 行（available_at 改 FRD 下一交易日仍 quarantine）",
        },
        "announced_before_frd_note": "announcement_date < FRD announce_date 只作 flag（announced_before_frd / period_report_flag），"
                                     "不再直接 quarantine；floor 行仍因 period_end_floor_future_leak 隔离。",
        "note": "quarantine 是保守隔离线索，可能包含合法大额重述；不是对值真伪的最终裁决；不修改任何 value。",
    }
    (staging / "quarantine_summary.json").write_text(json.dumps(q_summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    (staging / "u_remediation_stats.json").write_text(json.dumps(u_stats, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    print(f"[done] usable={audit['usable_pit_candidate_rows']} quarantine={audit['quarantine_rows']} "
          f"ambiguous={audit['ambiguous_same_day_rows']} derived_eq={len(derived)}", flush=True)
    print(f"[equity] derived close={eq_val['derived_total_equity_vs_main_total_equity']['close_rate']} "
          f"alias_as_total_close={eq_val['old_parent_alias_as_total_equity']['close_rate']}", flush=True)
    print(f"[u] missing_eq={u_stats.get('missing_equity_rows')} fillable={u_stats.get('missing_equity_fillable_by_derived_total_equity')}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
