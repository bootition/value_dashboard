"""构建带真实年报公告证据的 capco 行业 PIT staging（task-41，2026-12-18）。

为什么
------
第二轮红队 R4 / 数据复审（`review2-engine-redteam.md`、`backtest-fix-p0-report.md`）指出：
`industry.parquet` 只有法定披露截止日（+ FRD 最大公告日），缺 `statutory_deadline`、
`actual_announcement_at`、`announcement_evidence_ref` 与白名单 `availability_basis`，
P 模式 `pit_verified` 永远不可用。本脚本用**真实年报首次可见证据**重建行业 staging：

- **1990–2014 年年报**：正式库 v54 `csmar_long_financial_observation` 的
  `row_kind='original_period_end'` + `timing_certified=True` + `announcement_date`（FAR Annodt）
  非空行；同一 `(stock, period_end=YYYY-12-31)` 多字段行取**最早可见**原件（并检测冲突）。
- **2015+ 年年报**：`alpha-history-staging/normalized/financial_observations.parquet` 中
  `observation_kind='annual_report'`、`usable_pit_candidate=True`、`announcement_id/date/available_at`
  非空的行；**优先 `revision_kind='first_observed'`**，多版本取最早可见原件（冲突留痕）。
  不使用 `express_report` / `forecast` / `quarterly_report` / `comparative_opening`。
- 仅 `report_date=YYYY-12-31` 的 capco 行可获年报证据；季度/半年行没有"年报证据"，
  保持 `statutory_deadline_only`。

时点口径（保守）
----------------
- `statutory_deadline` = capco 观测的 `available_at`（DB `industry_observation`，=法定披露截止日：
  Q1/年报→4-30、H1→8-31、Q3→10-31）。
- `actual_announcement_at` = 证据的 `available_at`（date-only 保守：公告日后的严格下一交易日 00:00，
  datetime）。
- `available_at = max(statutory_deadline, actual_announcement_at)`（datetime）。
- `availability_basis='max_statutory_and_announcement'` 仅当证据齐全；
  `certified=True` 仅证据齐全行（证据驱动候选，**待独立复审，不是最终认证**）；
  其余 `availability_basis='statutory_deadline_only'`、`certified=False`。
- `announcement_evidence_ref` 非空：`csmar:{observation_key}|file:{source_file}|row:{source_row_no}`
  或 `alphapilot:{announcement_id}:{observation_key}`。

重要假设与局限（不得省略）
--------------------------
1. **年报披露日 ≠ 行业标签实际公开日**：用该期年报的首次可见日作为该报告期行业标签的"可知日"
   是一个**保守代理**——它的前提是"行业归属随年报披露才首次可被市场确认"。实际可能更早
   （招股书/季报/临时公告/公司官网已披露），也可能因 CSMAR/协会追溯回填而与年报不严格同步；
   因此本 staging 只解决"不早于年报可见"，不证明"行业分类在年报日已正式生效"。
2. CSMAR `Annodt` 是 FAR 供应商字段（v54 timing_certified 仅表示该行可定时，不是公告级独立认证）；
   Alpha `usable_pit_candidate` 也只是候选（源 `pit_certified=0`），且 `available_at` 是日级保守
   下一交易日，不是分钟级公告时刻。
3. Alpha 2015+ 同一 stock-year 存在多公告/多版本（本轮实测 22,691 / 48,403 组有冲突），
   取"优先 first_observed + 最早 available_at + 最早公告日 + 最小 announcement_id"为近似；
   同日多公告（8,535 组）只能确定性取最小 ID，无法证明先后。
4. 覆盖缺口：1990–2014 仅 CSMAR FAR 原始年报可得的 `2,715` 只（正式库 long 共 2,917 只，
   其余 mainly comparative_opening / timing 不可证）；2015+ 视 Alpha 可用性；2025 年 capco
   没有 12-31 年报行（capco 止于 2025-03-31），故 2025 年报证据覆盖为 0 行（非缺失错误）。
5. 本脚本仅写 `.planning/.../industry-evidence-staging/`；不写正式库、不改 schema/shared。

用法
----
    python scripts/build_industry_evidence_staging.py
    python scripts/build_industry_evidence_staging.py --db ... --alpha-parquet ... --out-dir ...
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

DEFAULT_OUT_DIR = PROJECT_ROOT / ".planning" / "2026-12-17-backtest-completion" / "industry-evidence-staging"
DEFAULT_ALPHA_PARQUET = (
    PROJECT_ROOT / ".planning" / "2026-12-17-backtest-completion" / "alpha-history-staging"
    / "normalized" / "financial_observations.parquet"
)
EVIDENCE_SCHEMA_VERSION = "industry_evidence_v1"
CSMAR_DOMAIN = "csmar_1990_2014"
ALPHA_DOMAIN = "alpha_2015_2025"
NO_DOMAIN = "none"

BASIS_MAX = "max_statutory_and_announcement"
BASIS_STATUTORY = "statutory_deadline_only"
STATUS_MATCHED = "actual_announcement_evidence_matched"
STATUS_MISSING = "no_actual_announcement_evidence"
CERTIFICATION_STAGE = "evidence_candidate_pending_independent_review"

EVIDENCE_KIND_CSMAR = "csmar_far_annodt_original_period_end"
EVIDENCE_KIND_ALPHA = "alphapilot_annual_report_announcement"
EVIDENCE_CONFIDENCE_CSMAR = "timing_certified_far_annodt_date_only_next_trading_day"
EVIDENCE_CONFIDENCE_ALPHA = "usable_pit_candidate_annual_report_date_only_next_trading_day"

#: 旧 `backtest-staging/industry.parquet` 的 13 列（全部保留；值按新口径重算）。
OLD_INDUSTRY_COLUMNS: tuple[str, ...] = (
    "stock_code", "report_date", "taxonomy", "taxonomy_version",
    "level1_code", "level1_name", "level2_code", "level2_name",
    "available_at", "availability_basis", "source", "disclosure_source", "certified",
)
#: 本轮新增/证据列。
NEW_EVIDENCE_COLUMNS: tuple[str, ...] = (
    "statutory_deadline", "actual_announcement_at", "announcement_evidence_ref",
    "announcement_date", "announcement_id",
    "evidence_status", "evidence_kind", "evidence_confidence", "evidence_source",
    "evidence_domain", "evidence_candidates", "evidence_conflict", "evidence_earliest_ties",
    "evidence_source_file", "evidence_source_row_no", "evidence_observation_key",
    "evidence_revision_kind", "evidence_announcement_source", "coverage_gap", "certification_stage",
)
#: capco 源表的额外来源/映射列（一并保留，便于审计；非旧 industry.parquet 列）。
CAPCO_PROVENANCE_COLUMNS: tuple[str, ...] = (
    "legacy_indcd", "legacy_indcd_name", "legacy_same_code", "in_new_scope",
)

CSMAR_EVIDENCE_COLUMNS: tuple[str, ...] = (
    "stock_code", "report_date", "row_kind", "timing_certified", "announcement_date",
    "available_at", "observation_key", "source_file", "source_row_no",
    "announcement_source", "source", "timing_status",
)
ALPHA_EVIDENCE_COLUMNS: tuple[str, ...] = (
    "stock_code", "report_date", "observation_kind", "usable_pit_candidate",
    "announcement_id", "announcement_date", "available_at", "observation_key",
    "revision_kind", "first_disclosure_status", "source", "source_file", "source_row_no",
    "quarantine", "ambiguous_same_day",
)
UNIFIED_EVIDENCE_COLUMNS: tuple[str, ...] = (
    "stock_code", "report_date", "ev_available_at", "ev_announcement_date", "ev_announcement_id",
    "ev_observation_key", "ev_source_file", "ev_source_row_no", "ev_announcement_source",
    "ev_revision_kind", "ev_candidates", "ev_conflict", "ev_earliest_ties",
    "ev_kind", "ev_confidence", "ev_source", "ev_domain",
)


# ─── 小工具 ────────────────────────────────────────────────────────


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and pd.isna(value):
        return None
    text = str(value).strip()
    if text.lower() in {"", "none", "nan", "nat", "null"}:
        return None
    return text


def _bool_series(series: pd.Series) -> pd.Series:
    """None/NaN/NA 安全的严格布尔列（只有真值才为 True）。"""

    def cast(value: Any) -> bool:
        if value is None or value is pd.NA:
            return False
        try:
            if bool(pd.isna(value)):
                return False
        except (TypeError, ValueError):
            pass
        return bool(value)

    return series.map(cast)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _resolve_db(explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit)
        if not path.exists():
            raise FileNotFoundError(f"--db 不存在: {path}")
        return path
    candidates: list[Path] = []
    import os

    env = os.environ.get("VD_DUCKDB_PATH")
    if env:
        candidates.append(Path(env))
    candidates.append(PROJECT_ROOT / "data" / "valuedashboard.duckdb")
    if len(PROJECT_ROOT.parents) > 2:
        candidates.append(PROJECT_ROOT.parents[2] / "data" / "valuedashboard.duckdb")
    for candidate in candidates:
        if candidate.exists():
            return candidate
    raise FileNotFoundError("找不到正式库 valuedashboard.duckdb；请用 --db 或 VD_DUCKDB_PATH 指定")


# ─── 证据筛选（纯函数，可单测）────────────────────────────────────


def select_csmar_evidence(frame: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, Any]]:
    """CSMAR 年报原始行 → 每 (stock, report_date) 最早可见 evidence。

    只收 `row_kind='original_period_end'`、`timing_certified`、`announcement_date`/`available_at`
    非空、`report_date` 为 12-31 且年份 ≤2014 的行；`comparative_opening` 与 2015+ 行剔除。
    同 stock-year 多字段行取 `(available_at, announcement_date, source_file, source_row_no,
    observation_key)` 最小者；冲突 = 该组候选出现多个 announcement_date 或 available_at。
    """
    work = frame.copy()
    for column in ("report_date", "announcement_date", "available_at"):
        work[column] = pd.to_datetime(work[column], errors="coerce")
    work["stock_code"] = work["stock_code"].astype(str).str.strip()
    work["row_kind"] = work["row_kind"].astype(str)
    work["timing_certified"] = _bool_series(work["timing_certified"])
    months = work["report_date"].dt.month
    days = work["report_date"].dt.day
    years = work["report_date"].dt.year
    mask = (
        (work["row_kind"] == "original_period_end")
        & work["timing_certified"]
        & work["announcement_date"].notna()
        & work["available_at"].notna()
        & (months == 12)
        & (days == 31)
        & (years <= 2014)
        & work["stock_code"].ne("")
    )
    cand = work[mask].copy()
    if cand.empty:
        return pd.DataFrame(columns=list(UNIFIED_EVIDENCE_COLUMNS)), {
            "candidate_rows": 0, "groups": 0, "conflict_groups": 0, "earliest_tie_groups": 0,
        }
    cand["announcement_date"] = cand["announcement_date"].dt.normalize()
    cand["available_at"] = cand["available_at"].dt.normalize()
    cand["source_file"] = cand["source_file"].map(_clean_text).fillna("")
    cand["observation_key"] = cand["observation_key"].map(_clean_text).fillna("")
    cand["source_row_no"] = pd.to_numeric(cand["source_row_no"], errors="coerce")
    cand = cand.sort_values(
        ["stock_code", "report_date", "available_at", "announcement_date", "source_file",
         "source_row_no", "observation_key"],
        kind="mergesort",
    )
    groups = cand.groupby(["stock_code", "report_date"], sort=False)
    stats: dict[str, Any] = {
        "input_rows": int(len(work)),
        "candidate_rows": int(len(cand)),
        "groups": int(groups.ngroups),
        "conflict_groups": 0,
        "earliest_tie_groups": 0,
        "selected_rows": 0,
        "unmatched_year_gt_2014_rows": int(
            (work["row_kind"] == "original_period_end").sum()
            - int((work["row_kind"] == "original_period_end")[mask].sum())
        ),
    }
    selected: list[dict[str, Any]] = []
    for (stock_code, report_date), group in groups:
        first = group.iloc[0]
        n_dates = int(group["announcement_date"].nunique())
        n_avail = int(group["available_at"].nunique())
        conflict = n_dates > 1 or n_avail > 1
        min_avail = group["available_at"].min()
        min_date = group["announcement_date"].min()
        earliest = group[(group["available_at"] == min_avail) & (group["announcement_date"] == min_date)]
        earliest_announcements = int(earliest["announcement_date"].nunique())
        tie = earliest_announcements > 1
        stats["conflict_groups"] += int(conflict)
        stats["earliest_tie_groups"] += int(tie)
        selected.append(
            {
                "stock_code": stock_code,
                "report_date": report_date,
                "ev_available_at": first["available_at"],
                "ev_announcement_date": first["announcement_date"],
                "ev_announcement_id": None,
                "ev_observation_key": _clean_text(first["observation_key"]),
                "ev_source_file": _clean_text(first["source_file"]),
                "ev_source_row_no": int(first["source_row_no"]) if pd.notna(first["source_row_no"]) else None,
                "ev_announcement_source": _clean_text(first.get("announcement_source")),
                "ev_revision_kind": None,
                "ev_candidates": int(len(group)),
                "ev_conflict": bool(conflict),
                "ev_earliest_ties": earliest_announcements,
                "ev_kind": EVIDENCE_KIND_CSMAR,
                "ev_confidence": EVIDENCE_CONFIDENCE_CSMAR,
                "ev_source": "csmar_long_financial_observation",
                "ev_domain": CSMAR_DOMAIN,
            }
        )
    out = pd.DataFrame(selected, columns=list(UNIFIED_EVIDENCE_COLUMNS))
    stats["selected_rows"] = int(len(out))
    return out, stats


def select_alpha_evidence(frame: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Alpha normalized 年报观测 → 每 (stock, report_date) 最早可见首次年报 evidence。

    只收 `observation_kind='annual_report'`、`usable_pit_candidate`、`announcement_id/date/
    available_at` 非空、`report_date` 为 12-31 且年份 ≥2015 的行；`express_report`/`forecast`/
    `quarterly_report` 一律剔除。选择：优先 `revision_kind='first_observed'`（若该组存在），
    再取 `(available_at, announcement_date, announcement_id, observation_key)` 最小者。
    """
    work = frame.copy()
    for column in ("report_date", "announcement_date", "available_at"):
        work[column] = pd.to_datetime(work[column], errors="coerce")
    work["stock_code"] = work["stock_code"].astype(str).str.strip()
    work["observation_kind"] = work["observation_kind"].astype(str)
    work["usable_pit_candidate"] = _bool_series(work["usable_pit_candidate"])
    work["quarantine"] = _bool_series(work["quarantine"]) if "quarantine" in work.columns else False
    work["announcement_id"] = work["announcement_id"].map(_clean_text)
    months = work["report_date"].dt.month
    days = work["report_date"].dt.day
    years = work["report_date"].dt.year
    mask = (
        (work["observation_kind"] == "annual_report")
        & work["usable_pit_candidate"]
        & ~work["quarantine"]
        & work["announcement_id"].notna()
        & work["announcement_date"].notna()
        & work["available_at"].notna()
        & (months == 12)
        & (days == 31)
        & (years >= 2015)
        & work["stock_code"].ne("")
    )
    cand = work[mask].copy()
    if cand.empty:
        return pd.DataFrame(columns=list(UNIFIED_EVIDENCE_COLUMNS)), {
            "input_rows": int(len(work)),
            "candidate_rows": 0, "groups": 0, "conflict_groups": 0, "earliest_tie_groups": 0,
            "groups_preferring_first_observed": 0, "groups_fallback_later_observed": 0,
            "excluded_other_kinds_rows": int(
                work["observation_kind"].isin(["express_report", "forecast", "quarterly_report"]).sum()
            ),
        }
    cand["announcement_date"] = cand["announcement_date"].dt.normalize()
    cand["available_at"] = cand["available_at"].dt.normalize()
    cand["revision_kind"] = cand["revision_kind"].map(_clean_text).fillna("unknown")
    cand["source_file"] = cand["source_file"].map(_clean_text).fillna("") if "source_file" in cand.columns else ""
    cand["observation_key"] = cand["observation_key"].map(_clean_text).fillna("")
    cand["source_row_no"] = pd.to_numeric(cand["source_row_no"], errors="coerce") if "source_row_no" in cand.columns else None
    cand = cand.sort_values(
        ["stock_code", "report_date", "available_at", "announcement_date", "announcement_id", "observation_key"],
        kind="mergesort",
    )
    stats: dict[str, Any] = {
        "input_rows": int(len(work)),
        "candidate_rows": int(len(cand)),
        "groups": int(cand.groupby(["stock_code", "report_date"]).ngroups),
        "conflict_groups": 0,
        "earliest_tie_groups": 0,
        "selected_rows": 0,
        "groups_preferring_first_observed": 0,
        "groups_fallback_later_observed": 0,
        "excluded_other_kinds_rows": int(
            work["observation_kind"].isin(["express_report", "forecast", "quarterly_report"]).sum()
        ),
    }
    selected: list[dict[str, Any]] = []
    for (stock_code, report_date), group in cand.groupby(["stock_code", "report_date"], sort=False):
        firsts = group[group["revision_kind"] == "first_observed"]
        if not firsts.empty:
            preferred = firsts
            stats["groups_preferring_first_observed"] += 1
        else:
            preferred = group
            stats["groups_fallback_later_observed"] += 1
        row = preferred.iloc[0]
        n_ids = int(group["announcement_id"].nunique())
        n_avail = int(group["available_at"].nunique())
        n_dates = int(group["announcement_date"].nunique())
        conflict = n_ids > 1 or n_avail > 1 or n_dates > 1
        min_avail = preferred["available_at"].min()
        earliest = preferred[preferred["available_at"] == min_avail]
        earliest_announcements = int(earliest["announcement_id"].nunique())
        tie = earliest_announcements > 1
        stats["conflict_groups"] += int(conflict)
        stats["earliest_tie_groups"] += int(tie)
        selected.append(
            {
                "stock_code": stock_code,
                "report_date": report_date,
                "ev_available_at": row["available_at"],
                "ev_announcement_date": row["announcement_date"],
                "ev_announcement_id": _clean_text(row["announcement_id"]),
                "ev_observation_key": _clean_text(row["observation_key"]),
                "ev_source_file": _clean_text(row["source_file"]) if "source_file" in row.index else None,
                "ev_source_row_no": int(row["source_row_no"]) if "source_row_no" in row.index and pd.notna(row["source_row_no"]) else None,
                "ev_announcement_source": None,
                "ev_revision_kind": _clean_text(row["revision_kind"]),
                "ev_candidates": int(len(group)),
                "ev_conflict": bool(conflict),
                "ev_earliest_ties": earliest_announcements,
                "ev_kind": EVIDENCE_KIND_ALPHA,
                "ev_confidence": EVIDENCE_CONFIDENCE_ALPHA,
                "ev_source": "alpha_normalized_financial_observations",
                "ev_domain": ALPHA_DOMAIN,
            }
        )
    out = pd.DataFrame(selected, columns=list(UNIFIED_EVIDENCE_COLUMNS))
    stats["selected_rows"] = int(len(out))
    return out, stats


def build_evidence_ref(row: pd.Series) -> str | None:
    """证据引用串：CSMAR 含 observation_key+source_file+row_no；Alpha 含 announcement_id+key。"""
    if not bool(row.get("certified", False)):
        return None
    kind = _clean_text(row.get("evidence_kind"))
    if kind == EVIDENCE_KIND_CSMAR:
        key = _clean_text(row.get("evidence_observation_key")) or ""
        file = _clean_text(row.get("evidence_source_file")) or ""
        row_no = row.get("evidence_source_row_no")
        return f"csmar:{key}|file:{file}|row:{int(row_no) if pd.notna(row_no) else ''}"
    if kind == EVIDENCE_KIND_ALPHA:
        ann_id = _clean_text(row.get("announcement_id")) or ""
        key = _clean_text(row.get("evidence_observation_key")) or ""
        return f"alphapilot:{ann_id}:{key}"
    return None


def attach_industry_evidence(
    industry: pd.DataFrame,
    csmar_evidence: pd.DataFrame,
    alpha_evidence: pd.DataFrame,
) -> pd.DataFrame:
    """capco 全量行业行 + 年报证据 → 带 max 时点与 flags 的 evidence 表（纯函数）。

    `industry` 需含 DB `industry_observation` 列（其中 `available_at` 是 capco 法定截止日）；
    返回全部行（302,936 级），旧列保留 + 新证据列。
    """
    out = industry.copy()
    out["stock_code"] = out["stock_code"].astype(str).str.strip()
    out["report_date"] = pd.to_datetime(out["report_date"], errors="coerce").dt.normalize()
    statutory = pd.to_datetime(out["available_at"], errors="coerce").dt.normalize()
    out["statutory_deadline"] = statutory
    months = out["report_date"].dt.month
    days = out["report_date"].dt.day
    years = out["report_date"].dt.year
    is_annual = (months == 12) & (days == 31)
    expected_domain = pd.Series(NO_DOMAIN, index=out.index, dtype="object")
    expected_domain = expected_domain.mask(is_annual & (years <= 2014), CSMAR_DOMAIN)
    expected_domain = expected_domain.mask(is_annual & (years >= 2015), ALPHA_DOMAIN)
    out["evidence_domain"] = expected_domain

    ev_parts = [frame for frame in (csmar_evidence, alpha_evidence) if frame is not None and not frame.empty]
    if ev_parts:
        ev = pd.concat(ev_parts, ignore_index=True)
    else:
        ev = pd.DataFrame(columns=list(UNIFIED_EVIDENCE_COLUMNS))
    ev = ev.copy()
    ev["report_date"] = pd.to_datetime(ev["report_date"], errors="coerce").dt.normalize()
    ev["stock_code"] = ev["stock_code"].astype(str).str.strip()
    ev = ev.drop_duplicates(subset=["stock_code", "report_date"])
    merged = out.merge(ev, on=["stock_code", "report_date"], how="left", validate="many_to_one", sort=False)

    # 只接受与年份域匹配的证据（2014 及以前必须 CSMAR；2015+ 必须 Alpha；非年报必须无）。
    matched = merged["ev_available_at"].notna() & merged["evidence_domain"].isin([CSMAR_DOMAIN, ALPHA_DOMAIN])
    matched &= merged["ev_domain"].eq(merged["evidence_domain"])
    matched &= merged["statutory_deadline"].notna()
    matched &= merged["ev_available_at"].notna() & merged["ev_announcement_date"].notna()
    # 证据 ref 依据（certified 前临时判断：证据行齐全）
    has_alpha_id_or_csmar_key = merged["ev_observation_key"].notna()
    matched &= has_alpha_id_or_csmar_key

    actual = merged["ev_available_at"].where(matched)
    statutory_ts = merged["statutory_deadline"]
    merged["actual_announcement_at"] = actual
    # available_at = max(statutory_deadline, actual_announcement_at)；NaT 安全（不用 DataFrame.max，
    # pandas 对全 NaT/datetime 组合会返回 -inf 并触发 Timestamp/float 比较错误）。
    available = statutory_ts.copy()
    available = available.where(statutory_ts.notna(), actual)
    available = available.mask(actual.notna() & (actual > available), actual)
    merged["available_at"] = available
    merged["certified"] = matched & merged["statutory_deadline"].notna() & merged["actual_announcement_at"].notna() & merged["available_at"].notna()
    merged["availability_basis"] = BASIS_STATUTORY
    merged.loc[merged["certified"], "availability_basis"] = BASIS_MAX
    merged["evidence_status"] = STATUS_MISSING
    merged.loc[merged["certified"], "evidence_status"] = STATUS_MATCHED
    merged["certification_stage"] = "not_certified"
    merged.loc[merged["certified"], "certification_stage"] = CERTIFICATION_STAGE

    # 证据字段仅对 certified 行露出（非年报/缺证据保持空）
    merged["announcement_date"] = merged["ev_announcement_date"].where(merged["certified"])
    merged["announcement_id"] = merged["ev_announcement_id"].where(merged["certified"])
    merged["evidence_source_file"] = merged["ev_source_file"].where(merged["certified"])
    merged["evidence_source_row_no"] = merged["ev_source_row_no"].where(merged["certified"])
    merged["evidence_observation_key"] = merged["ev_observation_key"].where(merged["certified"])
    merged["evidence_revision_kind"] = merged["ev_revision_kind"].where(merged["certified"])
    merged["evidence_announcement_source"] = merged["ev_announcement_source"].where(merged["certified"])
    merged["evidence_kind"] = merged["ev_kind"].where(merged["certified"], "none")
    merged["evidence_confidence"] = merged["ev_confidence"].where(merged["certified"], "none")
    merged["evidence_source"] = merged["ev_source"].where(merged["certified"])
    merged["evidence_candidates"] = merged["ev_candidates"].where(merged["certified"]).astype("Int64")
    merged["evidence_conflict"] = merged["ev_conflict"].where(merged["certified"], False).astype(bool)
    merged["evidence_earliest_ties"] = merged["ev_earliest_ties"].where(merged["certified"]).astype("Int64")

    gap = pd.Series("non_annual_period_statutory_only", index=merged.index, dtype="object")
    gap = gap.mask(is_annual & (years <= 2014) & ~merged["certified"], "csmar_original_annual_announcement_evidence_missing")
    gap = gap.mask(is_annual & (years >= 2015) & ~merged["certified"], "alpha_usable_annual_report_evidence_missing")
    gap = gap.mask(merged["certified"], None)
    merged["coverage_gap"] = gap

    merged["announcement_evidence_ref"] = merged.apply(build_evidence_ref, axis=1)
    # 安全校验：certified 行必须四件套齐全且 available_at 覆盖两项输入。
    cert = merged["certified"]
    invalid = (
        cert
        & (
            merged["statutory_deadline"].isna()
            | merged["actual_announcement_at"].isna()
            | merged["announcement_evidence_ref"].isna()
            | (merged["available_at"] < merged["actual_announcement_at"])
            | (merged["available_at"].dt.normalize() < merged["statutory_deadline"])
        )
    )
    if bool(invalid.any()):
        raise ValueError(f"certified 行存在时点/证据不完整: {int(invalid.sum())} 行")

    # 统一 datetime64[ns]（旧 industry.parquet 同为 ns；避免 us/ns 混用）。
    for time_col in ("report_date", "statutory_deadline", "actual_announcement_at", "available_at", "announcement_date"):
        merged[time_col] = pd.to_datetime(merged[time_col]).astype("datetime64[ns]")

    ordered = list(OLD_INDUSTRY_COLUMNS) + [c for c in CAPCO_PROVENANCE_COLUMNS if c in merged.columns] + [
        c for c in NEW_EVIDENCE_COLUMNS if c in merged.columns
    ]
    extra = [c for c in merged.columns if c not in ordered and not c.startswith("ev_")]
    return merged[ordered + extra].reset_index(drop=True)


# ─── 汇总（纯函数）────────────────────────────────────────────────


def summarize_evidence(
    out: pd.DataFrame,
    *,
    selection_stats: dict[str, Any],
    input_info: dict[str, Any],
) -> dict[str, Any]:
    """按年（1990–2025）证据覆盖/缺口/样本/边界汇总。"""
    frame = out.copy()
    frame["report_date"] = pd.to_datetime(frame["report_date"])
    frame["year"] = frame["report_date"].dt.year
    frame["is_annual"] = (frame["report_date"].dt.month == 12) & (frame["report_date"].dt.day == 31)
    frame["cert"] = frame["certified"].fillna(False).astype(bool)

    by_year: list[dict[str, Any]] = []
    for year in range(1990, 2026):
        sub = frame[frame["year"] == year]
        annual = sub[sub["is_annual"]]
        cert = annual[annual["cert"]]
        annual_stocks = int(annual["stock_code"].nunique())
        evidence_stocks = int(cert["stock_code"].nunique())
        rows = int(len(annual))
        cert_rows = int(len(cert))
        by_year.append({
            "year": year,
            "all_rows": int(len(sub)),
            "non_annual_rows": int(len(sub) - rows),
            "annual_rows": rows,
            "annual_stocks": annual_stocks,
            "evidence_rows": cert_rows,
            "evidence_stocks": evidence_stocks,
            "missing_annual_rows": rows - cert_rows,
            "missing_annual_stocks": int(annual["stock_code"].nunique() - evidence_stocks),
            "annual_row_coverage": round(cert_rows / rows, 4) if rows else None,
            "annual_stock_coverage": round(evidence_stocks / annual_stocks, 4) if annual_stocks else None,
            "statutory_only_rows": int(len(sub) - cert_rows),
        })

    def _split(sub: pd.DataFrame) -> dict[str, Any]:
        annual = sub[sub["is_annual"]]
        cert = annual[annual["cert"]]
        rows = int(len(annual))
        cert_rows = int(len(cert))
        return {
            "all_rows": int(len(sub)),
            "annual_rows": rows,
            "annual_stocks": int(annual["stock_code"].nunique()),
            "evidence_rows": cert_rows,
            "evidence_stocks": int(cert["stock_code"].nunique()),
            "missing_annual_rows": rows - cert_rows,
            "non_annual_rows": int(len(sub) - rows),
            "annual_row_coverage": round(cert_rows / rows, 4) if rows else None,
            "annual_stock_coverage": round(int(cert["stock_code"].nunique()) / int(annual["stock_code"].nunique()), 4) if annual["stock_code"].nunique() else None,
        }

    pre = frame[frame["year"] <= 2014]
    post = frame[frame["year"] >= 2015]
    totals = {
        "industry_rows": int(len(frame)),
        "stocks": int(frame["stock_code"].nunique()),
        "annual_rows": int(frame["is_annual"].sum()),
        "annual_stocks": int(frame.loc[frame["is_annual"], "stock_code"].nunique()),
        "certified_rows": int(frame["cert"].sum()),
        "certified_stocks": int(frame.loc[frame["cert"], "stock_code"].nunique()),
        "missing_annual_rows": int(frame["is_annual"].sum() - frame["cert"].sum()),
        "non_annual_rows": int((~frame["is_annual"]).sum()),
        "statutory_only_rows": int(len(frame) - frame["cert"].sum()),
    }
    samples = []
    sample_cols = [
        "stock_code", "report_date", "level2_code", "level2_name", "certified", "statutory_deadline",
        "actual_announcement_at", "available_at", "availability_basis", "announcement_evidence_ref",
        "announcement_date", "announcement_id", "evidence_kind", "evidence_source", "coverage_gap",
    ]
    sample_mask = frame["stock_code"].isin(["600519", "000001", "000333"]) & frame["is_annual"] & frame["year"].between(2020, 2024)
    for record in frame[sample_mask].sort_values(["stock_code", "report_date"]).to_dict("records"):
        row = {col: record.get(col) for col in sample_cols}
        for col in ("report_date", "statutory_deadline", "actual_announcement_at", "available_at", "announcement_date"):
            row[col] = str(row[col])[:10] if row.get(col) is not None and not pd.isna(row[col]) else None
        samples.append(row)

    gaps = frame["coverage_gap"].fillna("none").value_counts().to_dict()
    basis = frame["availability_basis"].value_counts().to_dict()
    evidence_kind = frame["evidence_kind"].value_counts().to_dict()
    return {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "generated_at": _utc_now(),
        "inputs": input_info,
        "totals": totals,
        "splits": {"pre_2015_1990_2014": _split(pre), "post_2015_2015_2025": _split(post)},
        "by_year": by_year,
        "samples_600519_000001_000333_2020_2024": samples,
        "coverage_gap_counts": gaps,
        "availability_basis_counts": basis,
        "evidence_kind_counts": evidence_kind,
        "evidence_selection": selection_stats,
        "certification": {
            "certified_definition": "evidence-complete annual rows only: statutory_deadline + actual_announcement_at + announcement_evidence_ref + available_at=max(...); availability_basis=max_statutory_and_announcement",
            "is_candidate_not_final": True,
            "stage": CERTIFICATION_STAGE,
            "independent_review_required": True,
            "note": "certified=True 仅是证据驱动候选（待独立复审），不构成最终认证；P 模式读取仍需独立红队裁决。",
        },
        "assumptions_and_limitations": [
            "假设：该报告期行业标签的可知日不早于该期年报的首次可见日。依据年报披露日作行业标签可得日是保守代理，不是行业分类在该日实际公开/生效的证明；可能更早（招股书/季报/临时公告）或存在追溯回填，独立 reviewer 需据此裁决。",
            "CSMAR Annodt 是 FAR 供应商字段；timing_certified 只表示该行可定时（v54 pit_certified 全 False），不是公告级独立认证。",
            "Alpha usable_pit_candidate / annual_report 是候选；available_at 是公告日后严格下一交易日 00:00 的 date-only 保守下界，不是分钟级公告时刻；源 pit_certified=0。",
            "2015+ 同 stock-year 存在多公告/多版本（实测 22,691/48,403 组有冲突）；取优先 first_observed + 最早 available_at/公告日 + 最小 announcement_id 为近似；同日多公告(8,535 组)只能确定性取最小 ID，无法证明先后。",
            "1990–2014 仅 FAR 原始年报可得的 2,715 只（正式库 long 共 2,917 只；其余为 comparative_opening 或 timing 不可证/无公告日）；不是全市场规模证据。",
            "2025 年 capco 无 12-31 年报行（capco 止于 2025-03-31），故 2025 年报证据覆盖为 0；非年度行一律 statutory_deadline_only，不参与年报证据认证。",
            "certified=True 为证据驱动候选，尚未经独立 reviewer 复审，不得当作最终认证或对外宣称 BACKTEST READY。",
        ],
    }


# ─── 输入读取 & 落盘 ──────────────────────────────────────────────


def load_industry_observations(db_path: Path) -> pd.DataFrame:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        frame = con.execute("""
            SELECT stock_code, report_date, taxonomy, taxonomy_version,
                   level1_code, level1_name, level2_code, level2_name,
                   legacy_indcd, legacy_indcd_name, legacy_same_code, in_new_scope,
                   disclosure_source, available_at, availability_basis, source
            FROM industry_observation
            WHERE taxonomy = 'capco_association'
        """).df()
    finally:
        con.close()
    return frame


def load_csmar_evidence(db_path: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        raw = con.execute("""
            SELECT stock_code, CAST(period_end AS DATE) AS report_date, row_kind, timing_certified,
                   announcement_date, available_at, observation_key, source_file, source_row_no,
                   announcement_source, source, timing_status
            FROM csmar_long_financial_observation
        """).df()
    finally:
        con.close()
    return select_csmar_evidence(raw)


def load_alpha_evidence(alpha_parquet: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    con = duckdb.connect(":memory:")
    try:
        raw = con.execute(
            """
            SELECT stock_code, CAST(period_end AS DATE) AS report_date, observation_kind,
                   usable_pit_candidate, announcement_id, announcement_date, available_at,
                   observation_key, revision_kind, first_disclosure_status, source, source_file,
                   source_row_no, quarantine, ambiguous_same_day
            FROM read_parquet(?)
            WHERE observation_kind IN ('annual_report','express_report','forecast','quarterly_report')
              AND YEAR(period_end) >= 2015
            """,
            [str(alpha_parquet)],
        ).df()
    finally:
        con.close()
    return select_alpha_evidence(raw)


def alpha_missing_decomposition(alpha_parquet: Path, annual_keys: set[tuple[str, pd.Timestamp]]) -> dict[str, Any]:
    """2015–2024 capco 年报证据缺口分解（no alpha group / alpha group 但无 usable / usable 未匹配）。"""
    con = duckdb.connect(":memory:")
    try:
        groups = con.execute(
            """
            SELECT DISTINCT stock_code, CAST(period_end AS DATE) AS report_date, usable_pit_candidate, quarantine
            FROM read_parquet(?)
            WHERE observation_kind='annual_report' AND YEAR(period_end) BETWEEN 2015 AND 2024
            """,
            [str(alpha_parquet)],
        ).df()
    finally:
        con.close()
    groups["report_date"] = pd.to_datetime(groups["report_date"]).dt.normalize()
    groups["stock_code"] = groups["stock_code"].astype(str).str.strip()
    all_groups = set(zip(groups["stock_code"], groups["report_date"], strict=False))
    usable = groups["usable_pit_candidate"].fillna(False).astype(bool)
    usable_groups = set(zip(groups.loc[usable, "stock_code"], groups.loc[usable, "report_date"], strict=False))
    keys = {key for key in annual_keys if 2015 <= key[1].year <= 2024}
    return {
        "capco_annual_rows_2015_2024": len(keys),
        "alpha_annual_report_groups_2015_2024": len(all_groups),
        "alpha_usable_annual_report_groups_2015_2024": len(usable_groups),
        "overlap_capco_and_alpha_any": len(keys & all_groups),
        "overlap_capco_and_alpha_usable": len(keys & usable_groups),
        "missing_capco_rows_no_alpha_annual_group": len(keys - all_groups),
        "missing_capco_rows_alpha_group_but_no_usable": len((keys & all_groups) - usable_groups),
        "alpha_usable_groups_unmatched_in_capco": len(usable_groups - keys),
    }


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def build(db_path: Path, alpha_parquet: Path, out_dir: Path) -> dict[str, Any]:
    started = _utc_now()
    out_dir.mkdir(parents=True, exist_ok=True)
    industry = load_industry_observations(db_path)
    csmar_ev, csmar_stats = load_csmar_evidence(db_path)
    alpha_ev, alpha_stats = load_alpha_evidence(alpha_parquet)
    out = attach_industry_evidence(industry, csmar_ev, alpha_ev)
    out_path = out_dir / "industry_evidence.parquet"
    out.to_parquet(out_path, index=False)

    # 证据命中但 capco 无对应年报行的 stock-year（用于报告缺口，不是输出行）
    annual_keys = set(zip(industry.loc[
        (pd.to_datetime(industry["report_date"]).dt.month == 12)
        & (pd.to_datetime(industry["report_date"]).dt.day == 31), "stock_code"
    ].astype(str), pd.to_datetime(industry.loc[
        (pd.to_datetime(industry["report_date"]).dt.month == 12)
        & (pd.to_datetime(industry["report_date"]).dt.day == 31), "report_date"
    ]).dt.normalize(), strict=False))
    csmar_keys = set(zip(csmar_ev["stock_code"], csmar_ev["report_date"], strict=False)) if not csmar_ev.empty else set()
    alpha_keys = set(zip(alpha_ev["stock_code"], alpha_ev["report_date"], strict=False)) if not alpha_ev.empty else set()
    alpha_unmatched = alpha_keys - annual_keys
    csmar_unmatched = csmar_keys - annual_keys
    alpha_unmatched_by_year = {
        str(year): int(count)
        for year, count in pd.Series([key[1].year for key in alpha_unmatched]).value_counts().sort_index().items()
    } if alpha_unmatched else {}
    alpha_missing = alpha_missing_decomposition(alpha_parquet, annual_keys)
    csmar_unmatched_by_year = {
        str(year): int(count)
        for year, count in pd.Series([key[1].year for key in csmar_unmatched]).value_counts().sort_index().items()
    } if csmar_unmatched else {}

    summary = summarize_evidence(
        out,
        selection_stats={
            "csmar": csmar_stats,
            "alpha": alpha_stats,
            "csmar_evidence_unmatched_capco_annual_stock_years": len(csmar_unmatched),
            "csmar_evidence_unmatched_by_year": csmar_unmatched_by_year,
            "alpha_evidence_unmatched_capco_annual_stock_years": len(alpha_unmatched),
            "alpha_evidence_unmatched_by_year": alpha_unmatched_by_year,
            "alpha_missing_decomposition_2015_2024": alpha_missing,
            "csmar_evidence_stock_years": len(csmar_keys),
            "alpha_evidence_stock_years": len(alpha_keys),
            "capco_annual_stock_years": len(annual_keys),
        },
        input_info={
            "db": str(db_path),
            "industry_observation_rows": int(len(industry)),
            "alpha_parquet": str(alpha_parquet),
            "csmar_rows_read": csmar_stats.get("input_rows"),
            "alpha_rows_read_2015plus_relevant_kinds": alpha_stats.get("input_rows"),
        },
    )
    summary["output"] = {
        "path": str(out_path),
        "rows": int(len(out)),
        "columns": list(out.columns),
        "sha256": _sha256(out_path),
        "bytes": out_path.stat().st_size,
    }
    summary["started_at"] = started
    summary["finished_at"] = _utc_now()
    summary_path = out_dir / "industry_evidence_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="构建带真实年报公告证据的 capco 行业 PIT staging（只写 planning）")
    parser.add_argument("--db", default=None, help="正式库 DuckDB 路径（只读）")
    parser.add_argument("--alpha-parquet", default=None, help="Alpha normalized financial_observations.parquet")
    parser.add_argument("--out-dir", default=None, help=f"默认 {DEFAULT_OUT_DIR}")
    args = parser.parse_args()
    db_path = _resolve_db(args.db)
    alpha_parquet = Path(args.alpha_parquet) if args.alpha_parquet else DEFAULT_ALPHA_PARQUET
    if not alpha_parquet.exists():
        raise FileNotFoundError(f"Alpha normalized parquet 不存在: {alpha_parquet}")
    out_dir = Path(args.out_dir) if args.out_dir else DEFAULT_OUT_DIR
    summary = build(db_path, alpha_parquet, out_dir)
    totals = summary["totals"]
    print(json.dumps({
        "out": summary["output"]["path"],
        "rows": totals["industry_rows"],
        "annual_rows": totals["annual_rows"],
        "certified_rows": totals["certified_rows"],
        "missing_annual_rows": totals["missing_annual_rows"],
        "certified_stocks": totals["certified_stocks"],
        "splits": summary["splits"],
        "selection": summary["evidence_selection"],
    }, ensure_ascii=False, indent=1, default=str))


if __name__ == "__main__":
    main()
