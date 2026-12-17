"""用 AlphaPilot 真实分红日期修复 DB placeholder 除权日，并评估 alpha_only 现金事件升级。

背景（2026-12-18 task-47）：
- `actions-alpha-overlay.parquet` 中 4,085 行 status=quarantined 且 flags=placeholder_ex_date：
  DB xdxr 缺真实除权日，只留下报告期末占位（12-31 3,843；06-30 242；cash>0 4,084）。这些行永不应用，
  但只要落入持仓窗口 (entry, exit] 就使 AB 收益 UNPROVABLE。
- AlphaPilot `dividends/cn`（2015+）有真实除权日 date、金额 dividend、实施公告日 announce_date、公告 ID announcement。
  对每个 placeholder 按 **(stock_code, cash_per_share, 年份±1)** 匹配 Alpha 原始分红记录：

  规则（全部满足才改，绝不猜日期）：
  1. 同 stock_code（Alpha symbol 去掉 .SZ/.SS 后缀）；
  2. Alpha 真实除权日 `date` 在 placeholder 日期所在自然年 ±1 内，且 **date >= placeholder 日期**（12-31 占位→次年；
     不允许把占位日匹配到更早年份的同金额分红）；
  3. 每股现金金额一致：`abs(alpha.dividend - placeholder.cash_per_share) <= 1e-6`（实测 663 个候选全部 ≤5e-7）；
  4. Alpha 候选键 `(stock, alpha_date)` **未被已有真实 DB 事件占用**（real_keys；不含 alpha_only 行）；
  5. 该 placeholder 的可用候选 **唯一**（=1）；且该 Alpha 候选 key 全局只被 **1 个 placeholder** 认领
     （两个 placeholder 同时命中同一 Alpha 行 → 全部留 quarantine，不做任意分配）；
  6. 目标 key 必须是已有的 `alpha_only` provisional 行（实测全部命中 alpha_only；placeholder 与 Alpha-only 是同一笔分红：
     DB 占位提供了金额/年度，Alpha 提供真实除权日+公告；合并成一行，不重复计数）；
  7. 目标行**没有送转**（Alpha-only 拆股 share 未核实）→ status→complete、去掉 alpha_only/alpha_cash_added flags、
     加 `resolved_placeholder_from_alpha_dividend`；若目标行还有 Alpha-only 拆股（96 行）→ 现金日期合入但 status 保持
     provisional（拆股仍仅 Alpha 单源未核实），保留 alpha_only/alpha_split_added 并加 resolved flag；
  8. **2015 前 placeholder 不修**：`min_placeholder_year=2015`（默认；2,238 行 orig_year<2015 全部留 quarantine；
     其中 2014-12-31 的 116 个在 2015 Alpha 有唯一精确匹配——属 ±1 窗口的年度分红，默认遵循“2015前留 quarantine”规则，
     可用 `--min-placeholder-year 2014` 显式启用；2014 前无 Alpha 数据，只能留 quarantine/其它源）；
  9. 多候选 / 金额不符 / 无候选 / 候选已被真实事件占用 / 共享候选全部保持 quarantined + 原 placeholder_ex_date flag，
     写 audit 列与 `placeholder_resolution.parquet`；不修改 event_date。

- `alpha_only` 873 行（DB 无事件、Alpha 独有）评估/升级（`--no-alpha-only-upgrade` 可关闭）：
  * 已被 placeholder 唯一匹配合并的 541 行：445 现金-only → complete（DB 金额+年度 × Alpha 日期/公告 两源互证）；
    96 含 Alpha-only 拆股 → provisional（拆股未核实）。
  * 其余 332 行：244 现金-only、88 含送转（49 纯拆股 + 39 现金+拆股）。
    - 现金-only 且 Alpha 原始行证据完整：`abs(alpha_D-cash)<=1e-6`、announce_date/announcement 非空、
      `0 <= (ex_date - announce_date).days <= 30`（实测 242 行满足）→ status→complete、去 alpha_only/alpha_cash_added、
      加 `resolved_alpha_only_cash_from_alpha_dividend`。**注意：这是 Alpha 单源证据（真实除权日+实施公告日/ID），
      无 DB/第二源交叉确认**；root 若只接受两源互证，可用 `--no-alpha-only-upgrade` 或按 flags 过滤回 provisional。
    - 2 行公告日晚于除权日（002772 2017-02-20 announce 2017-03-23；300042 2023-06-02 announce 2023-06-08）→ 留 provisional（避免 lookahead）。
    - 含送转 88 行 → 留 provisional（拆股未核实）。
  * 与 DB 冲突 flagged 的 alpha_only 不存在（alpha_only 定义即 DB 无事件）；冲突行（alpha_cash_conflict / alpha_split_conflict）
    不动，保持 provisional。

- `alpha_cash_missing` / `share_reform_suspected` / `restructuring_suspected` / provisional none 781 等 **不猜、不动**。

输出 `actions-return-alpha-staging/resolved/`：
  actions_ledger_resolved.parquet（原 39 列 + resolution audit 列，65,178 行 = 65,719 - 541 合并移除的 placeholder 行）
  placeholder_resolution.parquet（4,085 全部 placeholder 的候选/结果审计）
  resolution_pairs.parquet（541 合并对）、alpha_only_evaluation.parquet、yearly_event_counts.parquet、
  ab_subset_impact_estimate.json（现有 real-ab-stockonly-subset-v3-tr.json 子集复算估计）、
  resolution_summary.json、sample_600068.json、README.md。

只读现有 staging/Alpha 原始数据；不改正式库/shared/schema/docs；仅写 planning 本脚本/tests 与
corporate_actions.FLAG_ORDER（新增 2 个 flag 排序）。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

BASE = _REPO_ROOT / ".planning" / "2026-12-17-backtest-completion"
DEFAULT_OVERLAY = BASE / "actions-return-alpha-staging" / "actions-alpha-overlay.parquet"
DEFAULT_ALPHA = BASE / "alpha-opendata" / "dividends" / "cn.parquet"
DEFAULT_OUT = BASE / "actions-return-alpha-staging" / "resolved"
DEFAULT_AB_RESULT = BASE / "real-ab-stockonly-subset-v3-tr.json"

CASH_MATCH_TOL = 1e-6
YEAR_WINDOW = 1
DEFAULT_MIN_PLACEHOLDER_YEAR = 2015
ANNOUNCE_MAX_GAP_DAYS = 30
DEFAULT_MIN_EVENT_YEAR = 2015
DEFAULT_LEDGER_NAME = "actions_ledger_resolved_strict.parquet"
LENIENT_LEDGER_NAME = "actions_ledger_resolved.parquet"
FLAG_PLACEHOLDER = "placeholder_ex_date"
FLAG_RESOLVED_PLACEHOLDER = "resolved_placeholder_from_alpha_dividend"
FLAG_RESOLVED_ALPHA_ONLY = "resolved_alpha_only_cash_from_alpha_dividend"
ALPHA_SOURCE = "AlphaPilot dividends/cn: date,dividend,announce_date,announcement"
AUDIT_COLS = [
    "resolution_rule",
    "resolution_status",
    "resolution_after_status",
    "resolution_source",
    "resolution_evidence",
    "resolution_before_status",
    "resolution_before_event_date",
    "resolution_placeholder_original_date",
    "resolution_match_date",
    "resolution_candidate_count",
    "resolution_amount_match_count",
    "resolution_best_amount_diff",
    "resolution_note",
]


def _date(value: Any) -> dt.date | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = str(value).strip()
    if not text or text.lower() in {"nat", "nan", "none"}:
        return None
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        return None


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(out) or math.isinf(out):
        return None
    return out


def _flags(row: Any) -> list[str]:
    raw = row.get("flags")
    if raw is None or (isinstance(raw, float) and math.isnan(raw)):
        return []
    return [f for f in str(raw).split(";") if f]


def _norm_overlay(overlay: pd.DataFrame) -> pd.DataFrame:
    c = overlay.copy()
    for col in ("div_dividend_per_share", "div_stock_dividend", "div_transfer_share", "dividend_source", "xdxr_fenhong", "xdxr_songzhuangu",
                "quarantine_reason", "alpha_announce_date", "alpha_pay_date", "alpha_announcement", "alpha_D", "alpha_match", "overlay_action",
                "sources", "event_source"):
        if col not in c.columns:
            c[col] = None
    for col in AUDIT_COLS:
        c[col] = None
    for col in ("event_date", "announcement_date", "funding_announce_date", "funding_list_date", "alpha_announce_date", "alpha_pay_date"):
        if col in c.columns:
            c[col] = c[col].map(_date)
    c["status"] = c["status"].fillna("").astype(str)
    c["flags"] = c["flags"].fillna("").astype(str)
    c["event_date"] = c["event_date"].map(_date)
    c["stock_code"] = c["stock_code"].astype(str)
    return c


def _norm_alpha(alpha: pd.DataFrame) -> pd.DataFrame:
    a = alpha.copy()
    a["code"] = a["symbol"].astype(str).str.split(".").str[0]
    a["ex_date"] = a["date"].map(_date)
    a["announce_dt"] = a["announce_date"].map(_date)
    a["pay_dt"] = a["pay_date"].map(_date)
    a["dividend"] = pd.to_numeric(a["dividend"], errors="coerce").fillna(0.0)
    a["announcement"] = a["announcement"].astype(str)
    a = a.dropna(subset=["code", "ex_date"])
    a["ex_year"] = a["ex_date"].map(lambda d: d.year).astype(int)
    return a


def _fmt_date(d: dt.date | None) -> str | None:
    return d.isoformat() if d is not None else None


def resolve_ledger(
    overlay: pd.DataFrame,
    alpha_dividends: pd.DataFrame,
    *,
    min_placeholder_year: int = DEFAULT_MIN_PLACEHOLDER_YEAR,
    min_event_year: int = DEFAULT_MIN_EVENT_YEAR,
    cash_match_tol: float = CASH_MATCH_TOL,
    year_window: int = YEAR_WINDOW,
    announce_max_gap_days: int = ANNOUNCE_MAX_GAP_DAYS,
    upgrade_alpha_only_cash: bool = False,
) -> dict[str, Any]:
    """核心纯函数：匹配/合并/升级，返回 resolved + 审计表 + summary。"""
    c = _norm_overlay(overlay)
    a = _norm_alpha(alpha_dividends)
    c_before = c.copy()
    original_n = len(c)
    original_status_counts = c["status"].value_counts().to_dict()
    f0 = c["flags"].fillna("").astype(str)
    alpha_only_mask = f0.str.contains("alpha_only")
    placeholder_mask = (c["status"] == "quarantined") & f0.str.contains(FLAG_PLACEHOLDER)

    # 已有真实事件（非 alpha_only、非 quarantined）占用的 (code,date)；这些 key 上的 Alpha 行不再作为 placeholder 候选。
    real_mask = (~alpha_only_mask) & (c["status"] != "quarantined")
    real_keys = {(str(r.stock_code), _date(r.event_date)) for r in c[real_mask].itertuples(index=False)}
    ao_index = {(str(r.stock_code), _date(r.event_date)): idx for idx, r in c[alpha_only_mask].iterrows()}

    alpha_by_code: dict[str, pd.DataFrame] = {code: grp.sort_values("ex_date").reset_index(drop=True) for code, grp in a.groupby("code")}

    # ── 1) placeholder 候选分类 ─────────────────────────────────────
    ph_idx = c.index[placeholder_mask].tolist()
    ph_info: dict[int, dict[str, Any]] = {}
    claims: Counter[tuple[str, dt.date]] = Counter()
    for idx in ph_idx:
        row = c.loc[idx]
        code = str(row["stock_code"])
        orig = _date(row["event_date"])
        cash = _num(row["cash_per_share"])
        cash = 0.0 if cash is None else cash
        grp = alpha_by_code.get(code)
        win = grp[(grp["ex_year"] >= orig.year - year_window) & (grp["ex_year"] <= orig.year + year_window) & (grp["ex_date"] >= orig)] if grp is not None else pd.DataFrame(columns=a.columns)
        amt = win[(win["dividend"] - cash).abs() <= cash_match_tol] if len(win) else win
        avail = [r for r in amt.itertuples(index=False) if (code, r.ex_date) not in real_keys] if len(amt) else []
        for r in avail:
            claims[(code, r.ex_date)] += 1
        best = None
        if len(win):
            diffs = (win["dividend"] - cash).abs()
            best = float(diffs.min())
        ph_info[idx] = {
            "idx": idx, "stock_code": code, "orig_date": orig, "orig_year": orig.year, "md": orig.strftime("%m-%d"),
            "cash": cash, "window_count": int(len(win)), "amount_match_count": int(len(amt)), "best_diff": best,
            "avail": avail, "real_used": max(0, int(len(amt)) - len(avail)),
        }

    # ── 2) 处理 placeholder：唯一 1:1 匹配 → 与目标 alpha_only 合并；其余保持 quarantine ──
    ph_audit: list[dict[str, Any]] = []
    pairs: list[dict[str, Any]] = []
    resolved_target_keys: set[tuple[str, dt.date]] = set()
    drop_idx: list[int] = []
    unresolved_counts: Counter[str] = Counter()

    for idx in ph_idx:
        info = ph_info[idx]
        row = c.loc[idx]
        code, orig, cash = info["stock_code"], info["orig_date"], info["cash"]
        avail: list[Any] = info["avail"]
        target_key: tuple[str, dt.date] | None = None
        match_date: dt.date | None = None
        alpha_row = None
        reason = ""
        if cash <= 0:
            reason = "unresolved_zero_cash"
        elif info["orig_year"] < min_placeholder_year:
            reason = "unresolved_pre_2015_no_alpha_dividend"
        elif info["window_count"] == 0:
            reason = "unresolved_no_alpha_candidate_in_year_window"
        elif info["amount_match_count"] == 0:
            reason = "unresolved_amount_mismatch"
        elif len(avail) == 0:
            reason = "unresolved_candidate_already_used_by_real_event"
        elif len(avail) > 1:
            reason = "unresolved_multi_candidate"
        elif claims[(code, avail[0].ex_date)] > 1:
            reason = "unresolved_shared_candidate_ambiguous"
        else:
            ar = avail[0]
            key = (code, ar.ex_date)
            if key[1].year < min_event_year:
                reason = "unresolved_match_before_2015_gate"
            elif key not in ao_index:
                reason = "unresolved_target_not_alpha_only"
            else:
                target_key = key
                match_date = ar.ex_date
                alpha_row = ar

        if reason:
            unresolved_counts[reason] += 1
            ph_audit.append({
                "stock_code": code, "placeholder_event_date": orig, "placeholder_year": info["orig_year"], "placeholder_md": info["md"],
                "cash_per_share": cash, "window_candidate_count": info["window_count"], "amount_match_count": info["amount_match_count"],
                "best_amount_diff": info["best_diff"], "available_candidate_count": len(avail), "shared_candidate": False,
                "resolved": False, "resolution_status": reason, "resolution_after_status": "quarantined",
                "match_date": None, "alpha_dividend": None, "amount_diff": None, "alpha_announce_date": None,
                "alpha_announcement": None, "target_had_share": False,
                "note": "保留 quarantined/placeholder_ex_date，不猜日期",
            })
            # 写回 ledger 的 audit
            c.at[idx, "resolution_rule"] = "placeholder_quarantine_kept"
            c.at[idx, "resolution_status"] = reason
            c.at[idx, "resolution_after_status"] = "quarantined"
            c.at[idx, "resolution_source"] = ALPHA_SOURCE
            c.at[idx, "resolution_candidate_count"] = info["window_count"]
            c.at[idx, "resolution_amount_match_count"] = info["amount_match_count"]
            c.at[idx, "resolution_best_amount_diff"] = info["best_diff"]
            c.at[idx, "resolution_note"] = "保留 quarantined/placeholder_ex_date，不猜日期；reason=" + reason
            continue

        # 命中：目标必须为 alpha_only 行
        tidx = int(ao_index[target_key])
        target = c.loc[tidx]
        before_status = str(target.get("status"))
        before_event_date = _date(target.get("event_date"))
        tflags = _flags(target)
        t_has_share = (_num(target.get("bonus_per_share")) or 0.0) + (_num(target.get("transfer_per_share")) or 0.0) > 0
        ann = alpha_row.announce_dt if alpha_row is not None else _date(target.get("alpha_announce_date"))
        ann_id = str(alpha_row.announcement) if alpha_row is not None else str(target.get("alpha_announcement") or "")
        amount_diff = abs(float(alpha_row.dividend) - cash)
        new_flags = list(tflags)
        if FLAG_RESOLVED_PLACEHOLDER not in new_flags:
            new_flags.append(FLAG_RESOLVED_PLACEHOLDER)
        if t_has_share:
            # 现金日期已由 DB 占位金额 + Alpha 真实日期互证，但 Alpha-only 拆股仍未核实 → 保持 provisional。
            after_status = "provisional"
            res_status = "placeholder_cash_resolved_share_unverified"
            rule = "unique_alpha_amount_match_merge_share_unverified"
        else:
            new_flags = [f for f in new_flags if f not in {"alpha_only", "alpha_cash_added"}]
            if FLAG_RESOLVED_PLACEHOLDER not in new_flags:
                new_flags.append(FLAG_RESOLVED_PLACEHOLDER)
            after_status = "complete"
            res_status = "resolved_placeholder_from_alpha_dividend"
            rule = "unique_alpha_amount_match_merge"
        evidence = {
            "matched_alpha_date": _fmt_date(match_date), "alpha_dividend": float(alpha_row.dividend), "cash_placeholder": cash,
            "amount_diff": round(amount_diff, 9), "alpha_announce_date": _fmt_date(ann), "alpha_announcement": ann_id,
            "target_key": [code, _fmt_date(match_date)], "target_had_share": t_has_share,
            "candidate_count": int(info["window_count"]), "amount_match_count": int(info["amount_match_count"]),
            "candidates": [{"ex_date": _fmt_date(r.ex_date), "dividend": float(r.dividend), "announce_date": _fmt_date(r.announce_dt), "announcement": str(r.announcement)} for r in avail],
        }
        # 合并更新目标行
        c.at[tidx, "cash_per_share"] = cash  # DB 占位金额为主值（与 Alpha 金额差 <=1e-6）
        c.at[tidx, "div_dividend_per_share"] = cash
        c.at[tidx, "dividend_source"] = "db_quarantine+alpha"
        c.at[tidx, "announcement_date"] = ann
        if _date(target.get("alpha_announce_date")) is None and ann is not None:
            c.at[tidx, "alpha_announce_date"] = ann
        c.at[tidx, "event_source"] = "alpha+db_quarantine"
        c.at[tidx, "overlay_action"] = "merge_placeholder_cash_resolved"
        sources = str(target.get("sources") or "")
        if "db_quarantine" not in sources:
            sources = (sources + ";" if sources else "") + "db_quarantine=cash_placeholder"
        c.at[tidx, "sources"] = sources
        c.at[tidx, "flags"] = ";".join(new_flags)
        c.at[tidx, "status"] = after_status
        c.at[tidx, "resolution_rule"] = rule
        c.at[tidx, "resolution_status"] = res_status
        c.at[tidx, "resolution_after_status"] = after_status
        c.at[tidx, "resolution_source"] = ALPHA_SOURCE + ";db_quarantine:placeholder_cash"
        c.at[tidx, "resolution_evidence"] = json.dumps(evidence, ensure_ascii=False, default=str)
        c.at[tidx, "resolution_before_status"] = before_status
        c.at[tidx, "resolution_before_event_date"] = before_event_date
        c.at[tidx, "resolution_placeholder_original_date"] = orig
        c.at[tidx, "resolution_match_date"] = match_date
        c.at[tidx, "resolution_candidate_count"] = int(info["window_count"])
        c.at[tidx, "resolution_amount_match_count"] = int(info["amount_match_count"])
        c.at[tidx, "resolution_best_amount_diff"] = info["best_diff"]
        c.at[tidx, "resolution_note"] = (
            "DB placeholder 金额/年度 × Alpha 真实除权日/公告 唯一精确匹配；合并为一行"
            + ("；Alpha-only 拆股未核实，保持 provisional" if t_has_share else "；现金-only → complete")
        )
        resolved_target_keys.add(target_key)
        drop_idx.append(idx)
        pair = {
            "stock_code": code, "placeholder_event_date": orig, "placeholder_year": info["orig_year"], "placeholder_md": info["md"],
            "cash_per_share": cash, "window_candidate_count": info["window_count"], "amount_match_count": info["amount_match_count"],
            "best_amount_diff": info["best_diff"], "available_candidate_count": 1, "shared_candidate": False,
            "resolved": True, "resolution_status": res_status, "resolution_after_status": after_status,
            "match_date": match_date, "alpha_dividend": float(alpha_row.dividend), "amount_diff": amount_diff,
            "alpha_announce_date": ann, "alpha_announcement": ann_id, "target_had_share": t_has_share,
            "note": "唯一匹配 + 金额一致；合并 alpha_only 行",
        }
        ph_audit.append(pair)
        pairs.append(pair)

    # ── 3) alpha_only 单独评估/升级（未被 placeholder 合并的）────────────────
    alpha_eval: list[dict[str, Any]] = []
    # audit 默认值
    c["resolution_rule"] = c["resolution_rule"].fillna("not_applicable")
    c["resolution_status"] = c["resolution_status"].fillna("not_applicable")
    c["resolution_source"] = c["resolution_source"].fillna("")
    c["resolution_before_status"] = c["resolution_before_status"].fillna("")
    c["resolution_note"] = c["resolution_note"].fillna("")
    for col in ("resolution_rule", "resolution_status", "resolution_source", "resolution_before_status", "resolution_note"):
        c[col] = c[col].astype(object)

    special = set(ph_idx) | {ao_index[k] for k in resolved_target_keys}
    for idx in c.index:
        if idx in special:
            continue
        c.at[idx, "resolution_rule"] = "not_placeholder_or_alpha_only"
        c.at[idx, "resolution_status"] = "not_applicable"
        c.at[idx, "resolution_after_status"] = str(c.at[idx, "status"])
        c.at[idx, "resolution_before_status"] = str(c.at[idx, "status"])
        c.at[idx, "resolution_before_event_date"] = _date(c.at[idx, "event_date"])
        c.at[idx, "resolution_source"] = ""
        c.at[idx, "resolution_note"] = "非 placeholder/alpha_only；未改动"

    # 需要重置 placeholder 未 resolved 行的 before 字段
    for idx in ph_idx:
        if idx in drop_idx:
            continue
        c.at[idx, "resolution_after_status"] = "quarantined"
        c.at[idx, "resolution_before_status"] = "quarantined"
        c.at[idx, "resolution_before_event_date"] = _date(c.at[idx, "event_date"])
        c.at[idx, "resolution_placeholder_original_date"] = _date(c.at[idx, "event_date"])

    # 预先快照原始 alpha_only 状态/flag（目标行在 placeholder 合并中会被改写）
    ao_snapshot: dict[int, dict[str, Any]] = {}
    for idx in c.index[alpha_only_mask].tolist():
        r = c.loc[idx]
        ao_snapshot[idx] = {"status": str(r["status"]), "flags": ";".join(_flags(r)), "event_date": _date(r["event_date"]),
                            "cash": _num(r["cash_per_share"]), "alpha_D": _num(r.get("alpha_D")),
                            "alpha_announce_date": _date(r.get("alpha_announce_date")), "alpha_announcement": str(r.get("alpha_announcement") or ""),
                            "alpha_pay_date": _date(r.get("alpha_pay_date"))}
    ao_idx_list = c.index[alpha_only_mask].tolist()
    for idx in ao_idx_list:
        row = c.loc[idx]
        snap = ao_snapshot[idx]
        code = str(row["stock_code"])
        key = (code, _date(row["event_date"]))
        has_share = (_num(row.get("bonus_per_share")) or 0.0) + (_num(row.get("transfer_per_share")) or 0.0) > 0
        flags_before = [f for f in snap["flags"].split(";") if f]
        status_before = str(snap["status"])
        if key in resolved_target_keys:
            # 已在 placeholder 合并流程更新
            alpha_eval.append({
                "stock_code": code, "event_date": _date(row["event_date"]), "cash_per_share": _num(row["cash_per_share"]),
                "alpha_D": snap["alpha_D"], "alpha_announce_date": snap["alpha_announce_date"],
                "alpha_announcement": snap["alpha_announcement"], "announce_gap_days": None,
                "has_share": has_share, "status_before": status_before, "status_after": str(row["status"]),
                "flags_before": ";".join(flags_before), "flags_after": str(row["flags"]),
                "resolution_status": str(row["resolution_status"]), "resolution_rule": str(row["resolution_rule"]),
                "note": "placeholder 唯一匹配合并；见 resolution_pairs",
            })
            continue
        if has_share:
            c.at[idx, "resolution_rule"] = "alpha_only_share_unverified"
            c.at[idx, "resolution_status"] = "unresolved_alpha_only_share_unverified"
            c.at[idx, "resolution_after_status"] = "provisional"
            c.at[idx, "resolution_before_status"] = status_before
            c.at[idx, "resolution_before_event_date"] = _date(row["event_date"])
            c.at[idx, "resolution_source"] = ALPHA_SOURCE
            c.at[idx, "resolution_note"] = "Alpha-only 拆股（含与现金同日）仅 Alpha 单源未核实 → 保持 provisional"
            alpha_eval.append({
                "stock_code": code, "event_date": _date(row["event_date"]), "cash_per_share": _num(row["cash_per_share"]),
                "alpha_D": _num(row.get("alpha_D")), "alpha_announce_date": _date(row.get("alpha_announce_date")),
                "alpha_announcement": str(row.get("alpha_announcement") or ""), "announce_gap_days": None,
                "has_share": True, "status_before": status_before, "status_after": "provisional",
                "flags_before": ";".join(flags_before), "flags_after": str(row["flags"]),
                "resolution_status": "unresolved_alpha_only_share_unverified", "resolution_rule": "alpha_only_share_unverified",
                "note": "拆股未核实，保持 provisional",
            })
            continue
        # 现金-only：凭 Alpha 真实 date + announce 评估
        ad = snap["alpha_announce_date"]
        ex = snap["event_date"]
        gap = (ex - ad).days if (ad is not None and ex is not None) else None
        cash = snap["cash"] or 0.0
        aD = snap["alpha_D"]
        ann_id = snap["alpha_announcement"]
        evidence_ok = (
            cash > 0 and aD is not None and abs(aD - cash) <= cash_match_tol
            and ad is not None and ann_id not in {"", "nan", "None"}
            and gap is not None and 0 <= gap <= announce_max_gap_days
        )
        in_event_gate = ex is not None and ex.year >= min_event_year
        if upgrade_alpha_only_cash and in_event_gate and evidence_ok:
            new_flags = [f for f in flags_before if f not in {"alpha_only", "alpha_cash_added"}]
            if FLAG_RESOLVED_ALPHA_ONLY not in new_flags:
                new_flags.append(FLAG_RESOLVED_ALPHA_ONLY)
            c.at[idx, "flags"] = ";".join(new_flags)
            c.at[idx, "status"] = "complete"
            c.at[idx, "resolution_rule"] = "alpha_dividend_real_date_and_announcement"
            c.at[idx, "resolution_status"] = "resolved_alpha_only_cash_from_alpha_dividend"
            c.at[idx, "resolution_after_status"] = "complete"
            c.at[idx, "resolution_before_status"] = status_before
            c.at[idx, "resolution_before_event_date"] = ex
            c.at[idx, "resolution_source"] = ALPHA_SOURCE + " (single-source; no second-source confirmation)"
            c.at[idx, "resolution_match_date"] = ex
            c.at[idx, "resolution_candidate_count"] = 1
            c.at[idx, "resolution_amount_match_count"] = 1
            c.at[idx, "resolution_best_amount_diff"] = abs((aD or 0.0) - cash)
            c.at[idx, "resolution_evidence"] = json.dumps({
                "alpha_D": aD, "cash_per_share": cash, "amount_diff": round(abs(aD - cash), 9) if aD is not None else None,
                "alpha_announce_date": _fmt_date(ad), "alpha_announcement": ann_id, "announce_gap_days": gap,
                "alpha_pay_date": _fmt_date(snap["alpha_pay_date"]),
                "evidence_tier": "single-source Alpha real ex-date + announcement date/ID (announce<=ex, gap<=30d)",
            }, ensure_ascii=False)
            c.at[idx, "resolution_note"] = "alpha_only 现金-only：Alpha 真实除权日+实施公告日/ID 有效（单源；非 DB 互证）→ complete"
            alpha_eval.append({
                "stock_code": code, "event_date": ex, "cash_per_share": cash, "alpha_D": aD,
                "alpha_announce_date": ad, "alpha_announcement": ann_id, "announce_gap_days": gap,
                "has_share": False, "status_before": status_before, "status_after": "complete",
                "flags_before": ";".join(flags_before), "flags_after": ";".join(new_flags),
                "resolution_status": "resolved_alpha_only_cash_from_alpha_dividend",
                "resolution_rule": "alpha_dividend_real_date_and_announcement",
                "note": "Alpha 单源：真实 ex-date + 实施公告日/ID；announce<=ex 且 gap<=30d",
            })
        else:
            if not in_event_gate:
                reason = "unresolved_alpha_only_cash_before_2015_gate"
            elif not upgrade_alpha_only_cash:
                reason = "unresolved_alpha_only_cash_single_source_not_upgraded"
            else:
                reason = "unresolved_alpha_only_cash_announcement_evidence_invalid"
            c.at[idx, "resolution_rule"] = "alpha_only_cash_not_upgraded"
            c.at[idx, "resolution_status"] = reason
            c.at[idx, "resolution_after_status"] = "provisional"
            c.at[idx, "resolution_before_status"] = status_before
            c.at[idx, "resolution_before_event_date"] = ex
            c.at[idx, "resolution_source"] = ALPHA_SOURCE
            c.at[idx, "resolution_note"] = (
                f"保持 provisional（{reason}）；announce_gap={gap} announcement={ann_id or None} "
                f"amount_diff={abs((aD or 0.0) - cash):.9g}；event_year={ex.year if ex else None}"
            )
            alpha_eval.append({
                "stock_code": code, "event_date": ex, "cash_per_share": cash, "alpha_D": aD,
                "alpha_announce_date": ad, "alpha_announcement": ann_id, "announce_gap_days": gap,
                "has_share": False, "status_before": status_before, "status_after": "provisional",
                "flags_before": ";".join(flags_before), "flags_after": str(row["flags"]),
                "resolution_status": reason, "resolution_rule": "alpha_only_cash_not_upgraded",
                "note": "严格默认不升级单源；2014 事件受 2015 闸门排除；公告晚于除权日/证据不足亦保持 provisional",
            })

    # ── 4) 移除已合并的 placeholder 行，落地审计列 ──────────────────
    resolved = c.drop(index=drop_idx).reset_index(drop=True)
    # 对无匹配的普通行补齐 after_status、match date 等
    for col in ("resolution_after_status", "resolution_match_date", "resolution_evidence", "resolution_placeholder_original_date"):
        if col not in resolved.columns:
            resolved[col] = None
    if "resolution_after_status" in resolved.columns:
        mask_empty = resolved["resolution_after_status"].isna() | (resolved["resolution_after_status"].astype(str) == "")
        resolved.loc[mask_empty, "resolution_after_status"] = resolved.loc[mask_empty, "status"]
    if "resolution_before_event_date" in resolved.columns:
        bt = resolved["resolution_before_event_date"].map(_date)
        miss = bt.isna()
        resolved.loc[miss, "resolution_before_event_date"] = resolved.loc[miss, "event_date"].map(_date)
        resolved["resolution_before_event_date"] = resolved["resolution_before_event_date"].map(_date)
    for col in ("resolution_placeholder_original_date", "resolution_match_date"):
        resolved[col] = resolved[col].map(_date)
    # 排序：stock_code/event_date 稳定；审计列置末
    base_cols = [col for col in overlay.columns if col in resolved.columns]
    extra = [col for col in AUDIT_COLS if col not in base_cols and col in resolved.columns]
    resolved = resolved[base_cols + extra].sort_values(["stock_code", "event_date"], kind="mergesort").reset_index(drop=True)

    ph_audit_df = pd.DataFrame(ph_audit)
    if len(ph_audit_df):
        for col in ("placeholder_event_date", "match_date", "alpha_announce_date"):
            if col in ph_audit_df.columns:
                ph_audit_df[col] = ph_audit_df[col].map(_date)
    pairs_df = ph_audit_df[ph_audit_df["resolved"]].reset_index(drop=True) if len(ph_audit_df) else pd.DataFrame()
    unresolved_df = ph_audit_df[~ph_audit_df["resolved"]].reset_index(drop=True) if len(ph_audit_df) else pd.DataFrame()
    alpha_eval_df = pd.DataFrame(alpha_eval)

    # ── 5) 统计 ─────────────────────────────────────────────────────
    after_status_counts = resolved["status"].value_counts().to_dict()
    flag_counter = Counter()
    for fs in resolved["flags"].fillna("").astype(str):
        for f in fs.split(";"):
            if f:
                flag_counter[f] += 1
    before_flags = Counter()
    for fs in c["flags"].fillna("").astype(str):
        for f in fs.split(";"):
            if f:
                before_flags[f] += 1
    removed_placeholder_rows = len(drop_idx)

    # 年度事件计数（按真实 event_date 年；before=原 ledger，after=resolved）
    years = sorted(set(c_before["event_date"].map(lambda d: d.year)) | set(resolved["event_date"].map(lambda d: d.year)))
    def _cnt(df: pd.DataFrame, y: int, status: str) -> int:
        return int(((df["event_date"].map(lambda d: d.year) == y) & (df["status"] == status)).sum())
    yearly_rows = []
    for y in years:
        if y < 2015:
            continue
        yearly_rows.append({
            "event_year": y,
            "before_rows": int((c_before["event_date"].map(lambda d: d.year) == y).sum()),
            "before_complete": _cnt(c_before, y, "complete"), "before_provisional": _cnt(c_before, y, "provisional"),
            "before_quarantined": _cnt(c_before, y, "quarantined"), "before_unresolved": _cnt(c_before, y, "unresolved"),
            "after_rows": int((resolved["event_date"].map(lambda d: d.year) == y).sum()),
            "after_complete": _cnt(resolved, y, "complete"), "after_provisional": _cnt(resolved, y, "provisional"),
            "after_quarantined": _cnt(resolved, y, "quarantined"), "after_unresolved": _cnt(resolved, y, "unresolved"),
        })
    yearly_df = pd.DataFrame(yearly_rows)
    if len(yearly_df):
        yearly_df["before_blocking"] = yearly_df["before_provisional"] + yearly_df["before_quarantined"] + yearly_df["before_unresolved"]
        yearly_df["after_blocking"] = yearly_df["after_provisional"] + yearly_df["after_quarantined"] + yearly_df["after_unresolved"]
        yearly_df["blocking_delta"] = yearly_df["after_blocking"] - yearly_df["before_blocking"]
        yearly_df["complete_delta"] = yearly_df["after_complete"] - yearly_df["before_complete"]

    # 按 placeholder 年统计
    by_ph_year = []
    for y in sorted(ph_audit_df["placeholder_year"].unique()) if len(ph_audit_df) else []:
        sub = ph_audit_df[ph_audit_df["placeholder_year"] == y]
        by_ph_year.append({
            "placeholder_year": int(y),
            "placeholders": int(len(sub)),
            "resolved_complete": int((sub["resolution_after_status"] == "complete").sum()),
            "resolved_share_unverified_provisional": int((sub["resolved"] & (sub["resolution_after_status"] == "provisional")).sum()),
            "still_quarantined": int((~sub["resolved"]).sum()),
        })

    sample_600068 = []
    for r in resolved[resolved["stock_code"] == "600068"].sort_values("event_date").itertuples(index=False):
        row = r._asdict()
        if (row.get("event_date") or dt.date(1900, 1, 1)) >= dt.date(2014, 1, 1):
            sample_600068.append({
                "event_date": _fmt_date(row.get("event_date")), "cash_per_share": _num(row.get("cash_per_share")),
                "status": row.get("status"), "flags": row.get("flags"), "event_source": row.get("event_source"),
                "announcement_date": _fmt_date(row.get("announcement_date")), "alpha_D": _num(row.get("alpha_D")),
                "alpha_announce_date": _fmt_date(row.get("alpha_announce_date")), "alpha_announcement": row.get("alpha_announcement"),
                "resolution_status": row.get("resolution_status"), "resolution_rule": row.get("resolution_rule"),
                "resolution_placeholder_original_date": _fmt_date(row.get("resolution_placeholder_original_date")),
                "resolution_match_date": _fmt_date(row.get("resolution_match_date")),
            })
    # 600068 原始被移除的 placeholder 行也列出（若被合并）
    sample_600068_removed = pairs_df[pairs_df["stock_code"] == "600068"].to_dict("records") if len(pairs_df) else []
    for rec in sample_600068_removed:
        for k in ("placeholder_event_date", "match_date", "alpha_announce_date"):
            rec[k] = _fmt_date(rec.get(k))

    # alpha_only 评估分类
    ae = alpha_eval_df
    def _ae_count(col: str, value: str) -> int:
        return int((ae[col] == value).sum()) if len(ae) else 0

    paired_ao = len(resolved_target_keys)
    # 2014 潜在（仅当 min_placeholder_year>2014 时，用于说明）
    potential_2014 = 0
    if min_placeholder_year > 2014:
        # 用当前候选信息重算：orig_year==2014 且 avail 唯一且 claim==1
        for idx in ph_idx:
            info = ph_info[idx]
            if info["orig_year"] == 2014 and len(info["avail"]) == 1 and claims[(info["stock_code"], info["avail"][0].ex_date)] == 1:
                potential_2014 += 1

    summary: dict[str, Any] = {
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "inputs": {"overlay": str(DEFAULT_OVERLAY), "alpha_dividends": str(DEFAULT_ALPHA)},
        "parameters": {
            "cash_match_tol": cash_match_tol, "year_window": year_window,
            "min_placeholder_year": min_placeholder_year, "min_event_year": min_event_year,
            "announce_max_gap_days": announce_max_gap_days,
            "alpha_only_cash_upgrade": bool(upgrade_alpha_only_cash),
            "policy": "lenient_research_single_source_upgrade" if upgrade_alpha_only_cash else "strict_two_source_only",
            "rule": "unique 1:1 candidate; alpha date >= placeholder date; same stock; amount equal; candidate unused by real DB event; target alpha_only; share target stays provisional; default strict: standalone alpha_only cash never upgraded; alpha-only branch requires event_date.year >= min_event_year",
        },
        "before": {
            "rows": int(original_n), "status": {k: int(v) for k, v in original_status_counts.items()},
            "placeholder_rows": int(len(ph_idx)), "placeholder_md": {k: int(v) for k, v in ph_audit_df["placeholder_md"].value_counts().to_dict().items()} if len(ph_audit_df) else {},
            "placeholder_by_year": {str(k): int(v) for k, v in ph_audit_df["placeholder_year"].value_counts().sort_index().to_dict().items()} if len(ph_audit_df) else {},
            "alpha_only_rows": int(alpha_only_mask.sum()),
        },
        "placeholder_resolution": {
            "total": int(len(ph_idx)),
            "resolved_pairs": int(len(pairs_df)),
            "resolved_complete_cash_only": int((pairs_df["resolution_after_status"] == "complete").sum()) if len(pairs_df) else 0,
            "resolved_but_share_unverified_provisional": int((pairs_df["resolution_after_status"] == "provisional").sum()) if len(pairs_df) else 0,
            "still_quarantined": int(len(unresolved_df)),
            "unresolved_reasons": {k: int(v) for k, v in unresolved_counts.items()},
            "pre_2015_placeholder_rows": int((ph_audit_df["placeholder_year"] < 2015).sum()) if len(ph_audit_df) else 0,
            "pre_2015_2014_rows": int((ph_audit_df["placeholder_year"] == 2014).sum()) if len(ph_audit_df) else 0,
            "potential_2014_pairs_if_enabled": int(potential_2014),
            "by_placeholder_year": by_ph_year,
            "candidate_stats": {
                "window_candidate_count_dist": {str(k): int(v) for k, v in ph_audit_df["window_candidate_count"].value_counts().sort_index().to_dict().items()} if len(ph_audit_df) else {},
                "amount_match_count_dist": {str(k): int(v) for k, v in ph_audit_df["amount_match_count"].value_counts().sort_index().to_dict().items()} if len(ph_audit_df) else {},
                "resolved_amount_diff_max": float(pairs_df["amount_diff"].max()) if len(pairs_df) else None,
                "resolved_amount_diff_gt_1e-6": int((pairs_df["amount_diff"] > cash_match_tol).sum()) if len(pairs_df) else 0,
                "resolved_md": {k: int(v) for k, v in pairs_df["placeholder_md"].value_counts().to_dict().items()} if len(pairs_df) else {},
            },
        },
        "alpha_only_resolution": {
            "total": int(len(ae)),
            "paired_with_placeholder": int(paired_ao),
            "paired_complete": int(((ae["resolution_status"] == "resolved_placeholder_from_alpha_dividend")).sum()) if len(ae) else 0,
            "paired_share_unverified_provisional": int((ae["resolution_status"] == "placeholder_cash_resolved_share_unverified").sum()) if len(ae) else 0,
            "standalone_evaluated": int(len(ae) - paired_ao),
            "standalone_cash_only": int(((~ae["has_share"]) & (~ae["resolution_status"].str.startswith("resolved_placeholder"))).sum()) if len(ae) else 0,
            "standalone_cash_upgraded_complete": _ae_count("resolution_status", "resolved_alpha_only_cash_from_alpha_dividend"),
            "standalone_cash_unresolved_provisional": _ae_count("resolution_status", "unresolved_alpha_only_cash_announcement_evidence_invalid") + _ae_count("resolution_status", "unresolved_alpha_only_cash_upgrade_disabled") + _ae_count("resolution_status", "unresolved_alpha_only_cash_single_source_not_upgraded") + _ae_count("resolution_status", "unresolved_alpha_only_cash_before_2015_gate"),
            "standalone_cash_single_source_not_upgraded": _ae_count("resolution_status", "unresolved_alpha_only_cash_single_source_not_upgraded"),
            "standalone_cash_before_2015_gate": _ae_count("resolution_status", "unresolved_alpha_only_cash_before_2015_gate"),
            "pre_2015_cash_only_alpha_only_rows": int(((~ae["has_share"]) & (ae["event_date"].map(lambda d: _date(d).year if _date(d) else 0) < 2015)).sum()) if len(ae) else 0,
            "single_source_policy": "STRICT: 242/244 cash-only alpha_only stay provisional; no resolved_alpha_only flag; enable only with --allow-alpha-only-cash-upgrade (research, not for formal backtest)",
            "with_share_total": int(ae["has_share"].sum()) if len(ae) else 0,
            "with_share_provisional": int((ae["has_share"] & (ae["status_after"] == "provisional")).sum()) if len(ae) else 0,
            "announce_gap_days": {
                "n": int(ae["announce_gap_days"].notna().sum()) if len(ae) else 0,
                "min": int(ae["announce_gap_days"].min()) if len(ae) and ae["announce_gap_days"].notna().any() else None,
                "max": int(ae["announce_gap_days"].max()) if len(ae) and ae["announce_gap_days"].notna().any() else None,
                "median": float(ae["announce_gap_days"].median()) if len(ae) and ae["announce_gap_days"].notna().any() else None,
            },
            "late_announcement_events": ae[ae["announce_gap_days"] < 0][["stock_code", "event_date", "cash_per_share", "alpha_announce_date", "alpha_announcement", "resolution_status", "status_after"]].to_dict("records") if len(ae) else [],
            "note": "严格默认：complete 仅来自 placeholder 合并的两源互证(445 现金-only)；96 含拆股、244 未合并现金-only、88 含拆股均保持 provisional。宽松研究模式(upgrade=True)才允许 Alpha 单源升级，且 2014 事件被 2015 闸门拦截（600705 2014 不升级）",
        },
        "after": {
            "rows": int(len(resolved)), "removed_merged_placeholder_rows": int(removed_placeholder_rows),
            "status": {k: int(v) for k, v in after_status_counts.items()},
            "status_delta": {k: int(after_status_counts.get(k, 0) - original_status_counts.get(k, 0)) for k in sorted(set(original_status_counts) | set(after_status_counts))},
            "flags_new": {
                FLAG_RESOLVED_PLACEHOLDER: int(flag_counter.get(FLAG_RESOLVED_PLACEHOLDER, 0)),
                FLAG_RESOLVED_ALPHA_ONLY: int(flag_counter.get(FLAG_RESOLVED_ALPHA_ONLY, 0)),
            },
            "resolved_flags_with_alpha_only_substring": int(sum(1 for fs in resolved["flags"].fillna("").astype(str) for tk in fs.split(";") if tk.startswith("resolved_") and "alpha_only" in tk)),
            "alpha_only_token_count": int(flag_counter.get("alpha_only", 0)),
            "alpha_only_naive_substring_count": int(resolved["flags"].fillna("").astype(str).str.contains("alpha_only").sum()),
            "placeholder_ex_date_remaining": int(flag_counter.get(FLAG_PLACEHOLDER, 0)),
            "alpha_only_remaining": int(flag_counter.get("alpha_only", 0)),
            "alpha_cash_added_remaining": int(flag_counter.get("alpha_cash_added", 0)),
            "total_provisional_plus_quarantined_plus_unresolved_before": int(sum(original_status_counts.get(s, 0) for s in ("provisional", "quarantined", "unresolved"))),
            "total_provisional_plus_quarantined_plus_unresolved_after": int(sum(after_status_counts.get(s, 0) for s in ("provisional", "quarantined", "unresolved"))),
        },
        "yearly_event_counts": yearly_df.to_dict("records") if len(yearly_df) else [],
        "sample_600068": {"resolved_events_2014plus": sample_600068, "merged_placeholder_pairs": sample_600068_removed},
        "notes": [
            "placeholder 4,085: default min_placeholder_year=2015 → 2,238 行 (<2015) 全部留 quarantine；其中 2014-12-31 有 116 个 ±1 窗口唯一匹配（2015 Alpha），可用 --min-placeholder-year 2014 启用；≤2013 无 Alpha 覆盖。",
            "541 对 = 445 现金-only complete + 96 目标含 Alpha-only 拆股（现金日期合并但拆股未核实，保持 provisional）→ 不能把 96 标 complete。",
            "【严格默认】alpha_only 873 = 541 合并（445 complete + 96 provisional）+ 332 未合并（244 现金-only 全部保持 provisional/single-source、88 含送转 provisional）；未合并现金-only 不升级、不写 resolved_alpha_only flag；resolved flag 仅 resolved_placeholder_from_alpha_dividend（不含 alpha_only 子串）。",
            "【2015 闸门】alpha-only 升级分支要求 event_date.year >= 2015；600705 2014-12-26 0.20 即使 --allow-alpha-only-cash-upgrade 也留 provisional（unresolved_alpha_only_cash_before_2015_gate）；placeholder 匹配同样要求 Alpha 真实除权日 >= 2015。",
            "【宽松研究】仅 --allow-alpha-only-cash-upgrade / upgrade_alpha_only_cash=True 时，244 现金-only 中 241 可升级（600705 2014 被闸门拦、2 公告晚于除权日被证据拦），输出放 resolved_lenient_research/ 仅研究，不得用于正式回测。",
            "未猜/未动：alpha_cash_missing、share_reform_suspected、restructuring_suspected、其它 provisional/unresolved（781 provisional none 等）；冲突行保持原状。",
        ],
    }
    return {
        "resolved": resolved,
        "placeholder_resolution": ph_audit_df,
        "pairs": pairs_df,
        "unresolved_placeholders": unresolved_df,
        "alpha_only_evaluation": alpha_eval_df,
        "yearly_event_counts": yearly_df,
        "summary": summary,
    }


# ── AB 子集影响估计（只读现有 AB 结果；不运行引擎）──────────────────
def _classify_window(by_code: dict[str, pd.DataFrame], code: str, entry: dt.date, exit: dt.date) -> str | None:
    """模拟 fundamentals 的 (entry, exit] 阻断分类：unresolved vs partial；无阻断 None。

    用 total_return.event_return_factor（同一实现）判定每个窗口事件；quarantine/placeholder → unresolved。
    公告日晚于除权日 → announcement_after_event（fundamentals 先于 total_return 拦截）。
    """
    from app.core.total_return import event_return_factor

    grp = by_code.get(str(code))
    sub = grp[(grp["event_date"].map(_date) > entry) & (grp["event_date"].map(_date) <= exit)] if grp is not None else None
    if sub is None or len(sub) == 0:
        return None
    for r in sub.itertuples(index=False):
        row = r._asdict()
        ev_date = _date(row.get("event_date"))
        ann = _date(row.get("announcement_date"))
        if ev_date is not None and ann is not None and ann > ev_date:
            return "announcement_after_event"
    unresolved = False
    partial = False
    for r in sub.itertuples(index=False):
        row = r._asdict()
        status = str(row.get("status") or "")
        if status in {"quarantined", "unresolved"}:
            unresolved = True
            continue
        try:
            res = event_return_factor(row, 1.0, 1.0, subscription="lapse", share_event_policy="verified_only", conflict_policy="prefer_dividends")
        except Exception:
            partial = True
            continue
        if res.unresolved:
            unresolved = True
        elif res.provisional:
            partial = True
    if unresolved:
        return "unresolved"
    if partial:
        return "partial"
    return None


def estimate_ab_impact(
    ab_path: str | Path,
    original: pd.DataFrame,
    resolved: pd.DataFrame,
) -> dict[str, Any]:
    """读取已生成的 AB 结果（A/B entries），按 (entry, exit] 窗口估计修复前后 action 阻断变化。

    不改引擎、不重跑；仅用窗口事件 + event_return_factor 分类；给出可证潜力上界估计。
    """
    p = Path(ab_path)
    if not p.exists():
        return {"available": False, "reason": f"AB result not found: {p}"}
    data = json.loads(p.read_text(encoding="utf-8"))
    cohorts = data.get("payload", {}).get("cohorts", [])
    orig = _norm_overlay(original)
    res = _norm_overlay(resolved)
    orig_by = {str(code): grp for code, grp in orig.groupby("stock_code")}
    res_by = {str(code): grp for code, grp in res.groupby("stock_code")}
    rows = []
    for ci, cohort in enumerate(cohorts):
        entries = cohort.get("entries") or []
        cur_action = 0
        potential = 0
        still_blocked = 0
        other_unprov = 0
        unexplained = 0
        regression = 0
        pred_mismatch = 0
        for e in entries:
            grp = str(e.get("group") or "")
            if grp not in {"A", "B"}:
                continue
            code = str(e.get("stock_code") or "")
            entry = _date(e.get("entry_date"))
            exit_ = _date(e.get("exit_date"))
            if entry is None or exit_ is None:
                continue
            obs = e.get("return_reason") if e.get("return_status") == "UNPROVABLE" else None
            is_action = obs in {"action_events_unresolved_or_skipped", "action_events_partial"}
            if obs in {"action_events_unresolved_or_skipped", "action_events_partial"}:
                cur_action += 1
            elif e.get("return_status") == "UNPROVABLE":
                other_unprov += 1
            b_old = _classify_window(orig_by, code, entry, exit_)
            b_new = _classify_window(res_by, code, entry, exit_)
            # 校验：当前 ledger 预测 vs 观察（仅 action / PROVABLE / 其它 reason 可区分）
            if e.get("return_status") == "PROVABLE" and b_old is not None:
                pred_mismatch += 1
            if is_action and b_old is None:
                pred_mismatch += 1
            if is_action:
                if b_old is None:
                    # 观察为 action 类 UNPROVABLE 但账本窗口无阻断：price bar/prev_close 缺失等 skipped_events，
                    # 不是 action 日期/状态可修；不计入 potential。
                    unexplained += 1
                elif b_new is None:
                    potential += 1
                else:
                    still_blocked += 1
            elif e.get("return_status") == "PROVABLE" and b_new is not None:
                regression += 1
        total = len(entries)
        unprov_before = sum(1 for e in entries if e.get("return_status") == "UNPROVABLE")
        rows.append({
            "cohort_index": ci, "formation_date": cohort.get("formation_date"), "entries_A_B_total": total,
            "unprovable_before_n": int(unprov_before), "unprovable_before_ratio": round(unprov_before / total, 6) if total else None,
            "action_unprovable_before_n": int(cur_action), "other_unprovable_n": int(other_unprov),
            "potentially_resolved_by_action_fix_n": int(potential),
            "still_action_blocked_after_n": int(still_blocked),
            "unexplained_action_blocked_n": int(unexplained),
            "estimated_unprovable_after_n": int(unprov_before - potential),
            "estimated_unprovable_after_ratio": round((unprov_before - potential) / total, 6) if total else None,
            "regression_provable_to_blocked_n": int(regression),
            "prediction_mismatch_n": int(pred_mismatch),
        })
    return {
        "available": True,
        "source_ab_result": str(p),
        "note": "现有 real-ab-stockonly-subset-v3-tr.json（927只子集；9个cohort 2016–2024；formation 2016-05-03..2024-05-06；holding≈250交易日）。不重跑引擎；按 entries 的 (entry,exit] 窗口用 event_return_factor 重分类。potential=当前 action 类 UNPROVABLE 且账本窗口可解释(b_old非空)、修复后窗口无阻断；observed action 但账本窗口仅 complete 的条目归 unexplained_action_blocked（skipped_events：price bar/prev_close 缺失等），不是账本日期可修，不计 potential；新 unprovable 仅扣除 potential（其它原因不变）；仅作估计，root 需重跑 AB 确认。",
        "cohorts": rows,
        "totals": {
            "entries_A_B_total": int(sum(r["entries_A_B_total"] for r in rows)),
            "unprovable_before_n": int(sum(r["unprovable_before_n"] for r in rows)),
            "action_unprovable_before_n": int(sum(r["action_unprovable_before_n"] for r in rows)),
            "potentially_resolved_by_action_fix_n": int(sum(r["potentially_resolved_by_action_fix_n"] for r in rows)),
            "still_action_blocked_after_n": int(sum(r["still_action_blocked_after_n"] for r in rows)),
            "unexplained_action_blocked_n": int(sum(r["unexplained_action_blocked_n"] for r in rows)),
            "estimated_unprovable_after_n": int(sum(r["estimated_unprovable_after_n"] for r in rows)),
            "regression_provable_to_blocked_n": int(sum(r["regression_provable_to_blocked_n"] for r in rows)),
            "prediction_mismatch_n": int(sum(r["prediction_mismatch_n"] for r in rows)),
        },
    }


def build(
    out_dir: str | Path = DEFAULT_OUT,
    overlay_path: str | Path = DEFAULT_OVERLAY,
    alpha_path: str | Path = DEFAULT_ALPHA,
    ab_result_path: str | Path = DEFAULT_AB_RESULT,
    *,
    min_placeholder_year: int = DEFAULT_MIN_PLACEHOLDER_YEAR,
    min_event_year: int = DEFAULT_MIN_EVENT_YEAR,
    upgrade_alpha_only_cash: bool = False,
    ledger_name: str = DEFAULT_LEDGER_NAME,
    write: bool = True,
) -> dict[str, Any]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    overlay = pd.read_parquet(overlay_path)
    alpha = pd.read_parquet(alpha_path)
    result = resolve_ledger(overlay, alpha, min_placeholder_year=min_placeholder_year, min_event_year=min_event_year, upgrade_alpha_only_cash=upgrade_alpha_only_cash)
    resolved = result["resolved"]
    ab_impact = estimate_ab_impact(ab_result_path, overlay, resolved)
    summary = result["summary"]
    summary["outputs"] = {
        "resolved_ledger": str(out / ledger_name),
        "placeholder_resolution": str(out / "placeholder_resolution.parquet"),
        "pairs": str(out / "resolution_pairs.parquet"),
        "unresolved_placeholders": str(out / "placeholder_unresolved.parquet"),
        "alpha_only_evaluation": str(out / "alpha_only_evaluation.parquet"),
        "yearly_event_counts": str(out / "yearly_event_counts.parquet"),
        "ab_subset_impact_estimate": str(out / "ab_subset_impact_estimate.json"),
    }
    summary["ab_subset_impact_estimate"] = ab_impact
    if write:
        resolved.to_parquet(out / ledger_name, index=False)
        result["placeholder_resolution"].to_parquet(out / "placeholder_resolution.parquet", index=False)
        result["pairs"].to_parquet(out / "resolution_pairs.parquet", index=False)
        result["unresolved_placeholders"].to_parquet(out / "placeholder_unresolved.parquet", index=False)
        result["alpha_only_evaluation"].to_parquet(out / "alpha_only_evaluation.parquet", index=False)
        result["yearly_event_counts"].to_parquet(out / "yearly_event_counts.parquet", index=False)
        (out / "ab_subset_impact_estimate.json").write_text(json.dumps(ab_impact, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        (out / "resolution_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        if ledger_name == DEFAULT_LEDGER_NAME:
            (out / "resolution_strict_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        (out / "sample_600068.json").write_text(json.dumps(summary["sample_600068"], ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return {"summary": summary, "resolved": resolved, "ab_impact": ab_impact}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Resolve placeholder ex-dates from AlphaPilot dividends; upgrade alpha_only cash evidence")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT))
    parser.add_argument("--overlay", default=str(DEFAULT_OVERLAY))
    parser.add_argument("--alpha", default=str(DEFAULT_ALPHA))
    parser.add_argument("--ab-result", default=str(DEFAULT_AB_RESULT))
    parser.add_argument("--min-placeholder-year", type=int, default=DEFAULT_MIN_PLACEHOLDER_YEAR, help="default 2015: pre-2015 placeholders stay quarantine; 2014 enables 2014-12-31 ±1 matches")
    parser.add_argument("--min-event-year", type=int, default=DEFAULT_MIN_EVENT_YEAR, help="alpha-only upgrade / match event-date year gate; default 2015 (600705 2014 blocked)")
    parser.add_argument("--allow-alpha-only-cash-upgrade", action="store_true", help="RESEARCH ONLY: enable Alpha single-source upgrade for standalone cash-only alpha_only (with 2015 gate)")
    parser.add_argument("--no-alpha-only-upgrade", action="store_true", help="compat no-op: strict is already the default")
    parser.add_argument("--ledger-name", default=DEFAULT_LEDGER_NAME, help="output ledger filename; strict default actions_ledger_resolved_strict.parquet")
    parser.add_argument("--no-write", action="store_true")
    args = parser.parse_args(argv)
    try:
        allow_single_source = bool(args.allow_alpha_only_cash_upgrade) and not bool(args.no_alpha_only_upgrade)
        out = build(args.out_dir, args.overlay, args.alpha, args.ab_result, min_placeholder_year=args.min_placeholder_year, min_event_year=args.min_event_year, upgrade_alpha_only_cash=allow_single_source, ledger_name=args.ledger_name, write=not args.no_write)
    except Exception as exc:
        print(f"ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    s = out["summary"]
    print(json.dumps({
        "before": s["before"]["rows"], "before_status": s["before"]["status"],
        "placeholder": {k: s["placeholder_resolution"][k] for k in ("total", "resolved_pairs", "resolved_complete_cash_only", "resolved_but_share_unverified_provisional", "still_quarantined", "unresolved_reasons", "potential_2014_pairs_if_enabled")},
        "alpha_only": {k: s["alpha_only_resolution"][k] for k in ("total", "paired_with_placeholder", "paired_complete", "paired_share_unverified_provisional", "standalone_cash_upgraded_complete", "standalone_cash_unresolved_provisional", "standalone_cash_single_source_not_upgraded", "standalone_cash_before_2015_gate", "pre_2015_cash_only_alpha_only_rows", "with_share_provisional")},
        "after": {k: s["after"][k] for k in ("rows", "removed_merged_placeholder_rows", "status", "flags_new", "resolved_flags_with_alpha_only_substring", "alpha_only_token_count", "alpha_only_naive_substring_count", "placeholder_ex_date_remaining", "alpha_only_remaining")},
        "ab_estimate": out["ab_impact"].get("totals"),
        "policy": s["parameters"]["policy"], "out": str(args.out_dir), "wrote": not args.no_write,
    }, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
