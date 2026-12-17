"""行业证据 v2（task-43 返工）：拆轴 + 公告证据与值隔离解耦 + 撤销报告代理认证。

对 `review3-industry-evidence.md` FAIL 的 P0 修复：

1. **拆轴**：`report_date < 2023-06-30` 用旧 `industry_history.source='csmar_indcd'`
   （旧证监会 `Indcd`，taxonomy=`csrc_2012`；259,035 行 / 5,834 只 / 1990-12-31~2023-03-31），
   **不再**用 retroactive 的 capco `Indcd1` 回填历史；`report_date >= 2023-06-30` 才用
   `industry_observation` 的 `capco_association`（43,901 行 / 5,568 只 / 8 期）。
   旧 `industry_history` 字段口径：`level1` 实为行业名称（`Indnme`，= L2 名）、`level2` 为
   3 位行业代码（`Indcd`）；无独立门类列 → 由代码首字母派生 `level1_code` 与 `csrc_gate_name`
   的 `level1_name`；`level2_code=level2`、`level2_name=level1`。旧行 `disclosure_source` 未保留
   （旧导入只收 Indcd/Indnme），置空并标 `source='csmar_indcd'`。
2. **证据与值 quarantine 解耦**：Alpha 证据取自 normalized 的**原始 annual_report 公告记录**
   （含 `quarantine=True` / `usable_pit_candidate=False` 的行）；只认当年首次/原始年报：
   `first_disclosure_status ∈ {'original_confirmed','first_observed_earlier_than_frd'}`、
   `revision_kind != 'later_observed'`、`period_end_floor_applied=False`、公告 id/日非空。
   **排除** `first_observed_later_comparative`（下一期年报里的比较数）、后见重述
   （`later_observed`/`not_applicable_later_version`）、`unknown_frd_missing`、
   `ambiguous_same_day`。每组取**最早公告日**（`announcement_date`）的原始首次年报；
   同日多公告取最小 `announcement_id` 并标 tie。被排除记录落 `excluded_ledger`。
3. **语义/认证**：`actual_announcement_at = 公告日`（不是下一交易日；证据的下一交易日
   另存 `evidence_available_at`）；`available_at = max(statutory_deadline, 公告日)`。
   **年报披露日 ≠ 行业标签公开/生效证据** → **所有行 `certified=False`**；有公告证据的行
   `availability_basis='report_proxy_annual_visible'`（**不在引擎 P 白名单**），
   `certification_stage='report_proxy_only_pending_label_evidence'`；缺证据/非年报行
   `availability_basis='statutory_deadline_only'`、`certification_stage='not_certified'`。
   引擎 P 模式因此安全排除全部行，等待真实标签公开证据。

只读正式库/Alpha staging；只写 `--out-dir`（默认 `.planning/.../industry-evidence-staging/`）。
输出：`industry_evidence_v2.parquet`（302,936 行）、`industry_evidence_v2_summary.json`、
`industry_evidence_v2_excluded_ledger.parquet`（2015+ 被排除/非首次年报记录按 stock-year 汇总）。

用法：
    python scripts/build_industry_evidence_v2.py
    python scripts/build_industry_evidence_v2.py --db ... --alpha-parquet ... --out-dir ...
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.industry_history import csrc_gate_name  # noqa: E402
from app.core.industry_observations import availability_at  # noqa: E402

DEFAULT_OUT_DIR = PROJECT_ROOT / ".planning" / "2026-12-17-backtest-completion" / "industry-evidence-staging"
DEFAULT_ALPHA_PARQUET = (
    PROJECT_ROOT / ".planning" / "2026-12-17-backtest-completion" / "alpha-history-staging"
    / "normalized" / "financial_observations.parquet"
)
SCHEMA_VERSION = "industry_evidence_v2"
AXIS_CUTOFF = pd.Timestamp("2023-06-30")
TAXONOMY_CSRC_2012 = "csrc_2012"
TAXONOMY_CAPCO_ASSOCIATION = "capco_association"
CSRC_VERSION = "csrc_2012_v1"
CAPCO_VERSION = "capco_association_v1"
CSMAR_DOMAIN = "csmar_1990_2014"
ALPHA_DOMAIN = "alpha_2015_2025"
NO_DOMAIN = "none"
BASIS_REPORT_PROXY = "report_proxy_annual_visible"
BASIS_STATUTORY = "statutory_deadline_only"
STATUS_MATCHED = "actual_announcement_evidence_matched"
STATUS_MISSING = "no_actual_announcement_evidence"
STAGE_REPORT_PROXY = "report_proxy_only_pending_label_evidence"
STAGE_NOT_CERTIFIED = "not_certified"
KIND_CSMAR = "csmar_far_annodt_original_period_end"
KIND_ALPHA = "alphapilot_original_annual_report_announcement"
CONF_CSMAR = "far_annodt_first_original_date_only"
CONF_ALPHA = "alpha_original_first_annual_report_date_only"
ALLOWED_ALPHA_STATUSES = ("original_confirmed", "first_observed_earlier_than_frd")

OLD_COLUMNS: tuple[str, ...] = (
    "stock_code", "report_date", "taxonomy", "taxonomy_version",
    "level1_code", "level1_name", "level2_code", "level2_name",
    "available_at", "availability_basis", "source", "disclosure_source", "certified",
)
PROVENANCE_COLUMNS: tuple[str, ...] = (
    "label_origin", "legacy_indcd", "legacy_indcd_name", "legacy_same_code", "in_new_scope",
)
EVIDENCE_COLUMNS: tuple[str, ...] = (
    "statutory_deadline", "actual_announcement_at", "evidence_available_at",
    "announcement_evidence_ref", "announcement_date", "announcement_id", "first_disclosure_status",
    "evidence_status", "evidence_kind", "evidence_confidence", "evidence_source", "evidence_domain",
    "evidence_scope", "evidence_quality", "evidence_quality_flags", "value_quarantined",
    "evidence_value_usable", "evidence_candidates", "excluded_candidate_count",
    "evidence_conflict", "evidence_earliest_ties", "evidence_source_file", "evidence_source_row_no",
    "evidence_observation_key", "evidence_revision_kind", "evidence_announcement_source",
    "coverage_gap", "certification_stage",
)
CSMAR_INPUT_COLUMNS: tuple[str, ...] = (
    "stock_code", "report_date", "row_kind", "timing_certified", "announcement_date",
    "available_at", "observation_key", "source_file", "source_row_no", "announcement_source",
)
ALPHA_INPUT_COLUMNS: tuple[str, ...] = (
    "stock_code", "report_date", "observation_kind", "usable_pit_candidate", "quarantine",
    "announcement_id", "announcement_date", "available_at", "observation_key", "revision_kind",
    "first_disclosure_status", "period_end_floor_applied", "announced_before_frd",
    "source", "source_file", "source_row_no", "quarantine_reason",
)
UNIFIED_EV_COLUMNS: tuple[str, ...] = (
    "stock_code", "report_date", "ev_announcement_id", "ev_announcement_date", "ev_available_at",
    "ev_observation_key", "ev_source_file", "ev_source_row_no", "ev_announcement_source",
    "ev_revision_kind", "ev_first_disclosure_status", "ev_candidates", "ev_conflict",
    "ev_earliest_ties", "ev_value_quarantined", "ev_value_usable", "ev_announced_before_frd",
    "ev_kind", "ev_confidence", "ev_source", "ev_domain",
)


# ─── 工具 ──────────────────────────────────────────────────────────


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, float) and pd.isna(value):
        return None
    text = str(value).strip()
    if text.lower() in {"", "none", "nan", "nat", "null", "<na>"}:
        return None
    return text


def _bool_series(series: pd.Series) -> pd.Series:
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


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def resolve_db(explicit: str | None) -> Path:
    if explicit:
        path = Path(explicit)
        if not path.exists():
            raise FileNotFoundError(f"--db 不存在: {path}")
        return path
    import os

    candidates: list[Path] = []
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


# ─── 轴：旧 csrc_2012 + 新 capco ───────────────────────────────────


def build_csrc_axis_frame(old_rows: pd.DataFrame) -> pd.DataFrame:
    """旧 `industry_history.csmar_indcd` 行 → v2 旧轴行（taxonomy=csrc_2012）。

    `old_rows` 列：stock_code, effective_date, level1, level2, source。
    口径：`level1`=Indnme 行业名称（L2 名），`level2`=Indcd 代码；L1 门类字母/名称由代码派生。
    """
    work = old_rows.copy()
    work["stock_code"] = work["stock_code"].astype(str).str.strip()
    work["report_date"] = pd.to_datetime(work["effective_date"]).dt.normalize()
    work["level2_code"] = work["level2"].map(_clean_text)
    work["level2_name"] = work["level1"].map(_clean_text)
    work = work[work["level2_code"].notna()].copy()
    work["level1_code"] = work["level2_code"].str[0].str.upper()
    work["level1_name"] = work["level2_code"].map(lambda code: csrc_gate_name(code))
    work["taxonomy"] = TAXONOMY_CSRC_2012
    work["taxonomy_version"] = CSRC_VERSION
    work["label_origin"] = "csrc_indcd"
    work["legacy_indcd"] = work["level2_code"]
    work["legacy_indcd_name"] = work["level2_name"]
    work["legacy_same_code"] = True
    work["in_new_scope"] = False
    work["disclosure_source"] = None
    work["source"] = "csmar_indcd"
    work["statutory_deadline"] = work["report_date"].map(lambda d: pd.Timestamp(availability_at(d.date())))
    return work


def build_capco_axis_frame(capco_new: pd.DataFrame) -> pd.DataFrame:
    """DB `industry_observation` 2023-06-30+ 行 → v2 新轴（taxonomy=capco_association）。"""
    work = capco_new.copy()
    work["stock_code"] = work["stock_code"].astype(str).str.strip()
    work["report_date"] = pd.to_datetime(work["report_date"]).dt.normalize()
    work["taxonomy"] = TAXONOMY_CAPCO_ASSOCIATION
    work["taxonomy_version"] = CAPCO_VERSION
    work["label_origin"] = "capco_indcd1"
    work["statutory_deadline"] = pd.to_datetime(work["available_at"]).dt.normalize()
    work["legacy_indcd"] = work["legacy_indcd"].map(_clean_text)
    work["legacy_indcd_name"] = work["legacy_indcd_name"].map(_clean_text)
    work["legacy_same_code"] = work["legacy_same_code"].astype("boolean")
    work["in_new_scope"] = work["in_new_scope"].astype("boolean")
    work["disclosure_source"] = work["disclosure_source"].map(_clean_text)
    work["source"] = "csmar_fi_t1"
    return work


def assemble_industry_axis(
    old_rows: pd.DataFrame, capco_new: pd.DataFrame
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """拆轴拼装：`report_date < 2023-06-30` 旧 csrc；`>= 2023-06-30` capco；不重不漏。"""
    old = build_csrc_axis_frame(old_rows)
    new = build_capco_axis_frame(capco_new)
    old = old[old["report_date"] < AXIS_CUTOFF]
    new = new[new["report_date"] >= AXIS_CUTOFF]
    common = [c for c in old.columns if c in new.columns]
    out = pd.concat([old[common], new[common]], ignore_index=True)
    out = out.sort_values(["stock_code", "report_date", "taxonomy"], kind="mergesort").reset_index(drop=True)
    stats = {
        "csrc_axis_rows": len(old),
        "csrc_axis_stocks": int(old["stock_code"].nunique()),
        "csrc_axis_first": old["report_date"].min().strftime("%Y-%m-%d") if len(old) else None,
        "csrc_axis_last": old["report_date"].max().strftime("%Y-%m-%d") if len(old) else None,
        "capco_axis_rows": len(new),
        "capco_axis_stocks": int(new["stock_code"].nunique()),
        "capco_axis_first": new["report_date"].min().strftime("%Y-%m-%d") if len(new) else None,
        "capco_axis_last": new["report_date"].max().strftime("%Y-%m-%d") if len(new) else None,
        "duplicate_keys": int(out.duplicated(["stock_code", "report_date", "taxonomy"]).sum()),
        "overlap_csrc_capco_keys": len(
            set(zip(old["stock_code"], old["report_date"], strict=False))
            & set(zip(new["stock_code"], new["report_date"], strict=False))
        ),
        "boundary_check": {
            "csrc_has_2023_06_30_or_later": int((old["report_date"] >= AXIS_CUTOFF).sum()),
            "capco_has_before_2023_06_30": int((new["report_date"] < AXIS_CUTOFF).sum()),
        },
    }
    return out, stats


# ─── 证据筛选：CSMAR（不变） + Alpha 原始记录（含 quarantine）────────


def select_csmar_evidence(frame: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, Any]]:
    """CSMAR 1990–2014：original_period_end + timing_certified + 公告日非空；最早可见。"""
    work = frame.copy()
    for column in ("report_date", "announcement_date", "available_at"):
        work[column] = pd.to_datetime(work[column], errors="coerce")
    work["stock_code"] = work["stock_code"].astype(str).str.strip()
    work["row_kind"] = work["row_kind"].astype(str)
    work["timing_certified"] = _bool_series(work["timing_certified"])
    months, days, years = work["report_date"].dt.month, work["report_date"].dt.day, work["report_date"].dt.year
    mask = (
        (work["row_kind"] == "original_period_end") & work["timing_certified"]
        & work["announcement_date"].notna() & work["available_at"].notna()
        & (months == 12) & (days == 31) & (years <= 2014) & work["stock_code"].ne("")
    )
    cand = work[mask].copy()
    stats: dict[str, Any] = {
        "input_rows": int(len(work)),
        "candidate_rows": int(len(cand)),
        "groups": 0, "conflict_groups": 0, "earliest_tie_groups": 0, "selected_rows": 0,
        "excluded_non_original_or_uncertified_or_post2014_annual_rows": int(
            ((work["row_kind"] == "original_period_end") & (months == 12) & (days == 31) & (years <= 2014)).sum()
            - int(len(cand))
        ),
    }
    if cand.empty:
        return pd.DataFrame(columns=list(UNIFIED_EV_COLUMNS)), stats
    cand["announcement_date"] = cand["announcement_date"].dt.normalize()
    cand["available_at"] = cand["available_at"].dt.normalize()
    cand["source_file"] = cand["source_file"].map(_clean_text).fillna("")
    cand["observation_key"] = cand["observation_key"].map(_clean_text).fillna("")
    cand["source_row_no"] = pd.to_numeric(cand["source_row_no"], errors="coerce")
    cand = cand.sort_values(
        ["stock_code", "report_date", "announcement_date", "available_at", "source_file", "source_row_no", "observation_key"],
        kind="mergesort",
    )
    selected: list[dict[str, Any]] = []
    for (stock_code, report_date), group in cand.groupby(["stock_code", "report_date"], sort=False):
        first = group.iloc[0]
        conflict = int(group["announcement_date"].nunique()) > 1 or int(group["available_at"].nunique()) > 1
        earliest = group[group["announcement_date"] == group["announcement_date"].min()]
        ties = int(earliest["announcement_date"].nunique())
        stats["groups"] += 1
        stats["conflict_groups"] += int(conflict)
        stats["earliest_tie_groups"] += int(ties > 1)
        selected.append({
            "stock_code": stock_code, "report_date": report_date,
            "ev_announcement_id": None, "ev_announcement_date": first["announcement_date"],
            "ev_available_at": first["available_at"],
            "ev_observation_key": _clean_text(first["observation_key"]),
            "ev_source_file": _clean_text(first["source_file"]),
            "ev_source_row_no": int(first["source_row_no"]) if pd.notna(first["source_row_no"]) else None,
            "ev_announcement_source": _clean_text(first.get("announcement_source")),
            "ev_revision_kind": None, "ev_first_disclosure_status": "far_original_period_end",
            "ev_candidates": int(len(group)), "ev_conflict": bool(conflict), "ev_earliest_ties": ties,
            "ev_value_quarantined": False, "ev_value_usable": None, "ev_announced_before_frd": False,
            "ev_kind": KIND_CSMAR, "ev_confidence": CONF_CSMAR,
            "ev_source": "csmar_long_financial_observation", "ev_domain": CSMAR_DOMAIN,
        })
    out = pd.DataFrame(selected, columns=list(UNIFIED_EV_COLUMNS))
    stats["selected_rows"] = int(len(out))
    return out, stats


def select_alpha_raw_evidence(frame: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, Any], pd.DataFrame]:
    """Alpha 原始 annual_report 公告记录（**含 quarantine / 不可用值**）→ 首次年报证据。

    只认当年原始/首次年报：`original_confirmed` 或 `first_observed_earlier_than_frd` 且
    `revision_kind != later_observed`、`period_end_floor_applied=False`；排除
    `first_observed_later_comparative`、`not_applicable_later_version`、`unknown_frd_missing`、
    `ambiguous_same_day`。公告 id/日/available_at 非空。每组取最早 `announcement_date`
    （同日并列优先 original_confirmed、再最小 announcement_id / observation_key）。
    被排除记录按 stock-year 汇总进 excluded_ledger。
    """
    work = frame.copy()
    for column in ("report_date", "announcement_date", "available_at"):
        work[column] = pd.to_datetime(work[column], errors="coerce")
    work["stock_code"] = work["stock_code"].astype(str).str.strip()
    work["observation_kind"] = work["observation_kind"].astype(str)
    work["usable_pit_candidate"] = _bool_series(work["usable_pit_candidate"])
    work["quarantine"] = _bool_series(work["quarantine"]) if "quarantine" in work.columns else False
    work["period_end_floor_applied"] = _bool_series(work["period_end_floor_applied"]) if "period_end_floor_applied" in work.columns else False
    work["announced_before_frd"] = _bool_series(work["announced_before_frd"]) if "announced_before_frd" in work.columns else False
    work["announcement_id"] = work["announcement_id"].map(_clean_text)
    work["first_disclosure_status"] = work["first_disclosure_status"].map(_clean_text).fillna("missing_status")
    work["revision_kind"] = work["revision_kind"].map(_clean_text).fillna("missing_revision")
    months, days, years = work["report_date"].dt.month, work["report_date"].dt.day, work["report_date"].dt.year
    annual = work[
        (work["observation_kind"] == "annual_report") & work["announcement_id"].notna()
        & work["announcement_date"].notna() & work["available_at"].notna()
        & (months == 12) & (days == 31) & (years >= 2015) & work["stock_code"].ne("")
    ].copy()
    annual["announcement_date"] = annual["announcement_date"].dt.normalize()
    annual["available_at"] = annual["available_at"].dt.normalize()
    allowed = (
        annual["first_disclosure_status"].isin(ALLOWED_ALPHA_STATUSES)
        & (annual["revision_kind"] != "later_observed")
        & ~annual["period_end_floor_applied"]
    )
    admitted = annual[allowed].copy()
    excluded = annual[~allowed].copy()

    stats: dict[str, Any] = {
        "input_rows": int(len(work)),
        "annual_report_rows_2015plus_with_dates": int(len(annual)),
        "annual_report_groups_2015plus": int(annual.groupby(["stock_code", "report_date"]).ngroups),
        "admitted_rows": int(len(admitted)),
        "admitted_groups": int(admitted.groupby(["stock_code", "report_date"]).ngroups),
        "excluded_rows": int(len(excluded)),
        "excluded_groups": int(excluded.groupby(["stock_code", "report_date"]).ngroups),
        "excluded_rows_by_first_disclosure_status": {str(k): int(v) for k, v in excluded["first_disclosure_status"].value_counts().items()},
        "excluded_groups_by_first_disclosure_status": {
            str(k): int(v) for k, v in excluded.groupby("first_disclosure_status")["stock_code"].nunique().items()
        },
        "excluded_rows_by_reason": {},
        "later_comparative_rows": int((annual["first_disclosure_status"] == "first_observed_later_comparative").sum()),
        "later_comparative_groups": int(annual.loc[annual["first_disclosure_status"] == "first_observed_later_comparative", "stock_code"].nunique()),
        "later_restatement_rows": int((annual["revision_kind"] == "later_observed").sum()),
        "later_restatement_groups": int(annual.loc[annual["revision_kind"] == "later_observed", "stock_code"].nunique()),
        "unknown_frd_rows": int((annual["first_disclosure_status"] == "unknown_frd_missing").sum()),
        "ambiguous_same_day_rows": int((annual["first_disclosure_status"] == "ambiguous_same_day").sum()),
        "floor_excluded_rows": int(annual["period_end_floor_applied"].sum()),
        "admitted_value_quarantined_rows": int(admitted["quarantine"].sum()),
        "admitted_value_unusable_rows": int((~admitted["usable_pit_candidate"]).sum()),
        "admitted_value_quarantined_groups": int(admitted.loc[admitted["quarantine"] | ~admitted["usable_pit_candidate"]].groupby(["stock_code", "report_date"]).ngroups),
    }
    reason_counts: Counter[str] = Counter()
    for row in excluded.itertuples(index=False):
        reason = str(row.first_disclosure_status)
        if row.revision_kind == "later_observed":
            reason = f"{reason}|later_observed"
        if row.period_end_floor_applied:
            reason = f"{reason}|period_end_floor_applied"
        reason_counts[reason] += 1
    stats["excluded_rows_by_reason"] = dict(reason_counts)

    # excluded ledger：每个 2015+ annual_report 组一行（含 admitted 信息）
    ledger_rows: list[dict[str, Any]] = []
    for (stock_code, report_date), group in annual.groupby(["stock_code", "report_date"], sort=False):
        adm = group[
            group["first_disclosure_status"].isin(ALLOWED_ALPHA_STATUSES)
            & (group["revision_kind"] != "later_observed")
            & ~group["period_end_floor_applied"]
        ]
        exc = group.drop(index=adm.index)
        reasons: list[str] = []
        for status in ("first_observed_later_comparative", "not_applicable_later_version", "unknown_frd_missing", "ambiguous_same_day"):
            if int((exc["first_disclosure_status"] == status).sum()) > 0:
                reasons.append(status)
        if int(exc["period_end_floor_applied"].sum()) > 0:
            reasons.append("period_end_floor_applied")
        if int((exc["revision_kind"] == "later_observed").sum()) > 0 and "not_applicable_later_version" not in reasons:
            reasons.append("later_observed")
        ledger_rows.append({
            "stock_code": stock_code,
            "report_date": report_date,
            "announced_rows": int(len(adm)),
            "announced_min_date": adm["announcement_date"].min() if len(adm) else pd.NaT,
            "excluded_rows": int(len(exc)),
            "excluded_later_comparative_rows": int((exc["first_disclosure_status"] == "first_observed_later_comparative").sum()),
            "excluded_later_comparative_min_date": exc.loc[exc["first_disclosure_status"] == "first_observed_later_comparative", "announcement_date"].min() if int((exc["first_disclosure_status"] == "first_observed_later_comparative").sum()) else pd.NaT,
            "excluded_later_restatement_rows": int((exc["revision_kind"] == "later_observed").sum()),
            "excluded_unknown_frd_rows": int((exc["first_disclosure_status"] == "unknown_frd_missing").sum()),
            "excluded_ambiguous_same_day_rows": int((exc["first_disclosure_status"] == "ambiguous_same_day").sum()),
            "excluded_floor_rows": int(exc["period_end_floor_applied"].sum()),
            "excluded_reasons": ";".join(reasons),
        })
    ledger = pd.DataFrame(ledger_rows).sort_values(["stock_code", "report_date"]).reset_index(drop=True)

    selected: list[dict[str, Any]] = []
    if not admitted.empty:
        admitted["status_rank"] = admitted["first_disclosure_status"].map(
            {"original_confirmed": 0, "first_observed_earlier_than_frd": 1}
        ).fillna(9).astype(int)
        admitted = admitted.sort_values(
            ["stock_code", "report_date", "announcement_date", "status_rank", "available_at", "announcement_id", "observation_key"],
            kind="mergesort",
        )
        for (stock_code, report_date), group in admitted.groupby(["stock_code", "report_date"], sort=False):
            first = group.iloc[0]
            conflicts = (
                int(group["announcement_id"].nunique()) > 1
                or int(group["announcement_date"].nunique()) > 1
                or int(group["available_at"].nunique()) > 1
            )
            min_date = group["announcement_date"].min()
            earliest = group[group["announcement_date"] == min_date]
            ties = int(earliest["announcement_id"].nunique())
            quarantined = bool(first["quarantine"]) or not bool(first["usable_pit_candidate"])
            selected.append({
                "stock_code": stock_code, "report_date": report_date,
                "ev_announcement_id": _clean_text(first["announcement_id"]),
                "ev_announcement_date": first["announcement_date"],
                "ev_available_at": first["available_at"],
                "ev_observation_key": _clean_text(first["observation_key"]),
                "ev_source_file": _clean_text(first.get("source_file")),
                "ev_source_row_no": int(first["source_row_no"]) if pd.notna(first.get("source_row_no")) else None,
                "ev_announcement_source": None,
                "ev_revision_kind": _clean_text(first["revision_kind"]),
                "ev_first_disclosure_status": _clean_text(first["first_disclosure_status"]),
                "ev_candidates": int(len(group)),
                "ev_conflict": bool(conflicts),
                "ev_earliest_ties": ties,
                "ev_value_quarantined": quarantined,
                "ev_value_usable": bool(first["usable_pit_candidate"]),
                "ev_announced_before_frd": bool(first["announced_before_frd"]),
                "ev_kind": KIND_ALPHA, "ev_confidence": CONF_ALPHA,
                "ev_source": "alpha_normalized_financial_observations_raw", "ev_domain": ALPHA_DOMAIN,
            })
    out = pd.DataFrame(selected, columns=list(UNIFIED_EV_COLUMNS))
    stats["selected_rows"] = int(len(out))
    stats["selected_quarantined_value_rows"] = int(out["ev_value_quarantined"].sum()) if not out.empty else 0
    return out, stats, ledger


# ─── 拼装 & 时点（certified 恒 False）─────────────────────────────


def build_evidence_ref(row: pd.Series) -> str | None:
    kind = _clean_text(row.get("evidence_kind"))
    if kind == KIND_CSMAR:
        key = _clean_text(row.get("evidence_observation_key")) or ""
        file = _clean_text(row.get("evidence_source_file")) or ""
        row_no = row.get("evidence_source_row_no")
        return f"csmar:{key}|file:{file}|row:{int(row_no) if pd.notna(row_no) else ''}"
    if kind == KIND_ALPHA:
        ann_id = _clean_text(row.get("announcement_id")) or ""
        key = _clean_text(row.get("evidence_observation_key")) or ""
        return f"alphapilot:{ann_id}:{key}"
    return None


def attach_evidence_v2(
    industry: pd.DataFrame,
    csmar_evidence: pd.DataFrame,
    alpha_evidence: pd.DataFrame,
    excluded_ledger: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """轴行 + 首次年报公告证据 → v2 表（全部行 certified=False；basis 防 P）。"""
    out = industry.copy()
    out["stock_code"] = out["stock_code"].astype(str).str.strip()
    out["report_date"] = pd.to_datetime(out["report_date"], errors="coerce").dt.normalize()
    statutory = pd.to_datetime(out["statutory_deadline"], errors="coerce").dt.normalize()
    out["statutory_deadline"] = statutory
    years = out["report_date"].dt.year
    is_annual = (out["report_date"].dt.month == 12) & (out["report_date"].dt.day == 31)
    expected_domain = pd.Series(NO_DOMAIN, index=out.index, dtype="object")
    expected_domain = expected_domain.mask(is_annual & (years <= 2014), CSMAR_DOMAIN)
    expected_domain = expected_domain.mask(is_annual & (years >= 2015), ALPHA_DOMAIN)
    out["evidence_domain"] = expected_domain

    parts = [frame for frame in (csmar_evidence, alpha_evidence) if frame is not None and not frame.empty]
    ev = pd.concat(parts, ignore_index=True) if parts else pd.DataFrame(columns=list(UNIFIED_EV_COLUMNS))
    ev = ev.copy()
    ev["report_date"] = pd.to_datetime(ev["report_date"], errors="coerce").dt.normalize()
    ev["stock_code"] = ev["stock_code"].astype(str).str.strip()
    ev = ev.drop_duplicates(subset=["stock_code", "report_date"])
    merged = out.merge(ev, on=["stock_code", "report_date"], how="left", validate="many_to_one", sort=False)

    id_ok = merged["ev_announcement_id"].notna() | merged["ev_first_disclosure_status"].eq("far_original_period_end")
    matched = (
        merged["evidence_domain"].isin([CSMAR_DOMAIN, ALPHA_DOMAIN])
        & merged["ev_domain"].eq(merged["evidence_domain"])
        & merged["statutory_deadline"].notna()
        & merged["ev_announcement_date"].notna()
        & id_ok
    )
    matched &= merged["statutory_deadline"].notna() & merged["ev_announcement_date"].notna()
    # actual_announcement_at = 公告日（不再用证据 available_at / 下一交易日）
    actual = merged["ev_announcement_date"].where(matched)
    merged["actual_announcement_at"] = actual
    merged["evidence_available_at"] = merged["ev_available_at"].where(matched)
    available = statutory.copy()
    available = available.where(statutory.notna(), actual)
    available = available.mask(actual.notna() & (actual > available), actual)
    merged["available_at"] = available

    # 所有行 certified=False；证据行只走 report_proxy_annual_visible（非 P 白名单）。
    merged["certified"] = False
    merged["availability_basis"] = BASIS_STATUTORY
    merged.loc[matched, "availability_basis"] = BASIS_REPORT_PROXY
    merged["evidence_status"] = STATUS_MISSING
    merged.loc[matched, "evidence_status"] = STATUS_MATCHED
    merged["certification_stage"] = STAGE_NOT_CERTIFIED
    merged.loc[matched, "certification_stage"] = STAGE_REPORT_PROXY

    merged["announcement_date"] = merged["ev_announcement_date"].where(matched)
    merged["announcement_id"] = merged["ev_announcement_id"].where(matched)
    merged["first_disclosure_status"] = merged["ev_first_disclosure_status"].where(matched)
    merged["evidence_source_file"] = merged["ev_source_file"].where(matched)
    merged["evidence_source_row_no"] = merged["ev_source_row_no"].where(matched)
    merged["evidence_observation_key"] = merged["ev_observation_key"].where(matched)
    merged["evidence_revision_kind"] = merged["ev_revision_kind"].where(matched)
    merged["evidence_announcement_source"] = merged["ev_announcement_source"].where(matched)
    merged["evidence_kind"] = merged["ev_kind"].where(matched, "none")
    merged["evidence_confidence"] = merged["ev_confidence"].where(matched, "none")
    merged["evidence_source"] = merged["ev_source"].where(matched)
    merged["evidence_candidates"] = merged["ev_candidates"].where(matched).astype("Int64")
    merged["evidence_conflict"] = merged["ev_conflict"].where(matched, False).astype(bool)
    merged["evidence_earliest_ties"] = merged["ev_earliest_ties"].where(matched).astype("Int64")
    merged["value_quarantined"] = merged["ev_value_quarantined"].where(matched, False).astype(bool)
    merged["evidence_value_usable"] = merged["ev_value_usable"].where(matched).astype("boolean")

    # excluded ledger → 用于缺失年报行的 scope/quality 与 excluded_candidate_count
    ledger = excluded_ledger if excluded_ledger is not None else pd.DataFrame()
    if not ledger.empty:
        led = ledger.copy()
        led["stock_code"] = led["stock_code"].astype(str).str.strip()
        led["report_date"] = pd.to_datetime(led["report_date"]).dt.normalize()
        merged = merged.merge(
            led[["stock_code", "report_date", "announced_rows", "excluded_rows", "excluded_later_comparative_rows",
                 "excluded_later_restatement_rows", "excluded_unknown_frd_rows", "excluded_ambiguous_same_day_rows",
                 "excluded_floor_rows", "excluded_reasons"]],
            on=["stock_code", "report_date"], how="left", validate="many_to_one", sort=False,
        )
    else:
        for col in ("announced_rows", "excluded_rows", "excluded_later_comparative_rows", "excluded_later_restatement_rows",
                    "excluded_unknown_frd_rows", "excluded_ambiguous_same_day_rows", "excluded_floor_rows"):
            merged[col] = pd.NA
        merged["excluded_reasons"] = None
    merged["excluded_candidate_count"] = merged["excluded_rows"].fillna(0).astype("Int64")

    # scope / quality / flags
    scope = pd.Series("none", index=merged.index, dtype="object")
    quality = pd.Series("no_first_annual_report_record", index=merged.index, dtype="object")
    scope = scope.mask(~is_annual, "not_applicable_non_annual_period")
    quality = quality.mask(~is_annual, "not_applicable_non_annual_period")
    # 缺失年报行：仅有被排除候选时的 scope/quality
    no_admitted = is_annual & ~matched
    lc_only = no_admitted & (merged["excluded_later_comparative_rows"].fillna(0) > 0) & (merged["excluded_rows"].fillna(0) == merged["excluded_later_comparative_rows"].fillna(0))
    lr_only = no_admitted & (merged["excluded_later_restatement_rows"].fillna(0) > 0) & (merged["excluded_rows"].fillna(0) == merged["excluded_later_restatement_rows"].fillna(0))
    unknown_only = no_admitted & (merged["excluded_unknown_frd_rows"].fillna(0) > 0) & (merged["excluded_rows"].fillna(0) == merged["excluded_unknown_frd_rows"].fillna(0))
    amb_only = no_admitted & (merged["excluded_ambiguous_same_day_rows"].fillna(0) > 0) & (merged["excluded_rows"].fillna(0) == merged["excluded_ambiguous_same_day_rows"].fillna(0))
    floor_only = no_admitted & (merged["excluded_floor_rows"].fillna(0) > 0) & (merged["excluded_rows"].fillna(0) == merged["excluded_floor_rows"].fillna(0))
    scope = scope.mask(lc_only, "excluded_only_first_observed_later_comparative")
    quality = quality.mask(lc_only, "excluded_later_comparative_not_first_annual")
    scope = scope.mask(lr_only, "excluded_only_later_restatement")
    quality = quality.mask(lr_only, "excluded_later_restatement")
    scope = scope.mask(unknown_only, "excluded_only_unknown_frd_missing")
    quality = quality.mask(unknown_only, "excluded_unknown_frd_missing")
    scope = scope.mask(amb_only, "excluded_only_ambiguous_same_day")
    quality = quality.mask(amb_only, "excluded_ambiguous_same_day")
    scope = scope.mask(floor_only, "excluded_only_period_end_floor_applied")
    quality = quality.mask(floor_only, "excluded_period_end_floor_applied")
    mixed = no_admitted & (merged["excluded_rows"].fillna(0) > 0) & ~(lc_only | lr_only | unknown_only | amb_only | floor_only)
    scope = scope.mask(mixed, "excluded_mixed_non_first_annual_records")
    quality = quality.mask(mixed, "excluded_mixed_nonfirst_or_floor_records")
    scope = scope.mask(matched, "original_annual_report")
    quality = quality.mask(matched, merged["first_disclosure_status"].map(
        {
            "original_confirmed": "original_confirmed",
            "first_observed_earlier_than_frd": "first_observed_earlier_than_frd",
            "far_original_period_end": "csmar_far_original_period_end",
        }
    ).fillna("original_annual_report"))
    merged["evidence_scope"] = scope
    merged["evidence_quality"] = quality

    flags = pd.Series("", index=merged.index, dtype="object")
    tie_mask = matched & (merged["evidence_earliest_ties"].fillna(0) > 1)
    flags = flags.mask(matched & merged["value_quarantined"], flags + "value_quarantined;")
    flags = flags.mask(matched & merged["evidence_value_usable"].eq(False).fillna(False), flags + "value_unusable;")
    flags = flags.mask(tie_mask, flags + "same_day_tie_min_announcement_id;")
    flags = flags.mask(matched & merged["ev_announced_before_frd"].fillna(False).astype(bool), flags + "announced_before_frd;")
    flags = flags.mask(matched & merged["first_disclosure_status"].eq("first_observed_earlier_than_frd"), flags + "earlier_than_frd;")
    flags = flags.str.rstrip(";")
    merged["evidence_quality_flags"] = flags

    gap = pd.Series("non_annual_period_statutory_only", index=merged.index, dtype="object")
    gap = gap.mask(is_annual & (years <= 2014) & ~matched, "csmar_original_annual_announcement_evidence_missing")
    gap = gap.mask(is_annual & (years >= 2015) & ~matched, "alpha_first_annual_report_evidence_missing")
    gap = gap.mask(matched, None)
    merged["coverage_gap"] = gap

    merged["announcement_evidence_ref"] = merged.apply(build_evidence_ref, axis=1)
    # 校验：证据行 actual=公告日；available=max(stat,公告日)；certified 必 False；basis 不在 P 白名单。
    cert = merged["certified"]
    if bool(cert.any()):
        raise ValueError("v2 不允许 certified=True")
    if bool((merged["availability_basis"] == "max_statutory_and_announcement").any()):
        raise ValueError("v2 不允许 max_statutory_and_announcement 认证 basis")
    bad = matched & (
        merged["announcement_evidence_ref"].isna()
        | merged["actual_announcement_at"].isna()
        | (merged["available_at"] < merged["actual_announcement_at"])
        | (merged["available_at"].dt.normalize() < merged["statutory_deadline"])
    )
    if bool(bad.any()):
        raise ValueError(f"证据行时点异常: {int(bad.sum())} 行")
    non_matched_bad = (~matched) & (merged["actual_announcement_at"].notna() | merged["announcement_evidence_ref"].notna())
    if bool(non_matched_bad.any()):
        raise ValueError(f"非证据行不应有 actual/ref: {int(non_matched_bad.sum())} 行")

    for time_col in ("report_date", "statutory_deadline", "actual_announcement_at", "evidence_available_at",
                     "available_at", "announcement_date"):
        merged[time_col] = pd.to_datetime(merged[time_col]).astype("datetime64[ns]")

    ordered = list(OLD_COLUMNS) + [c for c in PROVENANCE_COLUMNS if c in merged.columns] + [
        c for c in EVIDENCE_COLUMNS if c in merged.columns
    ]
    extra = [c for c in merged.columns if c not in ordered and not c.startswith("ev_") and c not in {"announced_rows", "excluded_rows", "excluded_later_comparative_rows", "excluded_later_restatement_rows", "excluded_unknown_frd_rows", "excluded_ambiguous_same_day_rows", "excluded_floor_rows", "excluded_reasons"}]
    return merged[ordered + extra].reset_index(drop=True)


# ─── 输入读取 ──────────────────────────────────────────────────────


def load_old_csrc_axis(db_path: Path) -> pd.DataFrame:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        return con.execute(
            "SELECT stock_code, effective_date, level1, level2, source FROM industry_history "
            "WHERE source='csmar_indcd' AND effective_date < DATE '2023-06-30'"
        ).df()
    finally:
        con.close()


def load_capco_new_axis(db_path: Path) -> pd.DataFrame:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        return con.execute(
            "SELECT stock_code, report_date, level1_code, level1_name, level2_code, level2_name, "
            "legacy_indcd, legacy_indcd_name, legacy_same_code, in_new_scope, disclosure_source, "
            "available_at, source FROM industry_observation "
            "WHERE taxonomy='capco_association' AND report_date >= DATE '2023-06-30'"
        ).df()
    finally:
        con.close()


def load_csmar_raw(db_path: Path) -> pd.DataFrame:
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        return con.execute(
            "SELECT stock_code, CAST(period_end AS DATE) AS report_date, row_kind, timing_certified, "
            "announcement_date, available_at, observation_key, source_file, source_row_no, announcement_source "
            "FROM csmar_long_financial_observation"
        ).df()
    finally:
        con.close()


def load_alpha_raw(alpha_parquet: Path) -> pd.DataFrame:
    con = duckdb.connect(":memory:")
    try:
        return con.execute(
            """
            SELECT stock_code, CAST(period_end AS DATE) AS report_date, observation_kind,
                   usable_pit_candidate, quarantine, announcement_id, announcement_date, available_at,
                   observation_key, revision_kind, first_disclosure_status, period_end_floor_applied,
                   announced_before_frd, source, source_file, source_row_no
            FROM read_parquet(?)
            WHERE observation_kind='annual_report' AND YEAR(period_end) >= 2015
            """,
            [str(alpha_parquet)],
        ).df()
    finally:
        con.close()


# ─── 汇总 ──────────────────────────────────────────────────────────


def summarize_v2(
    out: pd.DataFrame,
    *,
    axis_stats: dict[str, Any],
    csmar_stats: dict[str, Any],
    alpha_stats: dict[str, Any],
    ledger: pd.DataFrame,
    transition: dict[str, Any],
    v1_comparison: dict[str, Any],
    input_info: dict[str, Any],
) -> dict[str, Any]:
    frame = out.copy()
    frame["report_date"] = pd.to_datetime(frame["report_date"])
    frame["year"] = frame["report_date"].dt.year
    frame["is_annual"] = (frame["report_date"].dt.month == 12) & (frame["report_date"].dt.day == 31)
    frame["is_evidence"] = frame["evidence_status"] == STATUS_MATCHED

    by_year: list[dict[str, Any]] = []
    for year in range(1990, 2026):
        sub = frame[frame["year"] == year]
        annual = sub[sub["is_annual"]]
        ev = annual[annual["is_evidence"]]
        rows = int(len(annual))
        ev_rows = int(len(ev))
        by_year.append({
            "year": year,
            "all_rows": int(len(sub)),
            "non_annual_rows": int(len(sub) - rows),
            "annual_rows": rows,
            "annual_stocks": int(annual["stock_code"].nunique()),
            "evidence_rows": ev_rows,
            "evidence_stocks": int(ev["stock_code"].nunique()),
            "missing_annual_rows": rows - ev_rows,
            "annual_row_coverage": round(ev_rows / rows, 4) if rows else None,
            "annual_stock_coverage": round(int(ev["stock_code"].nunique()) / int(annual["stock_code"].nunique()), 4) if annual["stock_code"].nunique() else None,
            "csrc_axis_rows": int((sub["taxonomy"] == TAXONOMY_CSRC_2012).sum()),
            "capco_axis_rows": int((sub["taxonomy"] == TAXONOMY_CAPCO_ASSOCIATION).sum()),
            "certified_rows": 0,
        })

    def _group(sub: pd.DataFrame, label: str) -> dict[str, Any]:
        annual = sub[sub["is_annual"]]
        ev = annual[annual["is_evidence"]]
        rows = int(len(annual))
        ev_rows = int(len(ev))
        return {
            "label": label,
            "all_rows": int(len(sub)),
            "annual_rows": rows,
            "annual_stocks": int(annual["stock_code"].nunique()),
            "evidence_rows": ev_rows,
            "evidence_stocks": int(ev["stock_code"].nunique()),
            "missing_annual_rows": rows - ev_rows,
            "non_annual_rows": int(len(sub) - rows),
            "annual_row_coverage": round(ev_rows / rows, 4) if rows else None,
            "annual_stock_coverage": round(int(ev["stock_code"].nunique()) / int(annual["stock_code"].nunique()), 4) if annual["stock_code"].nunique() else None,
            "evidence_kinds": {str(k): int(v) for k, v in ev["evidence_kind"].value_counts().items()},
            "value_quarantined_evidence_rows": int(ev["value_quarantined"].fillna(False).astype(bool).sum()),
        }

    groups = {
        "csrc_1990_2014_csmar": _group(frame[(frame["year"] <= 2014)], "csrc_2012 + CSMAR FAR (1990-2014)"),
        "csrc_2015_2022_alpha": _group(frame[(frame["year"] >= 2015) & (frame["year"] <= 2022)], "csrc_2012 + Alpha original annual (2015-2022)"),
        "capco_2023_2025_alpha": _group(frame[frame["year"] >= 2023], "capco_association + Alpha original annual (2023-2025)"),
    }
    by_axis = {
        "csrc_2012": _group(frame[frame["taxonomy"] == TAXONOMY_CSRC_2012], "csrc_2012 old axis"),
        "capco_association": _group(frame[frame["taxonomy"] == TAXONOMY_CAPCO_ASSOCIATION], "capco_association new axis"),
    }
    by_evidence_source = {
        "csmar_far_annodt": _group(frame[frame["evidence_kind"] == KIND_CSMAR], "CSMAR FAR original annual evidence"),
        "alphapilot_original_annual": _group(frame[frame["evidence_kind"] == KIND_ALPHA], "Alpha original first annual evidence"),
    }
    annual_all = frame[frame["is_annual"]]
    ev_all = annual_all[annual_all["is_evidence"]]
    totals = {
        "industry_rows": int(len(frame)),
        "stocks": int(frame["stock_code"].nunique()),
        "annual_rows": int(len(annual_all)),
        "annual_stocks": int(annual_all["stock_code"].nunique()),
        "evidence_rows": int(len(ev_all)),
        "evidence_stocks": int(ev_all["stock_code"].nunique()),
        "missing_annual_rows": int(len(annual_all) - len(ev_all)),
        "non_annual_rows": int((~frame["is_annual"]).sum()),
        "certified_rows": 0,
        "certified_stocks": 0,
        "csrc_axis_rows": int((frame["taxonomy"] == TAXONOMY_CSRC_2012).sum()),
        "capco_axis_rows": int((frame["taxonomy"] == TAXONOMY_CAPCO_ASSOCIATION).sum()),
        "evidence_rows_value_quarantined": int(ev_all["value_quarantined"].fillna(False).astype(bool).sum()),
    }
    samples: list[dict[str, Any]] = []
    sample_cols = [
        "stock_code", "report_date", "taxonomy", "level2_code", "level2_name", "label_origin",
        "annual_evidence_status", "evidence_scope", "evidence_quality", "evidence_quality_flags",
        "announcement_date", "actual_announcement_at", "evidence_available_at", "statutory_deadline",
        "available_at", "availability_basis", "certified", "certification_stage",
        "announcement_evidence_ref", "first_disclosure_status", "value_quarantined", "coverage_gap",
    ]
    sample_codes = ["000008", "000001", "000333", "000513", "000539", "600053", "600519"]
    sample_mask = frame["stock_code"].isin(sample_codes) & frame["year"].between(2015, 2024)
    for record in frame[sample_mask].sort_values(["stock_code", "report_date"]).to_dict("records"):
        record["annual_evidence_status"] = record["evidence_status"] if record["is_annual"] else "n/a_non_annual"
        row = {col: record.get(col) for col in sample_cols}
        for col in ("report_date", "announcement_date", "actual_announcement_at", "evidence_available_at",
                    "statutory_deadline", "available_at"):
            val = row.get(col)
            row[col] = str(val)[:10] if val is not None and not pd.isna(val) else None
        samples.append(row)

    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _utc_now(),
        "inputs": input_info,
        "totals": totals,
        "by_year": by_year,
        "by_axis": by_axis,
        "by_evidence_source": by_evidence_source,
        "groups": groups,
        "axis": axis_stats,
        "evidence_selection": {"csmar": csmar_stats, "alpha": alpha_stats},
        "excluded_ledger": {
            "rows": int(len(ledger)),
            "groups_with_excluded_rows": int((ledger["excluded_rows"] > 0).sum()) if len(ledger) else 0,
            "groups_with_later_comparative": int((ledger["excluded_later_comparative_rows"] > 0).sum()) if len(ledger) else 0,
            "later_comparative_rows_total": int(ledger["excluded_later_comparative_rows"].sum()) if len(ledger) else 0,
            "later_restatement_rows_total": int(ledger["excluded_later_restatement_rows"].sum()) if len(ledger) else 0,
            "unknown_frd_rows_total": int(ledger["excluded_unknown_frd_rows"].sum()) if len(ledger) else 0,
            "ambiguous_same_day_rows_total": int(ledger["excluded_ambiguous_same_day_rows"].sum()) if len(ledger) else 0,
            "floor_rows_total": int(ledger["excluded_floor_rows"].sum()) if len(ledger) else 0,
            "groups_only_later_comparative": int(((ledger["announced_rows"] == 0) & (ledger["excluded_later_comparative_rows"] > 0) & (ledger["excluded_rows"] == ledger["excluded_later_comparative_rows"])).sum()) if len(ledger) else 0,
        },
        "evidence_scope_counts": {str(k): int(v) for k, v in frame["evidence_scope"].value_counts().items()},
        "evidence_quality_counts": {str(k): int(v) for k, v in frame["evidence_quality"].value_counts().items()},
        "evidence_quality_flags_counts": {str(k): int(v) for k, v in frame["evidence_quality_flags"].fillna("").value_counts().items()},
        "coverage_gap_counts": {str(k): int(v) for k, v in frame["coverage_gap"].fillna("none").value_counts().items()},
        "availability_basis_counts": {str(k): int(v) for k, v in frame["availability_basis"].value_counts().items()},
        "evidence_status_counts": {str(k): int(v) for k, v in frame["evidence_status"].value_counts().items()},
        "samples": samples,
        "mixed_axis_correction": transition,
        "v1_vs_v2_evidence": v1_comparison,
        "certification": {
            "certified_definition": "ALL ROWS certified=False; evidence rows are report-visibility proxies only and use availability_basis='report_proxy_annual_visible' (not in engine P whitelist)",
            "all_certified_false": True,
            "p_whitelist": ["max_statutory_and_announcement", "actual_announcement_verified", "announcement_verified"],
            "report_proxy_basis": BASIS_REPORT_PROXY,
            "report_proxy_in_p_whitelist": False,
            "independent_review_required": True,
            "note": "年报披露日只证明年报可见，不证明行业标签公开/生效；本 v2 不提供任何 P 认证行，P 模式安全排除等待真实行业标签公开证据。",
        },
        "assumptions_and_limitations": [
            "拆轴：pre-2023-06-30 用旧 industry_history.csmar_indcd（旧证监会 Indcd，2012 版分类）；2023-06-30+ 用 capco_association（协会 Indcd1）。旧表 level1 实为行业名称（Indnme）、level2 为代码（Indcd），无独立门类列，门类字母/名称由代码派生；旧行 disclosure_source 未保留（None），taxonomy=csrc_2012。",
            "证据断言仅到'该期年报公告日可见'：不能证明行业标签在该日公开/生效；因此全部 certified=False、basis=report_proxy_annual_visible（非 P 白名单），P 模式安全排除。",
            "actual_announcement_at=公告日（date-only 00:00），不是公告时刻；available_at=max(法定截止日, 公告日)；证据的下一交易日另存 evidence_available_at。",
            "证据来自 normalized 原始 annual_report 记录（含 quarantine/不可用值行）；只认 first_disclosure_status ∈ {original_confirmed, first_observed_earlier_than_frd}、revision_kind != later_observed、非 period_end_floor_applied；排除 later_comparative/后见重述/unknown_frd/ambiguous_same_day，记录进 excluded ledger。",
            "Alpha 同日多公告只能按最小 announcement_id 确定性取一枚（earliest_ties/quality flags 留痕），无法证明公告先后；value_quarantined 仅表示值质量异常，与公告日证据解耦。",
            "旧 csrc_2012 轴只到 2023-03-31（2023 年报/2024 年报属协会口径）；1990–2014 仅 2,715 只有 FAR 原始年报证据（long 共 2,917 只）；2015–2024 仍缺 7,5xx 行（含无 Alpha 年度记录/仅被排除候选）；2025 年 capco 无 12-31 年报行（capco 止 2025-03-31）。",
            "CSMAR Annodt 是 FAR 供应商字段；Alpha 公告记录/ID 未逐条回链 CNINFO 原文；certified=False 之下的 basis 仅作时间可用性代理，不是 P 认证。",
            "除 000008/000001/000333 及列名样本外，未对全市场全部 138 只改轴逐一业务核验；量化指标以本轮可复算数字为准。",
        ],
    }


# ─── 混合轴消除 / v1 对照 / 2022→2023 过渡 ─────────────────────────


def compare_v1_v2_evidence(v1_path: Path, v2_out: pd.DataFrame, alpha_raw: pd.DataFrame) -> dict[str, Any]:
    """v1 certified(72,734) vs v2 evidence 集合：recovered / dropped 及原因。"""
    if not v1_path.exists():
        return {"v1_parquet_missing": str(v1_path)}
    v1 = pd.read_parquet(v1_path)
    v1_ev = v1[v1["certified"].fillna(False).astype(bool)]
    v1_keys = set(zip(v1_ev["stock_code"].astype(str), pd.to_datetime(v1_ev["report_date"]).dt.normalize(), strict=False))
    v2_ev = v2_out[v2_out["evidence_status"] == STATUS_MATCHED]
    v2_keys = set(zip(v2_ev["stock_code"].astype(str), pd.to_datetime(v2_ev["report_date"]).dt.normalize(), strict=False))
    recovered = sorted(v2_keys - v1_keys)
    dropped = sorted(v1_keys - v2_keys)
    # dropped 原因：按 Alpha annual_report 原始组状态（v1 选中的 2015+ 证据）
    work = alpha_raw.copy()
    work["report_date"] = pd.to_datetime(work["report_date"]).dt.normalize()
    work["stock_code"] = work["stock_code"].astype(str).str.strip()
    status: dict[tuple[str, pd.Timestamp], str] = {}
    for (code, rd), group in work.groupby(["stock_code", "report_date"], sort=False):
        parts: list[str] = []
        if int((group["first_disclosure_status"] == "first_observed_later_comparative").sum()) > 0:
            parts.append("later_comparative")
        if int((group["revision_kind"] == "later_observed").sum()) > 0:
            parts.append("later_observed")
        if int((group["first_disclosure_status"] == "unknown_frd_missing").sum()) > 0:
            parts.append("unknown_frd")
        if int((group["first_disclosure_status"] == "ambiguous_same_day").sum()) > 0:
            parts.append("ambiguous_same_day")
        if int(group["period_end_floor_applied"].sum()) > 0:
            parts.append("floor_applied")
        if int(group["first_disclosure_status"].isin(ALLOWED_ALPHA_STATUSES).sum()) > 0:
            parts.append("has_allowed")
        status[(str(code), pd.Timestamp(rd))] = "|".join(parts) or "other"
    dropped_reasons: Counter[str] = Counter()
    for key in dropped:
        dropped_reasons[status.get(key, "csmar_or_missing_alpha_record")] += 1
    recovered_by_year = Counter(key[1].year for key in recovered)
    dropped_by_year = Counter(key[1].year for key in dropped)
    recovered_codes = sorted({key[0] for key in recovered})
    return {
        "v1_evidence_rows": len(v1_keys),
        "v2_evidence_rows": len(v2_keys),
        "both": len(v1_keys & v2_keys),
        "recovered_rows": len(recovered),
        "recovered_stocks": len(recovered_codes),
        "recovered_by_year": {str(k): int(v) for k, v in sorted(recovered_by_year.items())},
        "recovered_codes_sample": recovered_codes[:40],
        "recovered_contains_000333_2020_2021": ("000333", pd.Timestamp("2020-12-31")) in recovered and ("000333", pd.Timestamp("2021-12-31")) in recovered,
        "recovered_contains_000513_2021_2022_2023": all(("000513", pd.Timestamp(f"{y}-12-31")) in recovered for y in (2021, 2022, 2023)),
        "recovered_contains_000539_2023_2024": all(("000539", pd.Timestamp(f"{y}-12-31")) in recovered for y in (2023, 2024)),
        "recovered_contains_600053_2023": ("600053", pd.Timestamp("2023-12-31")) in recovered,
        "dropped_rows": len(dropped),
        "dropped_by_year": {str(k): int(v) for k, v in sorted(dropped_by_year.items())},
        "dropped_by_reason": dict(dropped_reasons),
    }


def quantify_axis_correction(
    old_rows: pd.DataFrame, capco_pre: pd.DataFrame, v2_out: pd.DataFrame, v1_path: Path
) -> dict[str, Any]:
    """量化混轴消除：v2 旧轴（csrc_2012）vs v1（capco pre-2023）的代码差异；2022→2023 过渡变化。"""
    old = old_rows.copy()
    old["stock_code"] = old["stock_code"].astype(str).str.strip()
    old["report_date"] = pd.to_datetime(old["report_date"]).dt.normalize()
    old["old_code"] = old["level2"].astype(str).str.strip()
    old["old_l1"] = old["old_code"].str[0]
    cap = capco_pre.copy()
    cap["stock_code"] = cap["stock_code"].astype(str).str.strip()
    cap["report_date"] = pd.to_datetime(cap["report_date"]).dt.normalize()
    cap["cap_code"] = cap["level2_code"].astype(str).str.strip()
    cap["cap_l1"] = cap["level1_code"].astype(str).str.strip()
    m = old.merge(cap[["stock_code", "report_date", "cap_code", "cap_l1"]], on=["stock_code", "report_date"], how="inner")
    m["same_code"] = m["old_code"] == m["cap_code"]
    m["same_l1"] = m["old_l1"] == m["cap_l1"]
    m["is_annual"] = (m["report_date"].dt.month == 12) & (m["report_date"].dt.day == 31)
    cross_l1 = m[~m["same_l1"]]
    out = {
        "pre_2023_rows_compared": int(len(m)),
        "code_diff_rows": int((~m["same_code"]).sum()),
        "code_diff_stocks": int(m.loc[~m["same_code"], "stock_code"].nunique()),
        "l1_diff_rows": int((~m["same_l1"]).sum()),
        "l1_diff_stocks": int(m.loc[~m["same_l1"], "stock_code"].nunique()),
        "annual_code_diff_rows": int(((~m["same_code"]) & m["is_annual"]).sum()),
        "annual_code_diff_stocks": int(m.loc[(~m["same_code"]) & m["is_annual"], "stock_code"].nunique()),
        "annual_2015_2022_code_diff_rows": int(((~m["same_code"]) & m["is_annual"] & (m["report_date"].dt.year >= 2015)).sum()),
        "annual_2015_2022_code_diff_stocks": int(m.loc[(~m["same_code"]) & m["is_annual"] & (m["report_date"].dt.year >= 2015), "stock_code"].nunique()),
        "l1_diff_details": [
            {"stock_code": r.stock_code, "report_date": str(r.report_date)[:10], "old_code": r.old_code,
             "capco_code": r.cap_code, "old_l1": r.old_l1, "capco_l1": r.cap_l1}
            for r in cross_l1.itertuples(index=False)
        ],
        "cross_l1_stocks": sorted(cross_l1["stock_code"].unique().tolist()),
        "example_000008": [
            {"report_date": str(r.report_date)[:10], "old_code": r.old_code, "old_l1_name": r.level1,
             "capco_code": r.cap_code, "v2_taxonomy": "csrc_2012"}
            for r in m[m["stock_code"] == "000008"].itertuples(index=False)
            if r.report_date.year in (2015, 2018, 2022, 2023)
        ],
    }
    # 2022→2023 v1 vs v2 过渡（仅年报 12-31；同一股票两年都有行）
    v2 = v2_out.copy()
    v2["report_date"] = pd.to_datetime(v2["report_date"]).dt.normalize()
    v2 = v2[(v2["report_date"].dt.month == 12) & (v2["report_date"].dt.day == 31)]
    a = v2[v2["report_date"] == pd.Timestamp("2022-12-31")].set_index("stock_code")
    b = v2[v2["report_date"] == pd.Timestamp("2023-12-31")].set_index("stock_code")
    common = sorted(set(a.index) & set(b.index))
    v2_l1 = sum(1 for c in common if a.loc[c, "level1_code"] != b.loc[c, "level1_code"])
    v2_l2 = sum(1 for c in common if a.loc[c, "level2_code"] != b.loc[c, "level2_code"])
    v2_changed = [c for c in common if a.loc[c, "level2_code"] != b.loc[c, "level2_code"]]
    trans = {
        "universe_common_stocks_2022_2023": len(common),
        "v2_l1_changes": v2_l1,
        "v2_l2_changes": v2_l2,
        "v2_changed_sample": [{"stock_code": c, "old_2022": a.loc[c, "level2_code"], "new_2023": b.loc[c, "level2_code"]} for c in v2_changed[:15]],
    }
    if v1_path.exists():
        v1 = pd.read_parquet(v1_path)
        v1["report_date"] = pd.to_datetime(v1["report_date"]).dt.normalize()
        v1 = v1[(v1["report_date"].dt.month == 12) & (v1["report_date"].dt.day == 31)]
        va = v1[v1["report_date"] == pd.Timestamp("2022-12-31")].set_index("stock_code")
        vb = v1[v1["report_date"] == pd.Timestamp("2023-12-31")].set_index("stock_code")
        vc = sorted(set(va.index) & set(vb.index))
        v1_l1 = sum(1 for c in vc if va.loc[c, "level1_code"] != vb.loc[c, "level1_code"])
        v1_l2 = sum(1 for c in vc if va.loc[c, "level2_code"] != vb.loc[c, "level2_code"])
        trans.update({
            "v1_common_stocks": len(vc),
            "v1_l1_changes": v1_l1,
            "v1_l2_changes": v1_l2,
            "l1_changes_eliminated": v1_l1 - v2_l1,
            "l2_changes_eliminated": v1_l2 - v2_l2,
            "v1_changed_000008": {"2022": va.loc["000008", "level2_code"] if "000008" in va.index else None,
                                  "2023": vb.loc["000008", "level2_code"] if "000008" in vb.index else None},
            "v2_changed_000008": {"2022": a.loc["000008", "level2_code"] if "000008" in a.index else None,
                                  "2023": b.loc["000008", "level2_code"] if "000008" in b.index else None},
        })
    out["transition_2022_to_2023"] = trans
    return out


# ─── 主流程 ────────────────────────────────────────────────────────


def build(db_path: Path, alpha_parquet: Path, out_dir: Path, v1_path: Path | None = None) -> dict[str, Any]:
    started = _utc_now()
    out_dir.mkdir(parents=True, exist_ok=True)
    old_rows = load_old_csrc_axis(db_path)
    capco_new = load_capco_new_axis(db_path)
    industry, axis_stats = assemble_industry_axis(old_rows, capco_new)

    csmar_raw = load_csmar_raw(db_path)
    csmar_ev, csmar_stats = select_csmar_evidence(csmar_raw)
    alpha_raw = load_alpha_raw(alpha_parquet)
    alpha_ev, alpha_stats, ledger = select_alpha_raw_evidence(alpha_raw)

    out = attach_evidence_v2(industry, csmar_ev, alpha_ev, ledger)
    out_path = out_dir / "industry_evidence_v2.parquet"
    out.to_parquet(out_path, index=False)
    ledger_path = out_dir / "industry_evidence_v2_excluded_ledger.parquet"
    ledger.to_parquet(ledger_path, index=False)

    # v1 对比 & 轴修正量化（v1 路径默认同目录 industry_evidence.parquet）
    v1_path = v1_path if v1_path is not None else out_dir / "industry_evidence.parquet"
    v1_comparison = compare_v1_v2_evidence(v1_path, out, alpha_raw)
    # capco pre-2023 行（只用于对照；不进入 v2）
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        capco_pre = con.execute(
            "SELECT stock_code, report_date, level1_code, level2_code FROM industry_observation "
            "WHERE taxonomy='capco_association' AND report_date < DATE '2023-06-30'"
        ).df()
    finally:
        con.close()
    old_flat = old_rows.copy()
    old_flat["report_date"] = pd.to_datetime(old_flat["effective_date"]).dt.normalize()
    transition = quantify_axis_correction(old_flat, capco_pre, out, v1_path)

    summary = summarize_v2(
        out,
        axis_stats=axis_stats,
        csmar_stats=csmar_stats,
        alpha_stats=alpha_stats,
        ledger=ledger,
        transition=transition,
        v1_comparison=v1_comparison,
        input_info={
            "db": str(db_path),
            "alpha_parquet": str(alpha_parquet),
            "v1_evidence_parquet_for_comparison": str(v1_path),
            "old_csrc_axis_rows_loaded": int(len(old_rows)),
            "capco_new_axis_rows_loaded": int(len(capco_new)),
            "csmar_long_rows_read": csmar_stats.get("input_rows"),
            "alpha_annual_report_rows_read_2015plus": alpha_stats.get("input_rows"),
        },
    )
    summary["output"] = {
        "path": str(out_path),
        "rows": int(len(out)),
        "columns": list(out.columns),
        "sha256": _sha256(out_path),
        "bytes": out_path.stat().st_size,
        "excluded_ledger_path": str(ledger_path),
        "excluded_ledger_rows": int(len(ledger)),
    }
    summary["started_at"] = started
    summary["finished_at"] = _utc_now()
    (out_dir / "industry_evidence_v2_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1, default=str), encoding="utf-8"
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="行业证据 v2：拆轴 + 公告证据解耦 + 撤销报告代理认证")
    parser.add_argument("--db", default=None)
    parser.add_argument("--alpha-parquet", default=None)
    parser.add_argument("--out-dir", default=None, help=f"默认 {DEFAULT_OUT_DIR}")
    parser.add_argument("--v1-parquet", default=None, help="v1 industry_evidence.parquet（对照用）")
    args = parser.parse_args()
    db_path = resolve_db(args.db)
    alpha_parquet = Path(args.alpha_parquet) if args.alpha_parquet else DEFAULT_ALPHA_PARQUET
    if not alpha_parquet.exists():
        raise FileNotFoundError(f"Alpha normalized parquet 不存在: {alpha_parquet}")
    out_dir = Path(args.out_dir) if args.out_dir else DEFAULT_OUT_DIR
    summary = build(db_path, alpha_parquet, out_dir, Path(args.v1_parquet) if args.v1_parquet else None)
    print(json.dumps({
        "out": summary["output"]["path"],
        "rows": summary["totals"],
        "axis": summary["axis"],
        "evidence_selection": summary["evidence_selection"],
        "v1_vs_v2": summary["v1_vs_v2_evidence"],
        "transition": summary["mixed_axis_correction"].get("transition_2022_to_2023"),
    }, ensure_ascii=False, indent=1, default=str))


if __name__ == "__main__":
    main()
