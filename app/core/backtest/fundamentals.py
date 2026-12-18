"""PIT 年度基本面指标 + 区间总回报（调用 app.core.total_return）。

- 所有财务值都经 ``data.financial_at(code, report_date, cutoff, certified_only=...)`` 读取；
  P 模式强制 cutoff + certified_only；L 模式显式 ``allow_latest=True`` 并标 backtest_eligible=False。
- 指标以公司公告年报表述；平均投入资本用期初/期末均值；缺上一年不得用期末代替。
- 配股政策映射：decline→total_return.subscription="lapse"；subscribe→"exercise"。
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass, field
from typing import Any

from app.core.backtest.contracts import (
    LATEST_ONLY_DERIVED_SOURCE,
    RETURN_FORMULA_VERSION,
    BacktestError,
    CorporateActionEvent,
    FinancialObservation,
    FutureDataError,
    as_date,
    as_datetime,
)
from app.core.backtest.data import BacktestData
from app.core.total_return import compute_total_return_series, event_return_factor

#: 参与 PIT 年度指标计算的规范字段（与正式库/ staging 的规范列对齐；别名见 _val）。
STOCK_FIELDS: tuple[str, ...] = (
    "revenue",
    "total_operating_revenue",
    "operating_profit",
    "total_profit",
    "income_tax",
    "net_profit",
    "parent_net_profit",
    "total_equity",
    "total_equity_parent",
    "total_assets",
    "total_liabilities",
    "short_term_loans",
    "long_term_loans",
    "bonds_payable",
    "interest_bearing_debt",
    "cf_from_operating",
    "ocf",
    "capex",
)

METRIC_NAMES: tuple[str, ...] = (    "revenue",
    "parent_net_profit",
    "net_profit",
    "operating_profit",
    "total_profit",
    "income_tax",
    "total_equity",
    "total_equity_parent",
    "total_assets",
    "total_liabilities",
    "invested_capital_end",
    "invested_capital_avg",
    "debt",
    "ocf",
    "capex",
    "fcf",
    "revenue_growth",
    "net_profit_growth",
    "roe",
    "roic_operating",
    "roic_nopat",
    "effective_tax_rate",
    "debt_ratio",
    "ocf_to_net_profit",
    "capex_to_ocf",
    "net_margin",
)

# Baostock-original-report derived supplement: only fills a missing metric,
# never overwrites an Alpha value.  Definitions validated against 30 stocks
# with complete original Alpha data (alignment-evidence.json): roe/debt exact;
# ocf/np exact when parent NP > 0; net_margin 29/30 <5% rel diff (max 5.93%).
SUPPLEMENT_METRIC_KEYS = ("roe", "ocf_to_net_profit", "debt_ratio", "net_margin")


def _val(obs: dict[str, Any], *names: str) -> float | None:
    for name in names:
        o = obs.get(name)
        if o is not None and o.value is not None and math.isfinite(o.value):
            return float(o.value)
    return None


def _revenue(obs: dict[str, Any]) -> float | None:
    return _val(obs, "revenue", "total_operating_revenue")


def _operating_profit(obs: dict[str, Any]) -> float | None:
    return _val(obs, "operating_profit")


def _total_profit(obs: dict[str, Any]) -> float | None:
    return _val(obs, "total_profit")


def _income_tax(obs: dict[str, Any]) -> float | None:
    return _val(obs, "income_tax")


def _net_profit(obs: dict[str, Any]) -> float | None:
    return _val(obs, "net_profit", "parent_net_profit")


def _parent_net_profit(obs: dict[str, Any]) -> float | None:
    return _val(obs, "parent_net_profit", "net_profit")


def _total_equity(obs: dict[str, Any]) -> float | None:
    return _val(obs, "total_equity")


def _parent_equity(obs: dict[str, Any]) -> float | None:
    return _val(obs, "total_equity_parent", "total_equity")


def _total_assets(obs: dict[str, Any]) -> float | None:
    return _val(obs, "total_assets")


def _total_liabilities(obs: dict[str, Any]) -> float | None:
    return _val(obs, "total_liabilities")


def _debt(obs: dict[str, Any]) -> float | None:
    """有息负债 = 短借+长借+应付债券（可显式 interest_bearing_debt 覆盖）。"""
    direct = _val(obs, "interest_bearing_debt")
    if direct is not None:
        return direct
    parts = [_val(obs, n) for n in ("short_term_loans", "long_term_loans", "bonds_payable")]
    present = [p for p in parts if p is not None]
    if not present:
        return None
    return float(sum(present))


def _ocf(obs: dict[str, Any]) -> float | None:
    return _val(obs, "cf_from_operating", "ocf")


def _capex(obs: dict[str, Any]) -> float | None:
    return _val(obs, "capex")


def invested_capital(obs: dict[str, Any]) -> float | None:
    eq = _total_equity(obs)
    debt = _debt(obs)
    if eq is None or debt is None:
        return None
    return eq + debt


def effective_tax_rate(obs: dict[str, Any]) -> tuple[float | None, str | None]:
    """有效税率 = 所得税费用/利润总额；只接受 (0, 1] 且两者为正的有效值。"""
    profit = _total_profit(obs)
    tax = _income_tax(obs)
    if profit is None or tax is None:
        return None, "tax_fields_missing"
    if profit <= 0:
        return None, "nonpositive_pretax_profit"
    rate = tax / profit
    if rate < 0 or rate > 1:
        return None, "tax_rate_out_of_range"
    return rate, None


@dataclass
class YearMetrics:
    year: int
    available: bool
    metrics: dict[str, float | None] = field(default_factory=dict)
    null_reasons: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "year": self.year,
            "available": self.available,
            "metrics": dict(self.metrics),
            "null_reasons": dict(self.null_reasons),
        }


# ── 年度期末口径（annual period eligibility）────────────────────────────
#: 年末 period_end 年度指标可纳入的 observation_kind（不含 express_report/forecast/中期季报）。
ANNUAL_PERIOD_OBSERVATION_KINDS: tuple[str, ...] = ("annual_report", "quarterly_report")
#: 年度值来源类别（保持 first_disclosure/revision/kind 原义，不把后续比较数改标 original）。
ANNUAL_VALUE_SOURCE_CLASSES: tuple[str, ...] = ("original_annual", "later_comparative", "revision")
#: P 模式版本优先级：cutoff 可知的年度报表重述/更正 > 原始年报 > 后续比较/后续年度值兜底。
#: 2026-12-18 residual guard：年末 later_revision（annual_report 与 quarterly_report 均适用）
#: 仅在 CNINFO period mismatch is False 时保留原行为；mismatch=True/None 隔离（回退 original/first，
#: C4 certified 不受此 proxy 限制）。
ANNUAL_METRIC_VALUE_POLICY = "asof_revision_then_original_annual_then_later_comparative"
_ORIGINAL_ANNUAL_REVISION_KINDS: tuple[str, ...] = ("first_observed", "original")
_REVISION_KINDS: tuple[str, ...] = ("restatement", "correction", "restated")

# ── 年度财务信任契约（2026-12-18 review38 must-fix；task-73）────────────────
#: 两套 P 读取契约，**不得混用**：
#: - ``t1_candidate_compat``：既有 T1/A-B/行业面板候选兼容路径（staging certified=0 仍可读，
#:   不改既有 T1 输入）；但在本层做 fail-safe 版本隔离：annual_report 的
#:   mismatch-restatement / 未验证 annual later-comparative 不进选中、不优先于 original；
#:   真重述（如 600518 2018）保留在 quarantine 清单，待 C4 认证账本恢复。
#: - ``c4_certified_pact``：P0-5 / P 面板新契约；只读 ``certified=True`` 且 PIT 合格的观测；
#:   certified=0 → 空/blocked（绝不回退 usable_pit_candidate 候选）。
#: - ``l_descriptive``：L 描述路径（allow_latest=True）；排除 mismatch-restatement / 未验证
#:   later versions，只保留 original / 已验证修订 / 首次比较观测，并显著输出 quarantine 告警。
ANNUAL_FINANCIAL_POLICY_T1 = "t1_candidate_compat"
ANNUAL_FINANCIAL_POLICY_C4 = "c4_certified_pact"
ANNUAL_FINANCIAL_POLICIES: tuple[str, ...] = (ANNUAL_FINANCIAL_POLICY_T1, ANNUAL_FINANCIAL_POLICY_C4)
ANNUAL_FINANCIAL_POLICY_L = "l_descriptive"
#: 新 C4 certified 账本的 loader 可把该属性设为 True：同一 ``BacktestData`` 的 P 读取自动走
#: c4 契约；未设置（现有 staging/T1 数据）保持 T1 候选兼容。不要用 certified 数量猜测契约。
FINANCIAL_CERTIFICATION_PACT_ATTR = "financial_certification_pact"

#: 版本隔离 proxy 原因。FinancialObservation 不含 cninfo_report_period_mismatch
#: （staging adapter 未传该列；本任务不改 adapter/contracts），因此用现有 flag 识别
#: mismatch 主集：annual_report×not_applicable_later_version×restatement 48,392 行
#: （mismatch=True）+ 3,676 行（mismatch=None），覆盖 001227/000513 假重述与 600518 真重述；
#: 另隔离 annual first_observed_later_comparative（mismatch 年报比较数主集）与
#: not_applicable_later_version×later_observed 的 later 版本。
QUARANTINE_MISMATCH_RESTATEMENT = "mismatch_restatement_unverified"
QUARANTINE_ANNUAL_LATER_COMPARATIVE = "unverified_annual_later_comparative"
QUARANTINE_LATER_OBSERVED_VERSION = "later_observed_version_unverified"
MISMATCH_ANNUAL_QUARANTINE_REASONS: tuple[str, ...] = (
    QUARANTINE_MISMATCH_RESTATEMENT, QUARANTINE_ANNUAL_LATER_COMPARATIVE,
)


def resolve_annual_financial_policy(
    data: Any,
    annual_policy: str | None = None,
    *,
    allow_latest: bool = False,
) -> str:
    """解析年度财务读取契约。默认不改变既有 T1：无显式/数据标记时走候选兼容。"""
    if allow_latest:
        if annual_policy is not None and str(annual_policy).strip().lower() != ANNUAL_FINANCIAL_POLICY_L:
            raise ValueError("allow_latest=True 的 L 描述路径固定为 l_descriptive；annual_policy 仅用于 P/T1")
        return ANNUAL_FINANCIAL_POLICY_L
    if annual_policy is not None:
        p = str(annual_policy).strip().lower()
        if p not in ANNUAL_FINANCIAL_POLICIES:
            raise ValueError(
                f"unknown annual_policy={annual_policy!r}; allowed {ANNUAL_FINANCIAL_POLICIES}"
            )
        return p
    if bool(getattr(data, FINANCIAL_CERTIFICATION_PACT_ATTR, False)):
        return ANNUAL_FINANCIAL_POLICY_C4
    return ANNUAL_FINANCIAL_POLICY_T1


def _is_year_end_report(obs: FinancialObservation) -> bool:
    rd = as_date(obs.report_date)
    pe = as_date(obs.period_end) if obs.period_end is not None else rd
    if rd is None or pe is None:
        return False
    return (rd.month, rd.day) == (12, 31) and (pe.month, pe.day) == (12, 31)


def annual_l_latest_allowed(obs: FinancialObservation) -> bool:
    """L（latest_restated 描述）的 original-anchored 过滤谓词（先过滤再选 latest）。

    仅保留：
    - ``original_confirmed`` × ``first_observed``/``original``（原始年报值；含快报 order1 后
      年报 order2 的 original_confirmed×later_observed 吗？不——L 只认 first/original，避免把
      “快报后年报”这类未在 2024 复核的值混入；T1 才把 original_confirmed 全归 original）；
    - ``same_day_quarterly_prior_year`` × ``first_observed``/``original``（与年报同日的首次
      比较值，如 001227 2024 资产负债表）；
    - ``later_revision`` × ``cninfo_report_period_mismatch is False``（MF-2(a)：L 描述取
      最终已验证更正版；mismatch=True/None 未验证修订仍排除）；
    - 兼容例外：``original_confirmed`` × ``correction``（既有 L correction 测试的显式更正；
      2024 真实 staging 无此类行，不影响 preview revision=0）。

    排除：restatement/restated、未验证的 later_revision（mismatch True/None）、later_observed、
    not_applicable_later_version、first_observed_later_comparative、later_quarterly_prior_year、
    quarterly_prior_year_comparison（原值缺失 → None + missing，不回填 suspect/不填 0）。
    """
    fds = str(obs.first_disclosure_status or "").strip().lower()
    rk = str(obs.revision_kind or "").strip().lower()
    if fds == "original_confirmed":
        return rk in ("first_observed", "original", "correction")
    if fds == "same_day_quarterly_prior_year":
        return rk in ("first_observed", "original")
    if fds == "later_revision":
        return obs.cninfo_report_period_mismatch is False
    return False


def annual_quarantine_reason(
    obs: FinancialObservation,
    *,
    annual_policy: str = ANNUAL_FINANCIAL_POLICY_T1,
) -> str:
    """年度版本隔离原因（fail-safe proxy，不是“判真假”的依据）。

    - C4：认证账本是官方原报/比较列/更正公告核验后的产物；真重述可由 C4 恢复为 revision，
      不再套用本 proxy（本函数返回空）。
    - T1/L：隔离年度报表的 mismatch-restatement / 未验证 later-comparative / later-observed
      版本；假、真重述同被隔离（600518 真重述保留在 quarantine 清单，不永久丢弃）。
      年末 ``later_revision``（annual_report 与 quarterly_report）仅当
      ``cninfo_report_period_mismatch is False`` 时保留原行为；True/None 归入本隔离。
    """
    if annual_policy == ANNUAL_FINANCIAL_POLICY_C4:
        return ""
    if not _is_year_end_report(obs):
        return ""
    kind = obs.observation_kind
    fds = str(obs.first_disclosure_status or "").strip().lower()
    rk = str(obs.revision_kind or "").strip().lower()
    # 2026-12-18 residual fix: any year-end ``later_revision`` (annual_report AND
    # quarterly_report) keeps its old behavior ONLY when CNINFO explicitly
    # verified the report period (mismatch=False).  mismatch=True/None stay
    # unverified: quarantine in T1/L and fall back to original/first.  C4
    # certified ledger is unaffected (early return above).
    if fds == "later_revision":
        if obs.cninfo_report_period_mismatch is not False:
            return QUARANTINE_MISMATCH_RESTATEMENT
        return ""
    if kind == "annual_report":
        if fds == "not_applicable_later_version" and rk in _REVISION_KINDS:
            return QUARANTINE_MISMATCH_RESTATEMENT
        if fds in ("first_observed_later_comparative", "not_applicable_later_version") and rk in (
            "restatement", "later_observed",
        ):
            return QUARANTINE_ANNUAL_LATER_COMPARATIVE
        return ""
    if kind == "quarterly_report":
        if fds in ("not_applicable_later_version", "first_observed_later_comparative") and rk == "later_observed":
            return QUARANTINE_LATER_OBSERVED_VERSION
        return ""
    return ""


def annual_period_eligible(
    obs: FinancialObservation,
    *,
    allow_latest_only_derived: bool = False,
    annual_policy: str = ANNUAL_FINANCIAL_POLICY_T1,
) -> bool:
    """年度期末值资格：仅年末 period_end，annual_report 或年末 quarterly_report（非 express/中期/歧义/隔离）。

    - 只检查观测自身时可纳入年度指标；是否 available<=cutoff、certified 由调用方过滤。
    - ``pit_candidate_usable`` 已排除 ambiguous/quarantine/not usable/review 非候选；不放松。
    - 保留 observation_kind / first_disclosure_status / revision_kind 原值，不改写、不冒充 original。
    - 契约：C4 只认 certified=True；T1 候选兼容但隔离 mismatch-restatement/未验证 annual later；
      L 描述排除这些隔离版本（只保留 original/已验证修订/首次比较观测）。
    """
    if obs.observation_kind not in ANNUAL_PERIOD_OBSERVATION_KINDS:
        return False
    rd = as_date(obs.report_date)
    pe = as_date(obs.period_end) if obs.period_end is not None else rd
    if rd is None or pe is None:
        return False
    if (rd.month, rd.day) != (12, 31) or (pe.month, pe.day) != (12, 31):
        return False
    if allow_latest_only_derived:
        # Explicit L-only branch for the separate not_mapped derived ledger;
        # shape checks above still apply; L original-anchored 谓词同样过滤 derived 行
        # （000090 capex later_observed、001227 debt restatement 等不得进 L）。Never reachable from PIT reads.
        return bool(
            obs.source == LATEST_ONLY_DERIVED_SOURCE
            and obs.review_status == "not_mapped"
            and obs.observation_kind == "annual_report"
            and annual_l_latest_allowed(obs)
        )
    if not obs.pit_candidate_usable:
        return False
    if annual_policy == ANNUAL_FINANCIAL_POLICY_C4:
        # P0-5/P 契约：仅 certified=True 的 PIT 合格观测；certified=0 → 未知/不取。
        return bool(obs.certified)
    if annual_policy == ANNUAL_FINANCIAL_POLICY_L:
        # L：先过滤再选 latest；仅 original/first 观测（+ 既有 correction 兼容例外）。
        return bool(annual_l_latest_allowed(obs))
    reason = annual_quarantine_reason(obs, annual_policy=annual_policy)
    if not reason:
        return True
    if annual_policy == ANNUAL_FINANCIAL_POLICY_T1:
        # T1 兼容：later_observed 的年末季报比较版本仅在无 original/首次比较时作最后兜底
        # 并显式标注；annual later 版本与 mismatch-restatement 一律不进选择。
        return bool(
            reason == QUARANTINE_LATER_OBSERVED_VERSION
            and obs.observation_kind == "quarterly_report"
        )
    # L：任何隔离版本都不进入描述选择（显著告警另由 build_stock_metrics 输出）。
    return False


def annual_observation_source_class(
    obs: FinancialObservation,
    *,
    annual_policy: str | None = None,
) -> str:
    """来源类别：original_annual / later_comparative / revision（由原始 flag 派生，不修改 flag）。

    - original_confirmed 且非 revision_kind 的 annual_report 即 original_annual（含
      revision_kind=later_observed 的 101,835 条：系快报 order1 后年报 order2 的原始年报，
      旧实现误归 later_comparative；现归 original，避免它们只能靠兜底）。
    - C4 认证账本里的真重述按 rk/status 归 revision；T1/L 中被隔离的
      not_applicable_later_version×restatement 与 legacy first_observed_later_comparative
      不会进入选择，也不得被误当 revision 优先。
    - legacy first_observed_later_comparative×restatement（1998–2013，299,672 行）不是
      已验证修订，归 later_comparative（且被隔离，不覆盖 original）。
    """
    if annual_policy is None:
        annual_policy = ANNUAL_FINANCIAL_POLICY_T1
    kind = obs.observation_kind
    fds = str(obs.first_disclosure_status or "").strip().lower()
    rk = str(obs.revision_kind or "").strip().lower()
    if annual_policy == ANNUAL_FINANCIAL_POLICY_C4:
        if rk in _REVISION_KINDS or fds == "later_revision":
            return "revision"
        if kind == "annual_report" and fds == "original_confirmed":
            return "original_annual"
        return "later_comparative"
    if fds == "later_revision":
        return "revision"
    if fds == "original_confirmed" and rk in _REVISION_KINDS:
        return "revision"
    if kind == "annual_report" and fds == "original_confirmed":
        return "original_annual"
    return "later_comparative"


def _annual_source_meta(
    obs: FinancialObservation,
    *,
    annual_policy: str = ANNUAL_FINANCIAL_POLICY_T1,
) -> dict[str, Any]:
    pe = as_date(obs.period_end) if obs.period_end is not None else as_date(obs.report_date)
    qreason = annual_quarantine_reason(obs, annual_policy=annual_policy)
    return {
        "source_class": annual_observation_source_class(obs, annual_policy=annual_policy),
        "observation_kind": obs.observation_kind,
        "first_disclosure_status": obs.first_disclosure_status,
        "revision_kind": obs.revision_kind,
        "report_date": as_date(obs.report_date).isoformat() if obs.report_date else None,
        "period_end": pe.isoformat() if pe else None,
        "is_year_end_quarterly": bool(obs.observation_kind == "quarterly_report"),
        "available_at": obs.available_at.isoformat(),
        "version_key": obs.version_key,
        "version_order": int(obs.version_order),
        "source": obs.source,
        "usable_pit_candidate": bool(obs.usable_pit_candidate),
        "certified": bool(obs.certified),
        "cninfo_report_period_mismatch": obs.cninfo_report_period_mismatch,
        # 仅当 T1 把 later_observed 的年末季报当最后兜底被选中时非空（显式披露，不是认证）。
        "quarantine_proxy_reason": qreason,
        "unverified_later_version_fallback": bool(
            qreason == QUARANTINE_LATER_OBSERVED_VERSION and obs.observation_kind == "quarterly_report"
        ),
    }


def _pick_annual_field(
    rows: list[FinancialObservation],
    *,
    allow_latest: bool,
    annual_policy: str = ANNUAL_FINANCIAL_POLICY_T1,
) -> FinancialObservation:
    """同 (stock, period_end, field) 多条可用年度期末观测的选择规则。

    - L/allow_latest：按 (available_at, version_order, version_key) 取最新；rows 已由
      annual_period_eligible 剔除 mismatch-restatement / 未验证 later versions。
    - P/as-of：
      1) C4：仅 certified；cutoff 可知的年度报表修订/重述优先 → 原始年报 → 其他认证比较值；
         T1 候选兼容：经隔离后的 revision（later_revision / original_confirmed×correction 等）
         → original_annual（含 original_confirmed×later_observed 的 101,835 条）→ 首次比较
         （first-observed，含年末季报同日/后续首次比较）；
         later_observed 的年末季报仅在无更优来源时作最后兜底并标 unverified_later_version_fallback；
      2) 否则取 cutoff 可知的最新后续比较/年末季报值（兜底；不覆盖原始年报）。
    """
    def latest(rs: list[FinancialObservation]) -> FinancialObservation:
        return max(rs, key=lambda o: o.rank_key())
    if allow_latest:
        return latest(rows)
    annual_revisions = [
        o for o in rows
        if annual_observation_source_class(o, annual_policy=annual_policy) == "revision"
        and o.observation_kind == "annual_report"
    ]
    if annual_revisions:
        return latest(annual_revisions)
    originals = [
        o for o in rows
        if annual_observation_source_class(o, annual_policy=annual_policy) == "original_annual"
    ]
    if originals:
        return latest(originals)
    if annual_policy == ANNUAL_FINANCIAL_POLICY_T1:
        first_comparatives = [
            o for o in rows
            if annual_quarantine_reason(o, annual_policy=annual_policy)
            != QUARANTINE_LATER_OBSERVED_VERSION
        ]
        if first_comparatives:
            return latest(first_comparatives)
    return latest(rows)


def annual_period_financial_at(
    data: BacktestData,
    stock_code: str,
    report_date: dt.date,
    cutoff: dt.datetime | None,
    *,
    fields: tuple[str, ...] | list[str] | None = None,
    certified_only: bool = True,
    allow_latest: bool = False,
    annual_policy: str | None = None,
    with_quarantine: bool = False,
) -> tuple[dict[str, FinancialObservation], dict[str, dict[str, Any]]]:
    """年度期末 PIT 读取（唯一选择实现；build_stock_metrics 与面板估值共用）。

    返回 ``(field→obs, field→provenance)``。只纳入 ``annual_period_eligible`` 观测；cutoff 可知；
    ``certified_only`` 仅为旧签名兼容保留（不能区分既有 T1 与新 P 契约）；新契约用
    ``annual_policy`` 或 data 的 ``financial_certification_pact`` 标记：
    ``c4_certified_pact`` 只读 certified=True；``t1_candidate_compat``（默认）保留候选但隔离
    mismatch-restatement/未验证 later 版本；``allow_latest=True`` 为 L 描述并排除隔离版本。
    先按字段分组再用 ``_pick_annual_field``。``with_quarantine=True`` 时额外返回被隔离的
    版本行（保留待 C4 恢复；仅审计用，不参与选择）。
    """
    if cutoff is None and not allow_latest:
        raise FutureDataError("annual_period_financial_at needs cutoff; latest values require allow_latest=True")
    policy = resolve_annual_financial_policy(data, annual_policy, allow_latest=allow_latest)
    rd = as_date(report_date)
    wanted = set(fields) if fields is not None else None
    cutoff_dt = None if cutoff is None else as_datetime(cutoff)
    rows: list[FinancialObservation] = []
    quarantined: list[dict[str, Any]] = []
    source_rows = list(data.financial_observations(stock_code, rd))
    if allow_latest:
        # L latest-restated descriptive only: merge the separate non-PIT
        # not_mapped derived ledger (never included in PIT snapshot/reads).
        source_rows = source_rows + list(data.latest_only_derived_observations(stock_code, rd))
    for obs in source_rows:
        if wanted is not None and obs.field_name not in wanted:
            continue
        if cutoff_dt is not None and obs.available_at > cutoff_dt:
            continue
        shape_ok = (
            obs.observation_kind in ANNUAL_PERIOD_OBSERVATION_KINDS and _is_year_end_report(obs)
        )
        qreason = (
            annual_quarantine_reason(obs, annual_policy=policy)
            if shape_ok and policy != ANNUAL_FINANCIAL_POLICY_C4 else ""
        )
        if qreason and with_quarantine and not (
                policy == ANNUAL_FINANCIAL_POLICY_T1
                and qreason == QUARANTINE_LATER_OBSERVED_VERSION
                and obs.observation_kind == "quarterly_report"
        ):
            # T1 中 later_observed 年末季报可作最后兜底，不记为隔离；被选中时 provenance 标警。
            quarantined.append({
                "field_name": obs.field_name,
                "value": obs.value,
                "available_at": obs.available_at.isoformat(),
                "announcement_id": obs.announcement_id,
                "observation_kind": obs.observation_kind,
                "first_disclosure_status": obs.first_disclosure_status,
                "revision_kind": obs.revision_kind,
                "revision_reason": qreason,
                "usable_pit_candidate": bool(obs.usable_pit_candidate),
                "certified": bool(obs.certified),
            })
        if not annual_period_eligible(
            obs,
            allow_latest_only_derived=(
                allow_latest and obs.source == LATEST_ONLY_DERIVED_SOURCE
            ),
            annual_policy=policy,
        ):
            continue
        rows.append(obs)
    grouped: dict[str, list[FinancialObservation]] = {}
    for obs in rows:
        grouped.setdefault(obs.field_name, []).append(obs)
    selected: dict[str, FinancialObservation] = {}
    provenance: dict[str, dict[str, Any]] = {}
    for field_name, group in grouped.items():
        pick = _pick_annual_field(group, allow_latest=allow_latest, annual_policy=policy)
        selected[field_name] = pick
        provenance[field_name] = _annual_source_meta(pick, annual_policy=policy)
    if with_quarantine:
        return selected, provenance, quarantined  # type: ignore[return-value]
    return selected, provenance


def compute_year_metrics(obs: dict[str, Any], prev_obs: dict[str, Any] | None) -> YearMetrics:
    """由同一年报观测与上一年报观测计算年度指标；缺失只置 None + 原因，不补 0。"""
    year = as_datetime(next(iter(obs.values())).available_at).year if obs else 0
    # year 由调用方覆盖；此处返回占位、由 build_stock_metrics 设正确年份。
    metrics: dict[str, float | None] = {name: None for name in METRIC_NAMES}
    reasons: dict[str, str] = {}
    rev = _revenue(obs)
    op = _operating_profit(obs)
    tp = _total_profit(obs)
    tax = _income_tax(obs)
    np_ = _net_profit(obs)
    pnp = _parent_net_profit(obs)
    eq = _total_equity(obs)
    peq = _parent_equity(obs)
    ta = _total_assets(obs)
    tl = _total_liabilities(obs)
    debt = _debt(obs)
    ic_end = invested_capital(obs)
    ocf = _ocf(obs)
    capex = _capex(obs)
    prev = prev_obs or {}
    prev_ic = invested_capital(prev) if prev else None
    prev_peq = _parent_equity(prev) if prev else None
    prev_rev = _revenue(prev) if prev else None
    prev_np = _net_profit(prev) if prev else None

    metrics.update(
        revenue=rev, parent_net_profit=pnp, net_profit=np_, operating_profit=op,
        total_profit=tp, income_tax=tax, total_equity=eq, total_equity_parent=peq,
        total_assets=ta, total_liabilities=tl, invested_capital_end=ic_end,
        debt=debt, ocf=ocf, capex=capex,
    )
    if ic_end is not None:
        metrics["invested_capital_avg"] = (
            (ic_end + prev_ic) / 2.0 if prev_ic is not None else None
        )
        if prev_ic is None:
            reasons["invested_capital_avg"] = "missing_prior_capital"
    # ROIC（营业利润口径；不是 NOPAT）：营业利润 / 平均投入资本
    avg_ic = metrics["invested_capital_avg"]
    if op is not None and avg_ic is not None:
        if avg_ic > 0:
            metrics["roic_operating"] = op / avg_ic
        else:
            reasons["roic_operating"] = "nonpositive_invested_capital"
    else:
        reasons["roic_operating"] = (
            "missing_operating_profit" if op is None else "missing_prior_capital"
        )
    # NOPAT ROIC：EBIT 取营业利润，乘 (1 - 有效税率)；税率无效时不冒充
    rate, rate_reason = effective_tax_rate(obs)
    metrics["effective_tax_rate"] = rate
    if rate is None:
        reasons["roic_nopat"] = rate_reason or "tax_rate_unavailable_or_invalid"
    elif op is None:
        reasons["roic_nopat"] = "missing_operating_profit"
    elif avg_ic is None:
        reasons["roic_nopat"] = "missing_prior_capital"
    elif avg_ic <= 0:
        reasons["roic_nopat"] = "nonpositive_invested_capital"
    else:
        metrics["roic_nopat"] = op * (1.0 - rate) / avg_ic
    # ROE（归母净利润/平均归母权益）
    if pnp is not None and peq is not None and prev_peq is not None:
        avg_eq = (peq + prev_peq) / 2.0
        if avg_eq > 0:
            metrics["roe"] = pnp / avg_eq
        else:
            reasons["roe"] = "nonpositive_equity"
    else:
        missing = []
        if pnp is None:
            missing.append("missing_parent_net_profit")
        if peq is None or prev_peq is None:
            missing.append("missing_prior_equity")
        reasons["roe"] = ";".join(missing) or "insufficient_equity"
    # 增长率：仅上年基数 >0 时计算
    if rev is not None and prev_rev is not None:
        if prev_rev > 0:
            metrics["revenue_growth"] = rev / prev_rev - 1.0
        else:
            reasons["revenue_growth"] = "nonpositive_prior_revenue"
    else:
        reasons["revenue_growth"] = "missing_revenue" if rev is None else "missing_prior_revenue"
    if np_ is not None and prev_np is not None:
        if prev_np > 0:
            metrics["net_profit_growth"] = np_ / prev_np - 1.0
        else:
            reasons["net_profit_growth"] = "nonpositive_prior_profit"
    else:
        reasons["net_profit_growth"] = "missing_net_profit" if np_ is None else "missing_prior_profit"
    # 比率类四问：分母 <=0 / 缺失均标原因，不截断、不置 0
    if tl is not None and ta is not None and ta > 0:
        metrics["debt_ratio"] = tl / ta
    else:
        reasons["debt_ratio"] = "invalid_assets_denominator"
    if ocf is not None and capex is not None:
        metrics["fcf"] = ocf - capex
    else:
        reasons["fcf"] = "missing_ocf_or_capex"
    if ocf is not None and np_ is not None:
        if np_ > 0:
            metrics["ocf_to_net_profit"] = ocf / np_
        else:
            reasons["ocf_to_net_profit"] = "INVALID_DENOMINATOR"
    else:
        reasons["ocf_to_net_profit"] = "missing_ocf_or_net_profit"
    if ocf is not None and capex is not None:
        if ocf > 0:
            metrics["capex_to_ocf"] = capex / ocf
        else:
            reasons["capex_to_ocf"] = "INVALID_DENOMINATOR"
    else:
        reasons["capex_to_ocf"] = "missing_ocf_or_capex"
    if np_ is not None and rev is not None:
        if rev > 0:
            metrics["net_margin"] = np_ / rev
        else:
            reasons["net_margin"] = "nonpositive_revenue"
    else:
        reasons["net_margin"] = "missing_net_profit_or_revenue"
    return YearMetrics(year=year, available=bool(obs), metrics=metrics, null_reasons=reasons)


def build_stock_metrics(
    data: BacktestData,
    stock_code: str,
    cutoff: dt.datetime | None,
    *,
    target_year: int,
    lookback_years: int = 5,
    certified_only: bool = True,
    allow_latest: bool = False,
    annual_policy: str | None = None,
) -> dict[str, Any]:
    """读取 [target_year-lookback .. target_year] 年报并计算逐年/最新指标（PIT）。"""
    if cutoff is None and not allow_latest:
        raise FutureDataError("build_stock_metrics needs cutoff; latest values require allow_latest=True")
    policy = resolve_annual_financial_policy(data, annual_policy, allow_latest=allow_latest)
    start_year = target_year - lookback_years
    years: dict[str, YearMetrics] = {}
    annual_obs: dict[int, dict[str, Any]] = {}
    annual_sources: dict[int, dict[str, dict[str, Any]]] = {}
    annual_quarantine: dict[int, list[dict[str, Any]]] = {}
    for y in range(start_year, target_year + 1):
        obs, prov, quarantined = annual_period_financial_at(  # type: ignore[misc]
            data,
            stock_code,
            dt.date(y, 12, 31),
            cutoff,
            fields=STOCK_FIELDS,
            certified_only=certified_only,
            allow_latest=allow_latest,
            annual_policy=policy,
            with_quarantine=True,
        )
        if quarantined:
            annual_quarantine[y] = quarantined
        # 只有至少一个核心字段才算该年年度期末观测“存在/可用”；全空不等于 0
        core = any(
            obs.get(f) is not None
            for f in ("revenue", "total_operating_revenue", "operating_profit", "total_assets", "total_equity")
        )
        annual_obs[y] = obs if core else {}
        annual_sources[y] = prov if core else {}
    latest_only_derived_inputs: dict[str, list[str]] = {}
    for y in range(start_year, target_year + 1):
        fs = sorted(
            f for f, meta in annual_sources.get(y, {}).items()
            if meta.get("source") == LATEST_ONLY_DERIVED_SOURCE
        )
        if fs:
            latest_only_derived_inputs[str(y)] = fs
    for y in range(start_year, target_year + 1):
        obs = annual_obs.get(y) or {}
        prev = annual_obs.get(y - 1) or {}
        if not obs:
            ym = YearMetrics(year=y, available=False, metrics={n: None for n in METRIC_NAMES},
                             null_reasons={n: "missing_annual_period_observation" for n in METRIC_NAMES})
        else:
            ym = compute_year_metrics(obs, prev if prev else None)
            ym.year = y
        years[str(y)] = ym
    # Opt-in derived supplement: only target years with explicit rows in the
    # loaded staging; fills ONLY metrics still missing after Alpha selection.
    supplement_used: dict[str, list[str]] = {}
    # Contract: fill ONLY the target year.  Lookback-year metrics stay exactly
    # as Alpha computes them; supplement rows for other years are ignored here.
    for y in (target_year,):
        ym = years[str(y)]
        rows = data.annual_metric_supplement_for(stock_code, y, cutoff)
        if policy == ANNUAL_FINANCIAL_POLICY_C4:
            # C4 认证契约只读 certified 原值；Baostock 派生补充不是 C4 证据，不得填补。
            continue
        if not rows:
            continue
        rec = rows[-1]  # all rows are <= cutoff; latest original publication
        used: list[str] = []
        for metric in SUPPLEMENT_METRIC_KEYS:
            val = rec.get(metric)
            if ym.metrics.get(metric) is not None:
                continue  # never overwrite Alpha-derived metric
            try:
                num = float(val) if val is not None else None
            except (TypeError, ValueError):
                num = None
            if num is None or not math.isfinite(num):
                continue
            ym.metrics[metric] = num
            ym.null_reasons.pop(metric, None)
            ym.available = True
            annual_sources.setdefault(y, {})[metric] = {
                "source_class": "baostock_original_derived",
                "observation_kind": "baostock_annual_derived",
                "first_disclosure_status": "original_baostock_annual",
                "revision_kind": "derived_from_original_report",
                "report_date": f"{y:04d}-12-31",
                "period_end": f"{y:04d}-12-31",
                "available_at": str(rec.get("available_at") or ""),
                "pub_date": rec.get("pub_date"),
                "version_key": f"baostock:{stock_code}:{y}:{metric}",
                "version_order": 0,
                "derivation_version": rec.get("derivation_version"),
                "source": rec.get("source") or "baostock_original_derived_v1",
                "parent_np_est": rec.get("parent_np_est"),
                "ocf_est": rec.get("ocf_est"),
                "revenue_est": rec.get("revenue_est"),
            }
            used.append(metric)
        if used:
            supplement_used[str(y)] = sorted(used)
            years[str(y)] = ym
    target = years[str(target_year)]
    available_years = [
        y for y in range(start_year, target_year + 1)
        if annual_obs.get(y) or str(y) in supplement_used
    ]
    target_sources = annual_sources.get(target_year, {})
    target_source_counts: dict[str, int] = {}
    for meta in target_sources.values():
        cls = str(meta.get("source_class") or "unknown")
        target_source_counts[cls] = target_source_counts.get(cls, 0) + 1
    # ── fail-safe 审计输出（不改变既有 T1 选中逻辑之外的合法性；只披露隔离/兜底/契约）──
    quarantine_summary: dict[str, dict[str, Any]] = {}
    quarantine_total = 0
    for y, qrows in annual_quarantine.items():
        reasons: dict[str, int] = {}
        for q in qrows:
            r = str(q.get("revision_reason") or "unknown")
            reasons[r] = reasons.get(r, 0) + 1
        quarantine_total += len(qrows)
        quarantine_summary[str(y)] = {
            "rows": len(qrows),
            "by_reason": dict(sorted(reasons.items())),
            "fields": sorted({str(q.get("field_name")) for q in qrows}),
            "sample": qrows[:3],
            "note": "quarantined (preserved, not selected); true restatement 600518 must be restored via C4 certified ledger",
        }
    fallback_fields: list[str] = []
    certified_fields = 0
    for y in range(start_year, target_year + 1):
        for f, meta in (annual_sources.get(y) or {}).items():
            if meta.get("unverified_later_version_fallback"):
                fallback_fields.append(f"{y}:{f}")
            if meta.get("certified"):
                certified_fields += 1
    policy_warnings: list[str] = []
    if policy == ANNUAL_FINANCIAL_POLICY_C4:
        if not any(annual_obs.values()):
            policy_warnings.append(
                "c4_certified_pact_blocked:no_certified_financial_observations"
            )
    else:
        policy_warnings.append(
            f"{policy}:not_pit_certified (T1 candidate compat; certified=0 does not mean P certified)"
        )
    if quarantine_total:
        policy_warnings.append(
            f"annual_versions_quarantined:{quarantine_total}:unverified_restatement_or_later_version"
        )
        policy_warnings.append(
            f"annual_restatement_quarantined:{quarantine_total}:pending_c3_official_review"
        )
    if fallback_fields:
        policy_warnings.append(
            f"later_observed_version_fallback_used:{len(fallback_fields)}:not_certified"
        )
    if policy == ANNUAL_FINANCIAL_POLICY_L and quarantine_total:
        policy_warnings.append(f"latest_restated_quarantined:{quarantine_total}")
        policy_warnings.append(
            f"l_descriptive_excluded_unverified_versions:{quarantine_total}"
        )
    return {
        "stock_code": stock_code,
        "target_year": target_year,
        "lookback_years": lookback_years,
        "available_years": available_years,
        "years": {k: v.to_dict() for k, v in years.items()},
        "metrics": dict(target.metrics),
        "null_reasons": dict(target.null_reasons),
        "target_year_available": target.available,
        "annual_obs": annual_obs,  # 内部使用（panel 的集中度/ROE 可直接取原始值）
        "annual_metric_value_policy": ANNUAL_METRIC_VALUE_POLICY,
        "annual_period_eligible": True,
        "annual_metric_value_source": {
            str(y): annual_sources.get(y, {}) for y in range(start_year, target_year + 1)
        },
        "annual_metric_value_source_classes": {
            str(y): {f: m["source_class"] for f, m in annual_sources.get(y, {}).items()}
            for y in range(start_year, target_year + 1)
        },
        "target_year_source_counts": dict(sorted(target_source_counts.items())),
        "annual_financial_policy": policy,
        "annual_financial_warnings": policy_warnings,
        "annual_version_quarantine": quarantine_summary,
        "annual_version_quarantine_total": quarantine_total,
        "annual_unverified_later_fallback_fields": fallback_fields,
        "annual_certified_fields_used": certified_fields,
        "supplement_metrics_used": supplement_used,
        "annual_metric_supplement_policy": (
            "baostock_original_derived_v1" if supplement_used else None
        ),
        "latest_only_derived_inputs": latest_only_derived_inputs,
        "latest_only_derived_policy": (
            "L latest-restated descriptive only; not_mapped derived inputs; NOT PIT; NOT backtest eligible"
            if latest_only_derived_inputs else None
        ),
    }


# ── 公司行动统一政策（total_return 同源；组合/事件研究共用）────────────
def is_ignorable_decline_rights_price(flags: Any, rights_policy: str) -> bool:
    """decline（不认购）不依赖配股价：仅 rights_price_missing 不改变收益，可忽略。"""
    # Must be exactly the known ignorable flag; empty flags with partial=True
    # (e.g. event applied on a suspended bar) must never be treated as ignorable.
    return rights_policy == "decline" and set(flags or ()) == {"rights_price_missing"}


def corporate_action_policy(
    event: CorporateActionEvent,
    *,
    rights_policy: str = "decline",
    share_event_policy: str = "verified_only",
    conflict_policy: str = "prefer_dividends",
) -> dict[str, Any]:
    """用 ``total_return.event_return_factor`` 对单事件做统一分类（不重复实现口径）。

    返回：``apply``（是否可入账）、``partial``、``unresolved``、``flags``、有效
    ``cash/bonus/transfer/rights_ratio/rights_price/exercised`` 与 ``reason``。
    - partial/unresolved → apply=False（组合跳过整条事件；不静默入 NAV）。
    - decline + 仅 rights_price_missing → 可 apply（与 interval_total_return 一致）。
    - quarantined → apply=False。
    """
    row = event.ledger_row()
    factor = event_return_factor(
        row,
        1.0,
        1.0,
        subscription="lapse" if rights_policy == "decline" else "exercise",
        share_event_policy=share_event_policy,
        conflict_policy=conflict_policy,
    )
    flags = tuple(sorted(set(factor.flags)))
    ignorable = bool(factor.partial) and is_ignorable_decline_rights_price(flags, rights_policy) and not factor.unresolved
    partial = bool(factor.partial) and not ignorable and not factor.unresolved
    unresolved = bool(factor.unresolved)
    apply = (not unresolved) and (not partial) and factor.factor is not None and str(event.status) != "quarantined"
    reason: str | None = None
    if str(event.status) == "quarantined":
        reason = "event_quarantined"
    elif unresolved:
        reason = "action_unresolved"
    elif partial:
        reason = "action_partial_or_conflicting"
    return {
        "apply": bool(apply),
        "partial": bool(partial),
        "unresolved": bool(unresolved),
        "ignorable_decline_rights_price": bool(ignorable),
        "flags": flags,
        "reason": reason,
        "status": str(event.status),
        "cash": float(factor.cash),
        "bonus": float(factor.bonus),
        "transfer": float(factor.transfer),
        "rights_ratio": float(factor.rights_ratio),
        "rights_price": float(factor.rights_price),
        "has_rights": bool(event.rights_ratio is not None and event.rights_ratio > 0),
        "event_rights_ratio": float(event.rights_ratio or 0.0),
        "exercised": bool(factor.exercised),
        "excluded_share_units": float(factor.excluded_share_units),
    }


# ── 区间总回报（open→close，含公司行动；调用 total_return）─────────────
def interval_total_return(
    data: BacktestData,
    stock_code: str,
    entry_date: dt.date,
    exit_date: dt.date,
    *,
    rights_policy: str = "decline",
    share_event_policy: str = "verified_only",
    conflict_policy: str = "prefer_dividends",
    unresolved_policy: str = "stop",
    suspension_action_policy: str = "fail_closed",
    bridge_suspended_day_events: bool = False,
) -> dict[str, Any]:
    """从 entry_date 开盘到 exit_date 收盘的区间总回报（含公司行动、退市结算）。

    约定：
    - 只在 (entry, exit] 应用公司行动：entry 日开盘买入者不享有 entry 日除权事件；
      持有到 exit 日收盘者享有 exit 日除权事件。
    - 除权日收盘价由原始价提供；收益 = (期末财富/期初开盘价) - 1。
    - 退市：若 delisting_date<=exit 或尾部缺价且有 terminal；terminal 未核实→UNPROVABLE；
      已核实→用 realized_nav。不退市但尾部缺价（非退市）→UNPROVABLE(price_tail_missing)。
    - total_return 报 partial（未分类送转/冲突等）→ UNPROVABLE(action_events_partial)，不静默采用。
    """
    if rights_policy not in ("decline", "subscribe"):
        raise BacktestError(f"unknown rights_policy: {rights_policy!r}")
    if suspension_action_policy not in ("fail_closed", "bridge_to_next_tradable_bar"):
        raise BacktestError(
            f"unknown suspension_action_policy: {suspension_action_policy!r}"
        )
    subscription = "lapse" if rights_policy == "decline" else "exercise"
    code = str(stock_code)
    sec = data.security(code)
    bars = data.price_bars(code, start=entry_date, end=exit_date)
    if not bars:
        return {
            "status": "UNPROVABLE", "reason": "missing_entry_bar",
            "stock_code": code, "entry_date": entry_date.isoformat(),
            "exit_date": exit_date.isoformat(), "gross_return": None,
            "formula_version": RETURN_FORMULA_VERSION,
        }
    entry_bar = bars[0]
    if entry_bar.trade_date != entry_date:
        return {
            "status": "UNPROVABLE", "reason": "missing_entry_bar",
            "stock_code": code, "entry_date": entry_date.isoformat(),
            "exit_date": exit_date.isoformat(), "gross_return": None,
            "formula_version": RETURN_FORMULA_VERSION,
        }
    last_bar = bars[-1]
    delisting_date = sec.delisting_date if sec is not None else None
    terminal = data.terminal(code)
    # delisted DURING the holding period only if the actual delisting date is
    # at/before exit.  A terminal record for a stock that is delisted YEARS
    # after exit (e.g. 000046 out_date 2024-02-07, exit 2018-02-23) must not
    # turn a suspension at exit into a delist settlement: that is a missing
    # exit price (price_tail_missing), eligible for the opt-in exit deferral.
    # If the delisting date is unknown but a terminal exists and the tail is
    # missing, stay conservative and treat it as delisted (fail-closed).
    delisted_during = bool(
        (delisting_date is not None and delisting_date <= exit_date)
        or (
            last_bar.trade_date < exit_date
            and terminal is not None
            and delisting_date is None
        )
    )
    tail_missing = last_bar.trade_date < exit_date
    if tail_missing and not delisted_during:
        return {
            "status": "UNPROVABLE", "reason": "price_tail_missing",
            "stock_code": code, "entry_date": entry_date.isoformat(),
            "exit_date": exit_date.isoformat(), "last_bar_date": last_bar.trade_date.isoformat(),
            "gross_return": None, "delisted_during_hold": False,
            "formula_version": RETURN_FORMULA_VERSION,
        }
    # 事件：严格在 (entry, exit] 内
    events = [
        ev for ev in data.corporate_actions(code)
        if entry_date < ev.event_date <= exit_date
    ]
    # 公告日晚于除权日：事件在除权时不可知 → 不得使用（判 UNPROVABLE，不静默按 ex-date 入账）
    late_ann = [
        ev for ev in events
        if ev.announcement_date is not None and ev.announcement_date > ev.event_date
    ]
    if late_ann:
        return {
            "status": "UNPROVABLE",
            "reason": "announcement_after_event",
            "stock_code": code,
            "entry_date": entry_date.isoformat(),
            "exit_date": exit_date.isoformat(),
            "gross_return": None,
            "delisted_during_hold": delisted_during,
            "late_announcement_events": [
                {"event_date": ev.event_date.isoformat(), "announcement_date": ev.announcement_date.isoformat()}
                for ev in late_ann
            ],
            "formula_version": RETURN_FORMULA_VERSION,
        }
    # Optional opt-in bridge: a COMPLETE event whose ex-date has no price bar
    # (typically suspended over the ex-date) is applied on the next TRADABLE
    # bar, using the prior bar close and that resumption close with the same
    # event factor.  This is fail-closed: no next tradable bar in the window,
    # multiple events mapping to one bar, or an existing event on the target
    # bar all leave the original events unresolved; announcements/late checks
    # use the original ex-date.
    bridge_enabled = suspension_action_policy == "bridge_to_next_tradable_bar"
    bridged_events: list[dict[str, Any]] = []
    bridge_targets: dict[int, dt.date] = {}
    bridged_orig_dates: set[dt.date] = set()
    if bridge_enabled:
        bar_dates = {b.trade_date for b in bars}
        bar_by_date = {b.trade_date: b for b in bars}
        original_event_dates = {ev.event_date for ev in events}
        # Contract: ONLY fully verified ("complete") cash/bonus/transfer events
        # (no rights issue) may be bridged.  Provisional/quarantined/unresolved
        # events and rights events stay fail-closed at their original ex-date
        # even if a later tradable bar exists.  (All 150 bridges in the current
        # real run were confirmed halt dates and had rights_ratio=None.)
        pending = [
            ev for ev in events
            if (
                ev.event_date not in bar_dates
                or (
                    bridge_suspended_day_events
                    and ev.event_date in bar_by_date
                    and not bar_by_date[ev.event_date].tradable
                )
            )
            and str(ev.status or "").strip().lower() == "complete"
            and (ev.rights_ratio is None or float(ev.rights_ratio) == 0.0)
        ]
        target_map: dict[dt.date, list[Any]] = {}
        for ev in pending:
            target = next(
                (b.trade_date for b in bars if b.trade_date > ev.event_date and b.tradable),
                None,
            )
            if target is None:
                continue
            target_map.setdefault(target, []).append(ev)
        for target, group in target_map.items():
            if len(group) != 1 or target in original_event_dates:
                continue
            ev = group[0]
            bridged_orig_dates.add(ev.event_date)
            bridge_targets[id(ev)] = target
            bridged_events.append({
                "original_event_date": ev.event_date.isoformat(),
                "applied_on_bar_date": target.isoformat(),
                "cash_per_share": ev.cash_per_share,
                "bonus_per_share": ev.bonus_per_share,
                "transfer_per_share": ev.transfer_per_share,
                "share_event_class": ev.share_event_class,
                "status": ev.status,
                "bridged_from": (
                    "suspended_bar"
                    if ev.event_date in bar_by_date and not bar_by_date[ev.event_date].tradable
                    else "missing_bar"
                ),
                "reason": "complete_event_ex_date_without_price_bar_bridged_to_next_tradable_bar",
            })
    ledger: list[dict[str, Any]] = []
    for ev in events:
        row = ev.ledger_row()
        if id(ev) in bridge_targets:
            row["event_date"] = bridge_targets[id(ev)]
        ledger.append(row)
    raw_prices = [b.raw_return_row() for b in bars]
    total_res = compute_total_return_series(
        raw_prices,
        ledger,
        stock_code=code,
        subscription=subscription,
        share_event_policy=share_event_policy,
        conflict_policy=conflict_policy,
        unresolved_policy=unresolved_policy,
        terminal=terminal.terminal_row() if (delisted_during and terminal is not None) else None,
    )
    close_entry = entry_bar.close
    open_entry = entry_bar.open
    base = close_entry / open_entry
    common = {
        "stock_code": code,
        "entry_date": entry_date.isoformat(),
        "exit_date": exit_date.isoformat(),
        "entry_price": open_entry,
        "last_close": close_entry,
        "bars": len(bars),
        "events_in_window": len(events),
        "events_applied": int(total_res.frame["event_applied"].sum()) if len(total_res.frame) else 0,
        "completion_status": total_res.completion_status,
        "partial": bool(total_res.partial),
        "flags": list(total_res.flags),
        "rights_policy": rights_policy,
        "suspension_action_policy": suspension_action_policy,
        "bridge_suspended_day_events": bool(bridge_suspended_day_events),
        "corporate_action_bridges": bridged_events,
        "formula_version": RETURN_FORMULA_VERSION,
    }
    if total_res.unresolved_events or total_res.skipped_events:
        return {
            **common,
            "status": "UNPROVABLE",
            "reason": "action_events_unresolved_or_skipped",
            "gross_return": None,
            "delisted_during_hold": delisted_during,
            "unresolved_events": total_res.unresolved_events,
            "skipped_events": total_res.skipped_events,
        }
    partial_ok = False
    if total_res.partial:
        # decline 政策下不认购、不依赖配股价：仅 rights_price_missing 不改变收益，
        # 可按 lapse 因子正常计算（其余 partial 原因仍 fail-closed）。
        ignorable_decline_flag = is_ignorable_decline_rights_price(total_res.flags, rights_policy) and not total_res.unresolved_events
        if not ignorable_decline_flag:
            return {
                **common,
                "status": "UNPROVABLE",
                "reason": "action_events_partial",
                "gross_return": None,
                "delisted_during_hold": delisted_during,
                "excluded_events": total_res.excluded_events,
                "provisional_events": total_res.provisional_events,
            }
        partial_ok = True
    if delisted_during:
        if total_res.settled and total_res.total_return is not None and total_res.realized_nav is not None:
            gross = total_res.realized_nav * base - 1.0
            return {
                **common,
                "status": "PROVABLE",
                "gross_return": gross,
                "delisted_during_hold": True,
                "settled": True,
                "exit_price": last_bar.close,
                "terminal": total_res.terminal,
                "mark_return": (total_res.mark_nav * base - 1.0) if total_res.mark_nav is not None else None,
                "realized_nav_from_open": total_res.realized_nav * base,
                "action_coverage": "complete",
            }
        return {
            **common,
            "status": "UNPROVABLE",
            "reason": "delist_settlement_missing",
            "gross_return": None,
            "delisted_during_hold": True,
            "settled": False,
            "mark_return": (total_res.mark_nav * base - 1.0) if total_res.mark_nav is not None else None,
            "terminal": total_res.terminal,
            "action_coverage": "unsettled",
        }
    # 未退市：期末按 exit 日原始收盘价盯市；mark_nav 相对 entry 日收盘，换算到开盘
    if total_res.mark_nav is None or (total_res.completion_status != "complete" and not partial_ok):
        return {
            **common,
            "status": "UNPROVABLE",
            "reason": "total_return_incomplete",
            "gross_return": None,
            "delisted_during_hold": False,
        }
    gross = total_res.mark_nav * base - 1.0
    return {
        **common,
        "status": "PROVABLE",
        "gross_return": gross,
        "delisted_during_hold": False,
        "settled": False,
        "exit_price": last_bar.close,
        "mark_return": gross,
        "action_coverage": "complete" if not partial_ok else "partial_decline_rights_price_not_required",
        "policy_notes": (["rights_price_missing_ignored_under_decline"] if partial_ok else []),
    }
