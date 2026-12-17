"""AlphaPilot opendata 分红/拆股 → 公司行动 overlay / combined staging 构建。

用法：
    python scripts/build_alpha_action_overlay.py \
      --db-ledger .planning/2026-12-17-backtest-completion/actions-return-staging/corporate_action_ledger.parquet \
      --alpha-dir .planning/2026-12-17-backtest-completion/alpha-opendata \
      --out-dir .planning/2026-12-17-backtest-completion/actions-return-alpha-staging

口径（2026-12-17 实测）：
- `dividends/cn.parquet`：`date`=除权除息日（与 DB `ex_date` 同日 37,589/37,592）；`dividend` 为**每股税前现金**
  （000001 2015-04-13 0.174 = 10 派 1.74；600519 2024-06-19 30.876 = 10 派 308.76）。`pay_date` 多数=date；
  `announce_date`=实施公告日；`announcement` 为公告 ID（非日期）；无 2015 前数据（仅 3 行 2014-12）。
- `splits/cn.parquet`：`date`=除权日；`numerator/denominator` 是**每股送转乘数**（1.2 = 10 送 2 → B=0.2；
  denominator 全为 1，numerator>=1，无缩股）。5,488/5,758 与 DB `B+T` 完全吻合（≤0.0005）；95 条 >0.005
  不一致（87 条 Alpha numerator 小于 DB 合计；如 000750 DB 送2转3→1.5 vs Alpha 1.3；000736 DB 送1转2→1.3
  vs Alpha 1.2；001299/002831 为略小的分数 1.2935/2.1927），不可当送转合计直接覆盖 DB。
- AlphaPilot 无配股（rights）字段；DB 配股事件保持 DB 源。
- 合并原则：**不硬覆盖**。DB 为主（现金/送转冲突保留 DB 主值，Alpha 原值入 `alpha_*` 列 + flags +
  diff 清单）；Alpha 独有事件（DB 无该 stock×date 真实事件）新增并标 `alpha_only`；DB 已有但缺现金/送转
  时补 Alpha 值并标 `alpha_cash_added_on_db` / `alpha_split_added_on_db`；DB quarantine 占位行永不应用
  （Alpha 同日者仅保留原值、标 `alpha_overlap_quarantine_placeholder`）。
- Alpha 独有 split 的 `share_event_class=alpha_split`、`bonus_per_share=numerator/denominator-1`，
  已加入 `corporate_actions.INCLUDE_DEFAULT_CLASSES`，默认计入 TR；新增/冲突事件为 `provisional`
  并使 TR 序列 `partial=True`；minor diff (0.0005<diff<=0.005) 只 flag 不 partial。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

import pandas as pd

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.core.corporate_actions import (  # noqa: E402
    FLAG_ORDER,
    SHARE_CLASS_ALPHA_REVERSE,
    SHARE_CLASS_ALPHA_SPLIT,
    STATUS_PROVISIONAL,
    STATUS_QUARANTINED,
    STATUS_UNRESOLVED,
    ledger_schema_columns,
)

BASE = _REPO_ROOT / ".planning" / "2026-12-17-backtest-completion"
DEFAULT_DB_LEDGER = BASE / "actions-return-staging" / "corporate_action_ledger.parquet"
DEFAULT_ALPHA_DIR = BASE / "alpha-opendata"
DEFAULT_TERMINAL = BASE / "actions-return-staging" / "terminal_flags.parquet"
DEFAULT_OUT_DIR = BASE / "actions-return-alpha-staging"

CASH_TOL = 0.005
CASH_MINOR_TOL = 0.0005
SHARE_TOL = 0.005
SHARE_MINOR_TOL = 0.0005

FLAG_INDEX = {name: i for i, name in enumerate(FLAG_ORDER)}

LEDGER_COLS = ledger_schema_columns()
ALPHA_AUDIT_COLS = [
    "event_source",
    "alpha_match",
    "overlay_action",
    "alpha_D",
    "alpha_share",
    "alpha_numerator",
    "alpha_denominator",
    "alpha_announce_date",
    "alpha_pay_date",
    "alpha_announcement",
]
DIFF_COLS = [
    "stock_code",
    "event_date",
    "code_group",
    "diff_types",
    "db_D",
    "db_B",
    "db_T",
    "db_share",
    "db_R",
    "db_status",
    "db_flags",
    "alpha_D",
    "alpha_share",
    "alpha_numerator",
    "alpha_denominator",
    "alpha_announce_date",
    "alpha_pay_date",
    "alpha_announcement",
    "note",
]


def normalize_alpha_symbol(value: Any) -> str | None:
    """'000001.SZ' / '600519.SS' → '000001' / '600519'；空/NaN → None。"""
    if value is None or (isinstance(value, float) and value != value):
        return None
    text = str(value).strip().upper()
    if not text or text == "NAN":
        return None
    code = text.split(".")[0].strip()
    return code or None


def build_alpha_event_table(dividends: pd.DataFrame, splits: pd.DataFrame) -> pd.DataFrame:
    """AlphaPilot dividends + splits → 每 (code,date) 一条：alpha_D、alpha_share、alpha_num/den、日期/公告。"""
    cols = ["code", "date", "alpha_D", "alpha_share", "alpha_numerator", "alpha_denominator",
            "alpha_announce_date", "alpha_pay_date", "alpha_announcement", "has_alpha_D", "has_alpha_share"]
    if dividends is None or len(dividends) == 0:
        div = pd.DataFrame(columns=["code", "date", "alpha_D", "alpha_announce_date", "alpha_pay_date", "alpha_announcement"])
    else:
        div = dividends.copy()
        div["code"] = div["symbol"].map(normalize_alpha_symbol)
        div = div.dropna(subset=["code"])
        div["date"] = pd.to_datetime(div["date"]).dt.strftime("%Y-%m-%d")
        div["alpha_D"] = pd.to_numeric(div["dividend"], errors="coerce").fillna(0.0)
        div["alpha_announce_date"] = pd.to_datetime(div.get("announce_date"), errors="coerce").dt.strftime("%Y-%m-%d")
        div["alpha_pay_date"] = pd.to_datetime(div.get("pay_date"), errors="coerce").dt.strftime("%Y-%m-%d")
        div["alpha_announcement"] = div.get("announcement")
        div = div[["code", "date", "alpha_D", "alpha_announce_date", "alpha_pay_date", "alpha_announcement"]]
        div = div.groupby(["code", "date"], as_index=False).agg(
            alpha_D=("alpha_D", "sum"),
            alpha_announce_date=("alpha_announce_date", "first"),
            alpha_pay_date=("alpha_pay_date", "first"),
            alpha_announcement=("alpha_announcement", "first"),
        )

    if splits is None or len(splits) == 0:
        spl = pd.DataFrame(columns=["code", "date", "alpha_share", "alpha_numerator", "alpha_denominator"])
    else:
        spl = splits.copy()
        spl["code"] = spl["symbol"].map(normalize_alpha_symbol)
        spl = spl.dropna(subset=["code"])
        spl["date"] = pd.to_datetime(spl["date"]).dt.strftime("%Y-%m-%d")
        spl["alpha_numerator"] = pd.to_numeric(spl["numerator"], errors="coerce")
        spl["alpha_denominator"] = pd.to_numeric(spl["denominator"], errors="coerce")
        den = spl["alpha_denominator"].where(spl["alpha_denominator"] > 0, 1.0)
        spl["alpha_share"] = spl["alpha_numerator"] / den - 1.0
        spl = spl[["code", "date", "alpha_share", "alpha_numerator", "alpha_denominator"]]
        spl = spl.groupby(["code", "date"], as_index=False).agg(
            alpha_share=("alpha_share", "first"),
            alpha_numerator=("alpha_numerator", "first"),
            alpha_denominator=("alpha_denominator", "first"),
        )

    out = div.merge(spl, on=["code", "date"], how="outer")
    out["alpha_D"] = out["alpha_D"].fillna(0.0)
    out["alpha_share"] = out["alpha_share"].fillna(0.0)
    out["has_alpha_D"] = out["alpha_D"] > 0
    out["has_alpha_share"] = out["alpha_share"].abs() > 1e-9
    out = out.sort_values(["code", "date"]).reset_index(drop=True)
    out["date"] = pd.to_datetime(out["date"]).dt.date
    out["alpha_announce_date"] = pd.to_datetime(out["alpha_announce_date"]).dt.date
    out["alpha_pay_date"] = pd.to_datetime(out["alpha_pay_date"]).dt.date
    return out[cols]


def _sort_flags(flags: list[str]) -> list[str]:
    uniq = list(dict.fromkeys(flags))
    uniq.sort(key=lambda name: FLAG_INDEX.get(name, len(FLAG_ORDER)))
    return uniq


def _flags_to_list(value: Any) -> list[str]:
    if value is None or (isinstance(value, float) and value != value):
        return []
    if isinstance(value, str):
        return [f for f in value.split(";") if f]
    return [str(f) for f in value]


def _date_str(value: Any) -> str:
    if value is None or (isinstance(value, float) and value != value):
        return ""
    if isinstance(value, str):
        return value[:10]
    try:
        return pd.Timestamp(value).strftime("%Y-%m-%d")
    except Exception:
        return ""


def _code_group(code: str) -> str:
    if code.startswith(("200", "900")):
        return "b_share"
    if code.startswith("920"):
        return "bj_920"
    return "a_share"


def _cnt(series_or_list: Any) -> dict[str, int]:
    """Counter → {str(key): int}（模块级，overlay/staging 共用）。"""
    return {str(k): int(v) for k, v in Counter(series_or_list).items()}


def overlay_ledger(
    db_ledger: pd.DataFrame,
    alpha_events: pd.DataFrame,
    *,
    alpha_start: str = "2015-01-01",
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    """DB 账本 + AlphaPilot 事件 → combined 账本、diff 清单、统计（纯函数）。

    DB 为主；冲突不覆盖（保留 DB 主值 + Alpha 原值列 + flags）；Alpha 独有新增；quarantine 占位保留不应用。
    """
    db = db_ledger.copy()
    db["event_date_str"] = db["event_date"].map(_date_str)
    db["stock_code"] = db["stock_code"].astype(str)
    alpha = alpha_events.copy()
    alpha["date_str"] = alpha["date"].map(_date_str)
    alpha_by_key = {(str(r.code), r.date_str): r for r in alpha.itertuples(index=False)}
    diff_records: list[dict[str, Any]] = []
    combined_rows: list[dict[str, Any]] = []
    diff_counts: Counter[str] = Counter()

    def _alpha_fields(ar: Any) -> dict[str, Any]:
        if ar is None:
            return {
                "alpha_D": None, "alpha_share": None, "alpha_numerator": None, "alpha_denominator": None,
                "alpha_announce_date": None, "alpha_pay_date": None, "alpha_announcement": None,
            }
        return {
            "alpha_D": float(ar.alpha_D), "alpha_share": float(ar.alpha_share),
            "alpha_numerator": ar.alpha_numerator, "alpha_denominator": ar.alpha_denominator,
            "alpha_announce_date": ar.alpha_announce_date, "alpha_pay_date": ar.alpha_pay_date,
            "alpha_announcement": ar.alpha_announcement,
        }

    def _diff_row(base: dict[str, Any], types: list[str], note: str) -> None:
        if not types:
            return
        diff_records.append({**base, "diff_types": ";".join(_sort_flags(types)), "note": note})
        for t in types:
            diff_counts[t] += 1

    db_keys_seen: set[tuple[str, str]] = set()
    for row in db.itertuples(index=False):
        code = str(row.stock_code)
        dt_str = str(row.event_date_str)
        db_keys_seen.add((code, dt_str))
        ar = alpha_by_key.get((code, dt_str))
        old = {col: getattr(row, col, None) for col in LEDGER_COLS}
        old["event_date"] = pd.Timestamp(dt_str).date()
        flags = _flags_to_list(old.get("flags"))
        status = str(old.get("status") or "")
        dbD = float(old.get("cash_per_share") or 0.0)
        dbB = float(old.get("bonus_per_share") or 0.0)
        dbT = float(old.get("transfer_per_share") or 0.0)
        dbS = dbB + dbT
        dbR = float(old.get("rights_ratio") or 0.0)
        sources = str(old.get("sources") or "")
        a = _alpha_fields(ar)
        extra = {
            "event_source": "db", "alpha_match": "alpha_absent" if dt_str >= alpha_start else "alpha_out_of_range",
            "overlay_action": "db_only", **a,
        }
        base_diff = {
            "stock_code": code, "event_date": old["event_date"], "code_group": _code_group(code),
            "db_D": dbD, "db_B": dbB, "db_T": dbT, "db_share": dbS, "db_R": dbR,
            "db_status": status, "db_flags": ";".join(flags),
            **{k: a[k] for k in ("alpha_D", "alpha_share", "alpha_numerator", "alpha_denominator",
                                 "alpha_announce_date", "alpha_pay_date", "alpha_announcement")},
        }
        diff_types: list[str] = []
        notes: list[str] = []

        if status == STATUS_QUARANTINED:
            extra["event_source"] = "db_quarantine"
            extra["alpha_match"] = "db_quarantine_placeholder"
            extra["overlay_action"] = "quarantine_kept"
            if ar is not None:
                flags.append("alpha_overlap_quarantine_placeholder")
                diff_types.append("alpha_overlap_quarantine_placeholder")
                notes.append("DB quarantine placeholder (never applied); Alpha same-date raw preserved")
            # quarantine 行保持原值/状态/金额，不合并 Alpha。
            rec = {**old, **extra, "flags": ";".join(_sort_flags(flags))}
            combined_rows.append(rec)
            _diff_row(base_diff, diff_types, "; ".join(notes))
            continue

        if ar is None:
            # DB-only 真实事件。
            if dt_str >= alpha_start:
                if dbD > 0:
                    flags.append("alpha_cash_missing")
                    diff_types.append("db_cash_only_alpha_absent")
                    notes.append("DB cash event 2015+ with no AlphaPilot dividend on same date")
                if dbS > 1e-9:
                    flags.append("alpha_split_missing")
                    diff_types.append("db_share_only_alpha_absent")
                    notes.append("DB share event 2015+ with no AlphaPilot split on same date")
                if dbR > 0 and not diff_types:
                    diff_types.append("db_rights_only_alpha_unsupported")
                    notes.append("DB rights event; AlphaPilot has no rights data")
            rec = {**old, **extra, "flags": ";".join(_sort_flags(flags))}
            combined_rows.append(rec)
            _diff_row(base_diff, diff_types, "; ".join(notes))
            continue

        # ── both DB & Alpha exist on same stock×date ─────────────────
        extra["event_source"] = "db+alpha"
        cash_state = "none"
        share_state = "none"
        added = False
        conflict = False
        aD = float(a["alpha_D"] or 0.0)
        aS = float(a["alpha_share"] or 0.0)
        # cash
        if aD > 0 and dbD > 0:
            d = abs(aD - dbD)
            if d <= CASH_MINOR_TOL:
                cash_state = "cash_exact"
            elif d <= CASH_TOL:
                cash_state = "cash_minor"
                flags.append("alpha_cash_minor_diff")
                diff_types.append("alpha_cash_minor_diff")
                notes.append(f"cash diff {d:.6g} in (0.0005,0.005]: minor")
            else:
                cash_state = "cash_conflict"
                flags.append("alpha_cash_conflict")
                diff_types.append("alpha_cash_conflict")
                notes.append(f"cash conflict: DB {dbD:g} kept vs Alpha {aD:g} (diff {d:.6g})")
                conflict = True
        elif aD > 0 and dbD == 0:
            old["cash_per_share"] = aD
            old["dividend_source"] = "alpha"
            cash_state = "alpha_cash_added_on_db"
            flags.append("alpha_cash_added_on_db")
            diff_types.append("alpha_cash_added_on_db")
            notes.append(f"DB had no cash on this date; Alpha cash {aD:g} added")
            added = True
        elif dbD > 0 and aD == 0:
            cash_state = "db_cash_alpha_absent"
            flags.append("alpha_cash_missing")
            diff_types.append("db_cash_only_alpha_absent")
            notes.append("DB cash event; AlphaPilot has no dividend row for this stock×date")
        # share
        if aS > 1e-9 and dbS > 1e-9:
            d = abs(aS - dbS)
            if d <= SHARE_MINOR_TOL:
                share_state = "share_exact"
            elif d <= SHARE_TOL:
                share_state = "share_minor"
                flags.append("alpha_split_minor_diff")
                diff_types.append("alpha_split_minor_diff")
                notes.append(f"split diff {d:.6g} in (0.0005,0.005]: minor")
            else:
                share_state = "share_conflict"
                flags.append("alpha_split_conflict")
                diff_types.append("alpha_split_conflict")
                notes.append(f"split conflict: DB mult {1 + dbS:.6g} kept vs Alpha {1 + aS:.6g} (diff {d:.6g})")
                conflict = True
        elif aS > 1e-9 and dbS <= 1e-9:
            old["bonus_per_share"] = aS
            old["transfer_per_share"] = 0.0
            old["share_source"] = "alpha"
            old["share_event_class"] = SHARE_CLASS_ALPHA_SPLIT if aS > 0 else SHARE_CLASS_ALPHA_REVERSE
            if aS < 0:
                flags.append("alpha_reverse_split")
            share_state = "alpha_split_added_on_db"
            flags.append("alpha_split_added_on_db")
            diff_types.append("alpha_split_added_on_db")
            notes.append(f"DB had no share event on this date; Alpha multiplier {1 + aS:.6g} added (B={aS:g})")
            added = True
        elif dbS > 1e-9 and aS <= 1e-9:
            share_state = "db_share_alpha_absent"
            flags.append("alpha_split_missing")
            diff_types.append("db_share_only_alpha_absent")
            notes.append("DB share event; AlphaPilot has no split on this stock×date")
        elif aS < -1e-9 and dbS <= 1e-9:
            # 罕见缩股/反向拆并：单独加负 bonus。
            old["bonus_per_share"] = aS
            old["share_source"] = "alpha"
            old["share_event_class"] = SHARE_CLASS_ALPHA_REVERSE
            flags.extend(["alpha_reverse_split", "alpha_split_added_on_db"])
            diff_types.extend(["alpha_split_added_on_db"])
            notes.append(f"Alpha reverse split {1 + aS:g} added")
            share_state = "alpha_reverse_added_on_db"
            added = True

        if conflict or added:
            status = STATUS_UNRESOLVED if status == STATUS_UNRESOLVED else STATUS_PROVISIONAL
            old["status"] = status
        status = str(old.get("status") or status)
        extra["alpha_match"] = "+".join(x for x in (cash_state, share_state) if x != "none") or "none"
        extra["overlay_action"] = "conflict_keep_db" if conflict else ("alpha_added_to_db" if added else "agree_or_db_only")
        alpha_src = [p for p in (cash_state, share_state) if p != "none"]
        if alpha_src:
            sources = f"{sources};alpha={','.join(alpha_src)}" if sources else f"alpha={','.join(alpha_src)}"
        rec = {**old, **extra, "sources": sources, "flags": ";".join(_sort_flags(flags))}
        combined_rows.append(rec)
        _diff_row(base_diff, diff_types, "; ".join(notes))

    # ── Alpha-only events (DB 无真实事件) ───────────────────────────────
    for (code, dt_str), ar in sorted(alpha_by_key.items()):
        if (code, dt_str) in db_keys_seen:
            continue
        aD = float(ar.alpha_D or 0.0)
        aS = float(ar.alpha_share or 0.0)
        flags = ["alpha_only"]
        if aD > 0:
            flags.append("alpha_cash_added")
        if aS > 0:
            flags.extend(["alpha_split_added"])
        elif aS < 0:
            flags.extend(["alpha_split_added", "alpha_reverse_split"])
        class_ = "none" if abs(aS) <= 1e-9 else (SHARE_CLASS_ALPHA_SPLIT if aS > 0 else SHARE_CLASS_ALPHA_REVERSE)
        base = {col: None for col in LEDGER_COLS}
        base.update({
            "stock_code": code, "event_date": pd.Timestamp(dt_str).date(),
            "cash_per_share": aD, "bonus_per_share": aS if aS > 0 else 0.0,
            "transfer_per_share": 0.0,
            "cash_source": None,
            "dividend_source": "alpha" if aD > 0 else None,
            "share_source": "alpha" if abs(aS) > 1e-9 else None,
            "announcement_date": ar.alpha_announce_date,
            "share_event_class": class_, "status": STATUS_PROVISIONAL,
            "flags": ";".join(_sort_flags(flags)),
            "sources": ";".join([p for p in ("cash=alpha" if aD > 0 else "", "share=alpha" if abs(aS) > 1e-9 else "") if p]),
            "event_source": "alpha", "overlay_action": "add_alpha",
            "alpha_match": ("alpha_added_" + ("both" if aD > 0 and abs(aS) > 1e-9 else ("cash" if aD > 0 else "split"))),
            **{k: v for k, v in _alpha_fields(ar).items()},
        })
        if aS < 0:
            base["bonus_per_share"] = aS  # 负 bonus 表达缩股乘数 (1+B)
        combined_rows.append(base)
        diff_types = ["alpha_added"]
        note = f"Alpha-only event: D={aD:g}, share={aS:g}"
        if aD > 0 and abs(aS) <= 1e-9:
            diff_types.append("alpha_added_cash_only")
        elif aD <= 0 and abs(aS) > 1e-9:
            diff_types.append("alpha_added_split_only")
        else:
            diff_types.append("alpha_added_both")
        _diff_row({
            "stock_code": code, "event_date": base["event_date"], "code_group": _code_group(code),
            "db_D": None, "db_B": None, "db_T": None, "db_share": None, "db_R": None,
            "db_status": None, "db_flags": "",
            "alpha_D": aD, "alpha_share": aS, "alpha_numerator": ar.alpha_numerator,
            "alpha_denominator": ar.alpha_denominator,
            "alpha_announce_date": ar.alpha_announce_date, "alpha_pay_date": ar.alpha_pay_date,
            "alpha_announcement": ar.alpha_announcement,
        }, diff_types, note)

    combined = pd.DataFrame(combined_rows, columns=LEDGER_COLS + ALPHA_AUDIT_COLS)
    combined["event_date"] = pd.to_datetime(combined["event_date"]).dt.date
    combined = combined.sort_values(["stock_code", "event_date"]).reset_index(drop=True)
    diff = pd.DataFrame(diff_records, columns=DIFF_COLS)
    if len(diff):
        diff["event_date"] = pd.to_datetime(diff["event_date"]).dt.date
        diff = diff.sort_values(["stock_code", "event_date"]).reset_index(drop=True)
    # 统一可选日期列为 ISO 字符串（DB Timestamp 与 Alpha date 混用会令 pyarrow 报错）。
    opt_dates = ("announcement_date", "funding_announce_date", "funding_list_date",
                 "alpha_announce_date", "alpha_pay_date")
    for frame in (combined, diff):
        for col in opt_dates:
            if col in frame.columns:
                frame[col] = frame[col].map(lambda v: None if pd.isna(v) else str(v)[:10])

    # ── stats ─────────────────────────────────────────────────────────
    flag_counts: Counter[str] = Counter()
    for fl in combined["flags"].fillna(""):
        for f in str(fl).split(";"):
            if f:
                flag_counts[f] += 1
    # 2015+ & delisted / 后缀统计由调用层补充；这里给纯 overlay 统计。
    summary = {
        "combined": {
            "rows": int(len(combined)), "stocks": int(combined["stock_code"].nunique()),
            "db_ledger_rows": int(len(db)), "alpha_events": int(len(alpha)),
            "event_source": _cnt(combined["event_source"]),
            "overlay_action": _cnt(combined["overlay_action"]),
            "alpha_match_top": _cnt(combined["alpha_match"]).most_common(20) if False else dict(_cnt(combined["alpha_match"]).items()),
            "status": _cnt(combined["status"]),
            "flags_alpha": {k: v for k, v in flag_counts.items() if k.startswith("alpha")},
            "flags_all": dict(flag_counts),
            "date_min": str(combined["event_date"].min()), "date_max": str(combined["event_date"].max()),
        },
        "diff": {
            "rows": int(len(diff)), "counts": dict(diff_counts),
            "by_code_group": _cnt(diff["code_group"]),
        },
        "alpha_events": {
            "rows": int(len(alpha)), "stocks": int(alpha["code"].nunique()),
            "div_only": int((alpha["has_alpha_D"] & ~alpha["has_alpha_share"]).sum()),
            "split_only": int((~alpha["has_alpha_D"] & alpha["has_alpha_share"]).sum()),
            "both": int((alpha["has_alpha_D"] & alpha["has_alpha_share"]).sum()),
            "alpha_only_added": int((~alpha["code"].str.cat(alpha["date"].astype(str), sep="|").isin(
                db["stock_code"].str.cat(db["event_date_str"], sep="|"))).sum()),
        },
    }
    return combined, diff, summary


def build_staging(
    db_ledger_path: str | Path = DEFAULT_DB_LEDGER,
    alpha_dir: str | Path = DEFAULT_ALPHA_DIR,
    terminal_path: str | Path = DEFAULT_TERMINAL,
    out_dir: str | Path = DEFAULT_OUT_DIR,
    *,
    write: bool = True,
) -> dict[str, Any]:
    """读 DB 账本 + AlphaPilot parquet → 计算并写 staging（不触碰正式库）。"""
    t0 = time.time()
    db_ledger = pd.read_parquet(db_ledger_path)
    alpha_dir = Path(alpha_dir)
    dividends = pd.read_parquet(alpha_dir / "dividends" / "cn.parquet")
    splits = pd.read_parquet(alpha_dir / "splits" / "cn.parquet")
    alpha_events = build_alpha_event_table(dividends, splits)
    combined, diff, summary = overlay_ledger(db_ledger, alpha_events)
    terminal = pd.read_parquet(terminal_path) if Path(terminal_path).exists() else pd.DataFrame()
    terminal_a = set(terminal.loc[terminal.get("market_group", pd.Series(dtype=str)) == "a_share", "stock_code"].astype(str)) if len(terminal) and "market_group" in terminal else set()
    alpha_codes = set(alpha_events["code"].astype(str))

    db_real = db_ledger[db_ledger["status"] != STATUS_QUARANTINED].copy()
    db_real["event_date_str"] = db_real["event_date"].map(_date_str)
    db_real_keys = set(zip(db_real["stock_code"].astype(str), db_real["event_date_str"], strict=True))
    alpha_keys = set(zip(alpha_events["code"], alpha_events["date"].map(_date_str), strict=True))
    new_keys = alpha_keys - db_real_keys
    dry = db_ledger.copy()
    dry["event_date_str"] = dry["event_date"].map(_date_str)
    quar_keys = set(zip(dry.loc[dry["status"] == STATUS_QUARANTINED, "stock_code"].astype(str), dry.loc[dry["status"] == STATUS_QUARANTINED, "event_date_str"], strict=True))
    overlap_quarantine = len(alpha_keys & quar_keys)

    # 2015+ coverage
    db15 = db_real[db_real["event_date_str"] >= "2015-01-01"]
    a15 = alpha_events[alpha_events["date"].astype(str) >= "2015-01-01"]
    # DB→Alpha matches / conflicts
    alpha_match_cols = alpha_events.copy()
    alpha_match_cols["date_str"] = alpha_match_cols["date"].map(_date_str)
    jj = db15.merge(
        alpha_match_cols[["code", "date_str", "alpha_D", "alpha_share", "alpha_numerator",
                          "alpha_denominator", "alpha_announce_date", "alpha_pay_date", "alpha_announcement"]],
        left_on=["stock_code", "event_date_str"], right_on=["code", "date_str"], how="left",
    )
    jj["alpha_D"] = pd.to_numeric(jj["alpha_D"], errors="coerce").fillna(0.0)
    jj["alpha_share"] = pd.to_numeric(jj["alpha_share"], errors="coerce").fillna(0.0)
    jj["dbD"] = pd.to_numeric(jj["cash_per_share"], errors="coerce").fillna(0.0)
    jj["dbS"] = pd.to_numeric(jj["bonus_per_share"], errors="coerce").fillna(0.0) + pd.to_numeric(jj["transfer_per_share"], errors="coerce").fillna(0.0)
    both_cash = jj[(jj["dbD"] > 0) & (jj["alpha_D"] > 0)].copy()
    both_cash["diff"] = (both_cash["dbD"] - both_cash["alpha_D"]).abs()
    both_share = jj[(jj["dbS"] > 1e-9) & (jj["alpha_share"].abs() > 1e-9)].copy()
    both_share["diff"] = (both_share["dbS"] - both_share["alpha_share"]).abs()

    def _bins(series: pd.Series) -> dict[str, int]:
        return {
            "<=0.0005": int((series <= 0.0005).sum()),
            "0.0005-0.005": int(((series > 0.0005) & (series <= 0.005)).sum()),
            ">0.005": int((series > 0.005).sum()),
        }

    # DB-only missing 2015+ (Alpha absent) — split groups
    db_only_cash = jj[(jj["dbD"] > 0) & (jj["alpha_D"] == 0)]
    db_only_share = jj[(jj["dbS"] > 1e-9) & (jj["alpha_share"].abs() <= 1e-9)]
    def _grp(frame: pd.DataFrame) -> dict[str, int]:
        return _cnt(frame["stock_code"].map(lambda c: _code_group(str(c))))

    delisted_info = {}
    tl = terminal.copy() if len(terminal) else pd.DataFrame()
    if len(tl):
        tl["code"] = tl["stock_code"].astype(str)
        alpha_new_by_code = Counter(k[0] for k in new_keys)
        alpha_any = alpha_events.groupby("code").size().to_dict()
        term_a = tl[tl.get("market_group", "") == "a_share"].copy() if "market_group" in tl else tl.copy()
        term_a["in_alpha"] = term_a["code"].isin(alpha_codes)
        term_a["alpha_events_n"] = term_a["code"].map(lambda c: int(alpha_any.get(c, 0)))
        term_a["new_events_n"] = term_a["code"].map(lambda c: int(alpha_new_by_code.get(c, 0)))
        term_a["has_local_price"] = pd.to_numeric(term_a.get("price_rows", 0), errors="coerce").fillna(0) > 0
        delisted_info = {
            "terminal_rows": int(len(tl)), "terminal_a_share": int(len(term_a)),
            "terminal_a_with_alpha_any": int(term_a["in_alpha"].sum()),
            "terminal_a_with_new_alpha_events": int((term_a["new_events_n"] > 0).sum()),
            "terminal_a_new_event_total": int(term_a["new_events_n"].sum()),
            "terminal_a_alpha_event_total": int(term_a["alpha_events_n"].sum()),
            "terminal_a_with_local_price": int(term_a["has_local_price"].sum()),
            "terminal_a_with_alpha_and_local_price": int((term_a["in_alpha"] & term_a["has_local_price"]).sum()),
            "terminal_a_with_alpha_no_local_price": int((term_a["in_alpha"] & ~term_a["has_local_price"]).sum()),
            "terminal_a_without_alpha": int((~term_a["in_alpha"]).sum()),
            "terminal_a_selected": {
                c: {
                    "in_terminal": c in terminal_a,
                    "alpha_any": int(alpha_any.get(c, 0)),
                    "alpha_new": int(alpha_new_by_code.get(c, 0)),
                    "local_price": bool(term_a.loc[term_a["code"] == c, "has_local_price"].iloc[0]) if (term_a["code"] == c).any() else False,
                }
                for c in ["600001", "600002", "600003", "600005", "600087", "000562", "600632", "000016", "002018", "300372", "600806", "000018", "000023"]
            },
        }

    # new events classification
    new_df = alpha_events[alpha_events["code"].astype(str).str.cat(alpha_events["date"].map(_date_str), sep="|").isin({f"{c}|{d}" for c, d in new_keys})].copy()
    new_df["group"] = new_df["code"].map(lambda c: "terminal_a" if c in terminal_a else ("b_share" if _code_group(c) != "a_share" else "listed_or_other"))
    new_df["year"] = new_df["date"].map(lambda d: str(d)[:4])
    new_stats = {
        "total": int(len(new_df)), "stocks": int(new_df["code"].nunique()),
        "div_only": int((new_df["has_alpha_D"] & ~new_df["has_alpha_share"]).sum()),
        "split_only": int((~new_df["has_alpha_D"] & new_df["has_alpha_share"]).sum()),
        "both": int((new_df["has_alpha_D"] & new_df["has_alpha_share"]).sum()),
        "group": _cnt(new_df["group"]),
        "by_year": {str(y): int((new_df["year"] == str(y)).sum()) for y in range(2014, 2027)},
    }

    # conflict samples from diff
    def _samples(dtype: str, n: int = 8) -> list[dict[str, Any]]:
        sub = diff[diff["diff_types"].str.contains(dtype, regex=False)] if len(diff) else pd.DataFrame()
        if not len(sub):
            return []
        cols = ["stock_code", "event_date", "diff_types", "db_D", "db_B", "db_T", "db_share", "db_status", "alpha_D", "alpha_share", "alpha_numerator", "alpha_denominator"]
        rows = sub[cols].head(n).copy()
        rows["event_date"] = rows["event_date"].astype(str)
        return rows.to_dict("records")

    stats: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "alpha_source": {
            "dividends_rows": int(len(dividends)), "dividends_codes": int(dividends["symbol"].map(normalize_alpha_symbol).nunique()),
            "dividends_date_min": str(pd.to_datetime(dividends["date"]).min().date()) if len(dividends) else None,
            "dividends_date_max": str(pd.to_datetime(dividends["date"]).max().date()) if len(dividends) else None,
            "splits_rows": int(len(splits)), "splits_codes": int(splits["symbol"].map(normalize_alpha_symbol).nunique()),
            "splits_date_min": str(pd.to_datetime(splits["date"]).min().date()) if len(splits) else None,
            "splits_date_max": str(pd.to_datetime(splits["date"]).max().date()) if len(splits) else None,
            "splits_ratio_quantiles": [round(float(x), 6) for x in (splits["numerator"] / splits["denominator"]).quantile([0, 0.5, 1])] if len(splits) else [],
            "splits_denominator_ne1": int((splits["denominator"] != 1).sum()) if len(splits) else 0,
            "splits_numerator_lt_denominator": int((splits["numerator"] < splits["denominator"]).sum()) if len(splits) else 0,
        },
        "ledger": summary["combined"],
        "diff": summary["diff"],
        "alpha_events": summary["alpha_events"],
        "alpha_new": new_stats,
        "matches": {
            "alpha_2015p_events": int(len(a15)),
            "db_2015p_real_events": int(len(db15)),
            "db_2015p_quarantine_events": int(len(dry[(dry["status"] == STATUS_QUARANTINED) & (dry["event_date_str"] >= "2015-01-01")])),
            "alpha_keys_new_vs_db_real": int(len(new_keys)),
            "overlap_alpha_with_db_quarantine_placeholder": int(overlap_quarantine),
            "cash_both": int(len(both_cash)), "cash_diff_bins": _bins(both_cash["diff"]) if len(both_cash) else {},
            "share_both": int(len(both_share)), "share_diff_bins": _bins(both_share["diff"]) if len(both_share) else {},
            "db_only_cash_2015p_alpha_absent": int(len(db_only_cash)),
            "db_only_cash_by_group": _grp(db_only_cash),
            "db_only_share_2015p_alpha_absent": int(len(db_only_share)),
            "db_only_share_by_group": _grp(db_only_share),
        },
        "delisted": delisted_info,
        "samples": {
            "alpha_cash_conflict": _samples("alpha_cash_conflict"),
            "alpha_split_conflict": _samples("alpha_split_conflict"),
            "alpha_cash_minor_diff": _samples("alpha_cash_minor_diff", 5),
            "alpha_split_minor_diff": _samples("alpha_split_minor_diff", 5),
            "alpha_added": _samples("alpha_added", 12),
            "alpha_cash_added_on_db": _samples("alpha_cash_added_on_db"),
            "alpha_split_added_on_db": _samples("alpha_split_added_on_db"),
        },
        "reconciliation": {
            "note": "root/lead 提到的 258 只退市未在本数据口径复现；本 staging 按 terminal_flags a_share=591、2015+ 退市/合并清单（gapfill exchange_lists 371 只中 281 只）口径统计，详见 alpha-overlay README。",
        },
        "elapsed_s": None,
    }
    stats["elapsed_s"] = round(time.time() - t0, 2)

    if write:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        combined.to_parquet(out / "actions-alpha-overlay.parquet", index=False)
        diff.to_parquet(out / "actions-alpha-diff.parquet", index=False)
        (out / "overlay_stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        # 审计样本：关键代码的 combined + diff
        for code in ["000001", "600519", "000018", "000750", "000736", "002831", "600005", "000016", "002018", "300372", "600087", "600001"]:
            rows = combined[combined["stock_code"] == code].copy()
            rows["event_date"] = rows["event_date"].astype(str)
            for col in ("announcement_date", "funding_announce_date", "funding_list_date", "alpha_announce_date", "alpha_pay_date"):
                if col in rows.columns:
                    rows[col] = rows[col].astype(str).replace("NaT", "")
            (out / f"combined_sample_{code}.json").write_text(json.dumps(rows.to_dict("records"), ensure_ascii=False, indent=1), encoding="utf-8")
            drows = diff[diff["stock_code"] == code].copy() if len(diff) else diff
            if len(drows):
                drows["event_date"] = drows["event_date"].astype(str)
                (out / f"diff_sample_{code}.json").write_text(json.dumps(drows.to_dict("records"), ensure_ascii=False, indent=1), encoding="utf-8")
        stats["wrote"] = str(out)
        (out / "overlay_stats.json").write_text(json.dumps(stats, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    stats["wrote"] = str(out_dir)
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build AlphaPilot corporate-action overlay/combined staging")
    parser.add_argument("--db-ledger", default=str(DEFAULT_DB_LEDGER))
    parser.add_argument("--alpha-dir", default=str(DEFAULT_ALPHA_DIR))
    parser.add_argument("--terminal", default=str(DEFAULT_TERMINAL))
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    parser.add_argument("--no-write", action="store_true")
    args = parser.parse_args(argv)
    if not Path(args.db_ledger).exists():
        print(f"DB ledger not found: {args.db_ledger}", file=sys.stderr)
        return 2
    stats = build_staging(args.db_ledger, args.alpha_dir, args.terminal, args.out_dir, write=not args.no_write)
    print(json.dumps({
        "combined_rows": stats["ledger"]["rows"], "combined_stocks": stats["ledger"]["stocks"],
        "event_source": stats["ledger"]["event_source"], "status": stats["ledger"]["status"],
        "alpha_new": stats["alpha_new"], "diff_counts": stats["diff"]["counts"],
        "matches": {k: v for k, v in stats["matches"].items() if k not in ("db_only_cash_by_group", "db_only_share_by_group")},
        "delisted": {k: v for k, v in stats["delisted"].items() if k != "terminal_a_selected"},
        "wrote": stats["wrote"],
    }, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
