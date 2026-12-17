"""从 ``announcement_registry`` 推导定期报告「首次公告日」并回填 ``financial_report_dates``。

背景（2026-12-17）
------------------
``financial_report_dates`` 现有 369,648 行（``csmar`` 年报 + ``eastmoney_f10`` 全期）
只到 ``2026-06-30``；三张主表已有 **5,580** 只 2026-09-30 报告，但该报告期在
``financial_report_dates`` 里 **0 行**，于是 ``point_in_time.latest_visible_period``
在 2026-11 之后仍退回 2026-06-30（时点可见性直接漏掉最新一季）。

``announcement_registry``（SQLite，CNINFO 公告台账）已有 2026Q3 的定期报告公告；
本模块把「同一股票、同一报告期、正期报告正文」的公告按 **北京时间自然日** 归日，
取最早一条作为 ``announce_date``，生成可幂等写入的 ``(stock_code, report_date,
announce_date, source)`` 行。**不修改** update / flow / schema，也不修改已有
``csmar`` / ``eastmoney_f10`` 行。

口径（写死，不得混用）
----------------------
1. **只认正期定期报告公告**：标题必须含对应报告期的报告短语（Q3 = 第三季度报告 /
   三季度报告 / 三季报；H1 = 半年度报告 / 中期报告；Q1 = 第一季度报告 / 一季度报告；
   年报 = 年度报告），并排除摘要、更正、修订、英文版、H股/港股/境外/同步披露、
   业绩预告/业绩说明、预约/预计、取消、补充、提示、更新后/更新版等。
   - 2026Q3 三季报摘要不存在于候选里：registry 中「摘要」共 39 条、无一是 Q3 三季报；
     规则仍排除「摘要」以防未来。
   - 「港股公告」不能简化成「港股」子串——「空港股份」「日照港股份有限公司」等
     合法标题里就含「港股」；必须用「港股公告」等精确排除词。
2. **公告日按北京时间归日**：``announcement_time`` 是 UTC（CNINFO 原始
   ``announcementTime``，经 ``datetime.fromtimestamp(ms/1000, tz=UTC)``）；
   2026Q3 最终合格的 **5,585 条**候选全部是 ``16:00:00+00:00`` → 北京 **次日 00:00**
   （5,647 条报告标题行中仅 3 条「更正后」公告不是 16:00，已被标题规则排除）。
   若直接取 UTC 日期，**全部候选会早一天**；本模块用 ``CN_TZ`` 换算后取 date。
3. **不用预计披露日 / 抓取时间**：``announced = beijing(announcement_time)``，
   不是 ``fetched_at``、不是预约披露日、不是公告里的预计日期。
4. **「最早」= 同股票同报告期全部合格候选的最早北京时间日期**。多个候选同日 →
   视为重复披露，取确定的一条（announcement_id 最小）；多个**不同**日期 → 标
   ``ambiguous``，**不自动回填**（宁可缺，不猜）。
5. **排除别家公司报告**：标题带法律实体后缀（股份有限公司/有限责任公司/有限公司/
   股份公司）但找不到本公司 ``company_profile.org_name`` 的候选，判为「别家公司
   的报告」。实例：中国平安（601318）名下会有「中国平安：平安银行股份有限公司
   2026年第三季度报告」，其公告时间 2026-10-23 16:00 UTC → 北京 10-24 早于
   中国平安自己的 2026-10-29；必须剔除，否则取 earliest 就错一天。
6. **只回填目标股票池**：默认是 ``report_date`` 三张主表 (income/balance/cash)
   齐全的股票（2026-09-30 = 5,580 只）。2026Q3 另有 6 只 B 股有 Q3 公告但不在
   三表池 → 不写（会列在 ``outside_universe``）。缺候选的股票 **不补**（见
   ``missing``；2026Q3 是 5 只 10-29 之后上市的新股）。
7. **写入幂等**：主键 ``(stock_code, report_date, source)``；新增独立
   ``source='cninfo_announcement_registry'``，不覆盖 ``csmar`` / ``eastmoney_f10``。
   已覆盖（同日期）的股票跳过；其它 source 日期不同则记 ``conflict``、不写；
   同 source 旧日期更晚时 upsert 成更早日期。重复运行第二次写入 0 行。
8. **这不是「重述生效日」**：这只是 2026Q3 首次公告日。后续更正公告（如
   002714 的 2026-12-04 更正）不改变这里的 ``announce_date``；重述生效日/
   版本另由财务版本域（financial_statement_version / financial_revision_event）
   表达，不要混为一谈。

用法（脚本见 ``scripts/backfill_financial_report_dates.py``）
------------------------------------------------------------
>>> plan = plan_report_date_backfill(duck, sqlite, date(2026, 9, 30))   # 只读
>>> plan.writes[0].announce_date
>>> apply_report_date_plan(duck, plan)                               # 写库，需外部确认
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.core.financial_period import CN_TZ

if TYPE_CHECKING:
    from app.core.storage.duckdb_store import DuckDBStore
    from app.core.storage.sqlite_store import SQLiteStore

#: ``financial_report_dates.source`` 的新来源；不覆盖 csmar / eastmoney_f10。
BACKFILL_SOURCE = "cninfo_announcement_registry"

#: 2026Q3 三季报的默认报告期。
DEFAULT_REPORT_DATE = date(2026, 9, 30)

#: 候选公告必须落在 [report_date, report_date + N 天]；年报最晚 4 月末、三季报 10 月末。
_ANNOUNCE_WINDOW_DAYS = 240

#: 报告期 → 正期报告标题短语。按 ``report_date.month`` 选。
_PERIOD_TITLE_PHRASES: dict[int, tuple[str, ...]] = {
    3: ("第一季度报告", "一季度报告"),
    6: ("半年度报告", "中期报告"),
    9: ("第三季度报告", "三季度报告", "三季报"),
    12: ("年度报告",),
}

#: 标题出现即排除（摘要/更正/修订/英文/境外披露/业绩预告/预约/更新版…）。
#: 注意「港股公告」不能写成「港股」：空港股份 / 日照港股份有限公司 的标题含「港股」。
_EXCLUDED_TOKENS: tuple[str, ...] = (
    "摘要",
    "更正",
    "修订",
    "英文",
    "H股",
    "港股公告",
    "境外",
    "同步披露",
    "业绩",
    "说明",
    "预约",
    "预计",
    "取消",
    "补充",
    "提示",
    "更新后",
    "更新版",
)

#: 公司法律实体后缀；有它则要求标题里出现本公司 org_name，否则判定为他家报告。
_LEGAL_FORM_RE = re.compile(r"股份有限公司|有限责任公司|有限公司|股份公司")

_FULLWIDTH_TRANSLATION = str.maketrans({"（": "(", "）": ")", "：": ":"})


# ─────────────────────────────────────────────────────────────────────────────
# 纯函数：标题判定 / 公告时间解析 / 候选挑选
# ─────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PeriodReportAnnouncement:
    """一只股票某报告期的一条合格「正期报告」候选公告。"""

    stock_code: str
    report_date: date
    announce_date: date
    announcement_id: str
    announcement_time: str
    title: str


@dataclass
class PeriodReportSelection:
    """一轮候选挑选的结果（纯内存；不碰数据库）。"""

    report_date: date
    total_registry_rows: int = 0
    period_title_rows: int = 0
    eligible_rows: int = 0
    excluded_by_token: dict[str, int] = field(default_factory=dict)
    skipped_no_time: int = 0
    skipped_outside_window: int = 0
    dropped_other_company: list[PeriodReportAnnouncement] = field(default_factory=list)
    chosen: dict[str, PeriodReportAnnouncement] = field(default_factory=dict)
    ambiguous: dict[str, list[PeriodReportAnnouncement]] = field(default_factory=dict)
    duplicate_same_date: dict[str, list[PeriodReportAnnouncement]] = field(default_factory=dict)


@dataclass(frozen=True)
class ReportDateWrite:
    """待写入的一条 ``financial_report_dates`` 行（带 provenance）。"""

    stock_code: str
    report_date: date
    announce_date: date
    source: str
    announcement_id: str
    announcement_time: str
    title: str
    action: str  # "insert" | "update"


@dataclass
class ReportDatePlan:
    """一次回填的只读计划 + 证据（可序列化，见 ``summarize_plan``）。"""

    report_date: date
    source: str
    universe_size: int
    selection: PeriodReportSelection
    writes: list[ReportDateWrite] = field(default_factory=list)
    already_covered: list[dict[str, Any]] = field(default_factory=list)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    ambiguous: dict[str, list[PeriodReportAnnouncement]] = field(default_factory=dict)
    outside_universe: list[str] = field(default_factory=list)
    existing_rows_for_period: int = 0


def normalize_text(value: object) -> str:
    """标题/公司名比较用的规范化：去空白 + 全角括号/冒号转半角。"""
    text = re.sub(r"\s+", "", str(value or ""))
    return text.translate(_FULLWIDTH_TRANSLATION)


def beijing_announcement_date(value: object) -> date | None:
    """把 ``announcement_time``（UTC ISO 文本或 datetime）按北京时间归日。

    空串 / 无法解析 → ``None``（不猜、不采用）。naive datetime 按列约定视为 UTC。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(CN_TZ).date()


def _period_phrases(report_date: date) -> tuple[str, ...]:
    return _PERIOD_TITLE_PHRASES.get(report_date.month, ())


def _is_quarter_end(report_date: date) -> bool:
    return (report_date.month, report_date.day) in ((3, 31), (6, 30), (9, 30), (12, 31))


def _excluded_token(title: str) -> str | None:
    normalized = normalize_text(title)
    for token in _EXCLUDED_TOKENS:
        if token in normalized:
            return token
    return None


def _report_year_in_title(normalized: str, report_date: date) -> int | None:
    """标题里紧挨报告短语的四位年份；没有年份（如「中国西电第三季度报告」）→ None。"""
    phrases = _period_phrases(report_date)
    if not phrases:
        return None
    alternatives = "|".join(re.escape(phrase) for phrase in phrases)
    match = re.search(
        rf"((?:19|20)\d{{2}})\s*年?[_\s]*(?:{alternatives})", normalized
    )
    return int(match.group(1)) if match else None


def classify_period_report_title(title: object, report_date: date) -> tuple[bool, str]:
    """标题筛选：返回 ``(是否合格, 原因)``。

    原因：``ok`` / ``empty_title`` / ``not_period_report`` /
    ``annual_report_excludes_half_year`` / ``excluded:<token>`` / ``wrong_year``。
    """
    raw = str(title or "").strip()
    if not raw:
        return False, "empty_title"
    normalized = normalize_text(raw)
    phrases = _period_phrases(report_date)
    if not any(phrase in normalized for phrase in phrases):
        return False, "not_period_report"
    if report_date.month == 12 and ("半年度报告" in normalized or "中期报告" in normalized):
        # 「年度报告」是「半年度报告」的子串——年报季不能把半年报当成年报。
        return False, "annual_report_excludes_half_year"
    excluded = _excluded_token(raw)
    if excluded is not None:
        return False, f"excluded:{excluded}"
    title_year = _report_year_in_title(normalized, report_date)
    if title_year is not None and title_year != report_date.year:
        return False, "wrong_year"
    return True, "ok"


def is_regular_period_report_title(title: object, report_date: date) -> bool:
    """``classify_period_report_title`` 的布尔别名。"""
    return classify_period_report_title(title, report_date)[0]


def _is_other_company_report(
    title: str,
    stock_code: str,
    company_org_names: Mapping[str, str] | None,
) -> bool:
    """标题写了完整公司法律实体名、但不是本公司 org_name → 别家公司的报告。"""
    if not company_org_names:
        return False
    own = company_org_names.get(stock_code)
    if not own:
        return False  # 没有本公司全称可比 → 不判（宁可漏排，不误杀）
    normalized = normalize_text(title)
    if not _LEGAL_FORM_RE.search(normalized):
        return False
    return normalize_text(own) not in normalized


def select_period_report_announcements(
    rows: Iterable[Mapping[str, Any]],
    report_date: date,
    *,
    company_org_names: Mapping[str, str] | None = None,
) -> PeriodReportSelection:
    """从 ``announcement_registry`` 行挑选候选 → 每股票最早公告日 / 歧义 / 同日重复。

    ``rows`` 每行至少含 ``announcement_id, stock_code, announcement_time, title``。
    不访问数据库；纯函数，便于单测与回放。
    """
    selection = PeriodReportSelection(report_date=report_date)
    eligible: list[PeriodReportAnnouncement] = []
    max_announce = report_date + timedelta(days=_ANNOUNCE_WINDOW_DAYS)

    for row in rows:
        selection.total_registry_rows += 1
        stock_code = str(row.get("stock_code") or "").strip()
        title = str(row.get("title") or "").strip()
        if not stock_code or not title:
            continue
        ok, reason = classify_period_report_title(title, report_date)
        if reason == "not_period_report":
            continue
        selection.period_title_rows += 1
        if not ok:
            token = reason.split(":", 1)[1] if reason.startswith("excluded:") else reason
            selection.excluded_by_token[token] = (
                selection.excluded_by_token.get(token, 0) + 1
            )
            continue
        raw_time = row.get("announcement_time")
        announce_date = beijing_announcement_date(raw_time)
        if announce_date is None:
            selection.skipped_no_time += 1
            continue
        if announce_date < report_date or announce_date > max_announce:
            selection.skipped_outside_window += 1
            continue
        candidate = PeriodReportAnnouncement(
            stock_code=stock_code,
            report_date=report_date,
            announce_date=announce_date,
            announcement_id=str(row.get("announcement_id") or ""),
            announcement_time=str(raw_time),
            title=title,
        )
        if _is_other_company_report(title, stock_code, company_org_names):
            selection.dropped_other_company.append(candidate)
            continue
        eligible.append(candidate)

    selection.eligible_rows = len(eligible)
    by_stock: dict[str, list[PeriodReportAnnouncement]] = defaultdict(list)
    for candidate in eligible:
        by_stock[candidate.stock_code].append(candidate)
    for stock_code, items in by_stock.items():
        dates = {item.announce_date for item in items}
        ordered = sorted(items, key=lambda c: (c.announce_date, c.announcement_id))
        if len(dates) > 1:
            # 同日多公告 + 不同日期：无法不求人地判断哪份代表「正期报告」→ 不补。
            selection.ambiguous[stock_code] = ordered
            continue
        selection.chosen[stock_code] = ordered[0]
        if len(ordered) > 1:
            selection.duplicate_same_date[stock_code] = ordered
    return selection


# ─────────────────────────────────────────────────────────────────────────────
# 只读计划（DuckDB + SQLite）
# ─────────────────────────────────────────────────────────────────────────────


def _coerce_date(value: object) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _load_org_names(duck: DuckDBStore) -> dict[str, str]:
    exists = duck.read_query(
        "SELECT 1 AS ok FROM information_schema.tables "
        "WHERE table_schema = 'main' AND table_name = 'company_profile'"
    )
    if not exists:
        return {}
    rows = duck.read_query(
        "SELECT stock_code, org_name FROM company_profile WHERE org_name IS NOT NULL"
    )
    return {str(row["stock_code"]): str(row["org_name"]) for row in rows if row["org_name"]}


def _three_statement_universe(duck: DuckDBStore, report_date: date) -> list[str]:
    rows = duck.read_query(
        """SELECT stock_code FROM income_statement WHERE report_date = CAST(? AS DATE)
           INTERSECT
           SELECT stock_code FROM balance_sheet WHERE report_date = CAST(? AS DATE)
           INTERSECT
           SELECT stock_code FROM cash_flow WHERE report_date = CAST(? AS DATE)
           ORDER BY stock_code""",
        [report_date, report_date, report_date],
    )
    return [str(row["stock_code"]) for row in rows]


def _read_registry_rows(sqlite: SQLiteStore) -> list[dict[str, Any]]:
    """整个公告台账只有 ~2.5 万行：一次读出、Python 侧精确筛选（不向终端 dump）。"""
    return sqlite.query(
        "SELECT announcement_id, stock_code, announcement_time, title "
        "FROM announcement_registry"
    )


def _read_existing_report_dates(
    duck: DuckDBStore, report_date: date
) -> dict[str, list[dict[str, Any]]]:
    rows = duck.read_query(
        "SELECT stock_code, announce_date, source FROM financial_report_dates "
        "WHERE report_date = CAST(? AS DATE)",
        [report_date],
    )
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        grouped[str(row["stock_code"])].append(
            {
                "announce_date": _coerce_date(row["announce_date"]),
                "source": str(row["source"]),
            }
        )
    return grouped


def plan_report_date_backfill(
    duck: DuckDBStore,
    sqlite: SQLiteStore,
    report_date: date,
    *,
    source: str = BACKFILL_SOURCE,
    universe: Iterable[str] | None = None,
    company_org_names: Mapping[str, str] | None = None,
    registry_rows: Iterable[Mapping[str, Any]] | None = None,
) -> ReportDatePlan:
    """构建只读回填计划（不写库）。

    ``universe`` 默认取该报告期三张主表齐全的股票；``company_org_names`` 默认读
    ``company_profile.org_name``（用于剔除别家公司报告）；``registry_rows`` 仅测试/
    回放时注入，默认读 SQLite 整个 ``announcement_registry``。
    """
    if not _is_quarter_end(report_date):
        raise ValueError(f"report_date 必须是季末（03-31/06-30/09-30/12-31）: {report_date}")

    target = sorted({str(code) for code in universe}) if universe is not None else (
        _three_statement_universe(duck, report_date)
    )
    target_set = set(target)
    org_names = (
        dict(company_org_names) if company_org_names is not None else _load_org_names(duck)
    )
    rows = list(registry_rows) if registry_rows is not None else _read_registry_rows(sqlite)
    selection = select_period_report_announcements(
        rows, report_date, company_org_names=org_names
    )
    existing = _read_existing_report_dates(duck, report_date)

    plan = ReportDatePlan(
        report_date=report_date,
        source=source,
        universe_size=len(target),
        selection=selection,
        existing_rows_for_period=sum(len(v) for v in existing.values()),
    )
    # 在目标池内的歧义股票：照实上报，不做自动选择。
    plan.ambiguous = {
        code: selection.ambiguous[code]
        for code in sorted(target_set & set(selection.ambiguous))
    }
    plan.outside_universe = sorted(
        (set(selection.chosen) | set(selection.ambiguous)) - target_set
    )

    for code in target:
        candidate = selection.chosen.get(code)
        if candidate is None:
            if code not in selection.ambiguous:
                plan.missing.append(code)
            continue
        found = existing.get(code, [])
        if not found:
            plan.writes.append(
                ReportDateWrite(
                    stock_code=code,
                    report_date=report_date,
                    announce_date=candidate.announce_date,
                    source=source,
                    announcement_id=candidate.announcement_id,
                    announcement_time=candidate.announcement_time,
                    title=candidate.title,
                    action="insert",
                )
            )
            continue
        existing_dates = {item["announce_date"] for item in found}
        if existing_dates == {candidate.announce_date}:
            plan.already_covered.append(
                {
                    "stock_code": code,
                    "announce_date": candidate.announce_date.isoformat(),
                    "existing_sources": sorted({item["source"] for item in found}),
                }
            )
            continue
        sources = {item["source"] for item in found}
        if sources == {source} and candidate.announce_date < min(existing_dates):
            plan.writes.append(
                ReportDateWrite(
                    stock_code=code,
                    report_date=report_date,
                    announce_date=candidate.announce_date,
                    source=source,
                    announcement_id=candidate.announcement_id,
                    announcement_time=candidate.announcement_time,
                    title=candidate.title,
                    action="update",
                )
            )
            continue
        plan.conflicts.append(
            {
                "stock_code": code,
                "derived_announce_date": candidate.announce_date.isoformat(),
                "derived_announcement_id": candidate.announcement_id,
                "existing": [
                    {
                        "source": item["source"],
                        "announce_date": item["announce_date"].isoformat(),
                    }
                    for item in found
                ],
            }
        )
    return plan


def summarize_plan(plan: ReportDatePlan) -> dict[str, Any]:
    """把计划变成可 JSON 序列化、可对账的摘要（不包含 5,575 条明细）。"""
    selection = plan.selection
    matched_in_universe = len(plan.writes) + len(plan.already_covered) + len(plan.conflicts)
    return {
        "report_date": plan.report_date.isoformat(),
        "source": plan.source,
        "registry": {
            "total_rows": selection.total_registry_rows,
            "period_title_rows": selection.period_title_rows,
            "excluded_by_token": dict(sorted(selection.excluded_by_token.items())),
            "skipped_no_time": selection.skipped_no_time,
            "skipped_outside_window": selection.skipped_outside_window,
            "eligible_rows_before_other_company": (
                selection.eligible_rows + len(selection.dropped_other_company)
            ),
            "eligible_rows": selection.eligible_rows,
            "eligible_stocks": len(selection.chosen) + len(selection.ambiguous),
            "dropped_other_company": len(selection.dropped_other_company),
            "dropped_other_company_examples": [
                {
                    "stock_code": c.stock_code,
                    "announcement_id": c.announcement_id,
                    "announce_date": c.announce_date.isoformat(),
                    "title": c.title,
                }
                for c in selection.dropped_other_company
            ],
            "ambiguous_before_universe": len(selection.ambiguous),
            "duplicate_same_date": {
                code: [
                    {
                        "announcement_id": c.announcement_id,
                        "announce_date": c.announce_date.isoformat(),
                        "title": c.title,
                    }
                    for c in items
                ]
                for code, items in sorted(selection.duplicate_same_date.items())
            },
        },
        "universe_size": plan.universe_size,
        "matched_in_universe": matched_in_universe,
        "matched_ratio": (
            round(matched_in_universe / plan.universe_size, 6)
            if plan.universe_size
            else None
        ),
        "to_insert": sum(1 for w in plan.writes if w.action == "insert"),
        "to_update": sum(1 for w in plan.writes if w.action == "update"),
        "already_covered": len(plan.already_covered),
        "conflicts": plan.conflicts,
        "missing": plan.missing,
        "ambiguous": {
            code: [
                {
                    "announcement_id": c.announcement_id,
                    "announce_date": c.announce_date.isoformat(),
                    "announcement_time": c.announcement_time,
                    "title": c.title,
                }
                for c in items
            ]
            for code, items in sorted(plan.ambiguous.items())
        },
        "outside_universe": plan.outside_universe,
        "existing_rows_for_period": plan.existing_rows_for_period,
    }


def report_date_coverage(duck: DuckDBStore, report_date: date) -> dict[str, Any]:
    """当前 ``financial_report_dates`` 在指定报告期的实际读数（写前/写后对账）。"""
    rows = duck.read_query(
        """SELECT source, COUNT(*) AS rows, COUNT(DISTINCT stock_code) AS stocks,
                  MIN(announce_date) AS first_announce, MAX(announce_date) AS last_announce
           FROM financial_report_dates
           WHERE report_date = CAST(? AS DATE)
           GROUP BY source ORDER BY source""",
        [report_date],
    )
    by_source = [
        {
            "source": str(row["source"]),
            "rows": int(row["rows"]),
            "stocks": int(row["stocks"]),
            "first_announce": str(row["first_announce"]),
            "last_announce": str(row["last_announce"]),
        }
        for row in rows
    ]
    return {
        "report_date": report_date.isoformat(),
        "total_rows": sum(item["rows"] for item in by_source),
        "by_source": by_source,
    }


# ─────────────────────────────────────────────────────────────────────────────
# 写入（幂等 upsert；调用前必须由操作员确认 / 脚本 --yes）
# ─────────────────────────────────────────────────────────────────────────────


def apply_report_date_plan(
    duck: DuckDBStore,
    plan: ReportDatePlan,
    *,
    fetch_time: datetime | None = None,
    batch_id: str | None = None,
) -> dict[str, Any]:
    """在**单个事务**里 upsert 计划的写行；返回实际写入摘要。

    主键 ``(stock_code, report_date, source)`` → 重复运行不增行。写入完成后，
    ``already_covered`` 会在下一次计划里出现；不会碰其它 source 的行。
    """
    if not plan.writes:
        return {
            "written": 0,
            "inserted": 0,
            "updated": 0,
            "batch_id": None,
            "fetch_time": None,
            "source": plan.source,
        }
    moment = fetch_time or datetime.now(UTC)
    batch = batch_id or (
        f"report-dates-{plan.report_date.isoformat()}-{moment.strftime('%Y%m%dT%H%M%SZ')}"
    )
    params = [
        (
            write.stock_code,
            plan.report_date,
            write.announce_date,
            plan.source,
            moment,
            batch,
        )
        for write in plan.writes
    ]
    with duck.transaction() as conn:
        conn.executemany(
            """INSERT INTO financial_report_dates
                   (stock_code, report_date, announce_date, source, fetch_time, batch_id)
               VALUES (?, CAST(? AS DATE), CAST(? AS DATE), ?, ?, ?)
               ON CONFLICT (stock_code, report_date, source) DO UPDATE SET
                   announce_date = excluded.announce_date,
                   fetch_time = excluded.fetch_time,
                   batch_id = excluded.batch_id""",
            params,
        )
    return {
        "written": len(plan.writes),
        "inserted": sum(1 for w in plan.writes if w.action == "insert"),
        "updated": sum(1 for w in plan.writes if w.action == "update"),
        "batch_id": batch,
        "fetch_time": moment.isoformat(),
        "source": plan.source,
    }


def backfill_financial_report_dates(
    duck: DuckDBStore,
    sqlite: SQLiteStore,
    report_date: date,
    *,
    apply: bool = False,
    source: str = BACKFILL_SOURCE,
    universe: Iterable[str] | None = None,
    fetch_time: datetime | None = None,
    batch_id: str | None = None,
) -> dict[str, Any]:
    """只读计划 +（可选）事务写入 + 写后读数；供脚本与未来更新链调用。

    ``apply=False`` 时绝不写库。返回值全部可 JSON 序列化。
    """
    plan = plan_report_date_backfill(duck, sqlite, report_date, source=source, universe=universe)
    report: dict[str, Any] = {
        "apply": apply,
        "plan": summarize_plan(plan),
        "coverage_before": report_date_coverage(duck, report_date),
    }
    if apply:
        report["applied"] = apply_report_date_plan(
            duck, plan, fetch_time=fetch_time, batch_id=batch_id
        )
    report["coverage_after"] = report_date_coverage(duck, report_date)
    if apply:
        # 写后重规划：全部覆盖应体现在 already_covered / conflicts，writes 应为 0。
        after_plan = plan_report_date_backfill(
            duck, sqlite, report_date, source=source, universe=universe
        )
        report["after_replan"] = {
            "writes": len(after_plan.writes),
            "already_covered": len(after_plan.already_covered),
            "conflicts": len(after_plan.conflicts),
            "missing": after_plan.missing,
            "ambiguous": sorted(after_plan.ambiguous),
        }
    return report
