"""重述/更正更新链接入字段级版本仓（schema v51）。

2026-12 事故：`_refresh_financials` 修复后能把同报告期更正写回三表 + source_audit，
但 `financial_statement_version` / `financial_revision_event` 仍只有手工样本。
本模块把"实际变化字段的旧值 → 新值 → 公告事件"在**主表/审计同一事务**里追加：

* 只对 `restatement_rows_to_write` 产出的"真实变化字段"落版本（旧值来自本地
  真实旧值 `_restatement_old`，绝不把历史 NULL 缺口当更正旧值）；
* 公告日期取真实 `announcement_date`（缺失时从 `announcement_time` 的北京时间
  日期推导）→ date-only 走 `next_trading_day`（交易日历从 `price_daily_raw`
  distinct trade_date 取，也支持调用方显式注入）；
* 无旧版本 → 先补旧值版本（原公告能找到就带原公告 id/日期，否则 unknown 保守
  挂在更正公告日）再写新版本；已有旧版 → 只补新版；新版本已存在（如 002714
  手工两版）→ 完全幂等跳过；`record_versions_in_connection` 负责事件链；
* 失败直接抛异常，让调用方事务回滚 → 不会出现"公告标成功但版本缺失"。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any

from app.core.financial_period import CN_TZ
from app.core.financial_versions.models import (
    VERSION_TABLE,
    FinancialVersionInput,
    VersionImportResult,
    build_version_key,
)
from app.core.financial_versions.repository import record_versions_in_connection
from app.core.update_parts.announcement import parse_announcement_report_period
from app.core.update_parts.financial_history import (
    FINANCIAL_TABLES,
    RESTATEMENT_OLD_KEY,
)

logger = logging.getLogger(__name__)

#: 与手工样本一致的版本事实口径（version_key 的组成），不能改。
VERSION_UNIT = "CNY"
VERSION_NORMALIZATION_RULE = "yuan_as_reported"
VERSION_STATEMENT_SCOPE = "consolidated"


def _as_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _item_announcement_date(item: dict[str, Any]) -> date | None:
    explicit = _as_date(item.get("announcement_date"))
    if explicit is not None:
        return explicit
    raw_time = str(item.get("announcement_time") or "").strip()
    if not raw_time:
        return None
    try:
        parsed = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(CN_TZ).date()
    return parsed.date()


def select_restatement_announcement(items: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    """从本轮公告项里挑出"更正主公告"并解析目标报告期/公告日期。

    返回 ``{"announcement_id", "announcement_date", "title", "target_report_date",
    "period_ambiguous"}``；解析不到的日期/期间置 None（由调用方决定保守失败）。
    """
    metas: list[dict[str, Any]] = []
    for item in items or []:
        if not isinstance(item, dict):
            continue
        announcement_id = str(item.get("announcement_id") or "").strip()
        if not announcement_id:
            continue
        title = str(item.get("announcement_title") or item.get("title") or "").strip()
        announced = _item_announcement_date(item)
        target = _as_date(item.get("target_report_date"))
        ambiguous = bool(item.get("period_ambiguous"))
        if target is None and not ambiguous:
            target, ambiguous = parse_announcement_report_period(
                title,
                announcement_date=announced,
                announcement_category=str(item.get("_announcement_category") or ""),
            )
        metas.append({
            "announcement_id": announcement_id,
            "announcement_date": announced,
            "title": title,
            "target_report_date": target,
            "period_ambiguous": ambiguous,
            "announcement_time": str(item.get("announcement_time") or ""),
        })
    if not metas:
        return None

    def _rank(meta: dict[str, Any]) -> tuple[bool, bool, bool, str]:
        return (
            meta["announcement_date"] is not None,
            meta["title"] not in {"", "pending financial announcement"},
            "摘要" not in meta["title"],
            meta["announcement_time"],
        )

    return max(metas, key=_rank)


def load_trading_dates(
    connection: Any,
    announcement_date: date,
    *,
    sqlite: Any = None,
) -> list[date]:
    """公告日附近的交易日历：优先 DuckDB `price_daily_raw` distinct trade_date。

    返回 `[]` 表示无日历（调用方应让 `resolve_version` 抛错 / 自行失败，绝不
    用自然日顶替）。可选回退 `sqlite.trading_dates`（与正式库同源）。
    """
    low = announcement_date - timedelta(days=20)
    high = announcement_date + timedelta(days=20)
    rows = connection.execute(
        "SELECT DISTINCT trade_date FROM price_daily_raw "
        "WHERE trade_date BETWEEN ? AND ? ORDER BY 1",
        [low, high],
    ).fetchall()
    dates = [_as_date(row[0]) for row in rows]
    if not any(dates) and sqlite is not None:
        try:
            rows = sqlite.query(
                "SELECT trade_date FROM trading_dates "
                "WHERE trade_date BETWEEN ? AND ? ORDER BY 1",
                [str(low), str(high)],
            )
            dates = [_as_date(row.get("trade_date")) for row in rows or []]
        except Exception:
            dates = []
    return [day for day in dates if day is not None]


def _revision_kind_for_title(title: str) -> str:
    if "补充" in title:
        return "supplement"
    if "重述" in title:
        return "restatement"
    return "correction"


def _period_tokens(report_date: date) -> tuple[str, ...]:
    if report_date.month == 3:
        return ("第一季度报告", "一季度报告", "一季报")
    if report_date.month == 6:
        return ("半年度报告", "半年报", "中期报告")
    if report_date.month == 9:
        return ("第三季度报告", "三季度报告", "三季报")
    return ("年度报告",)


def _parse_registry_time(raw: Any) -> date | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return _as_date(text)
    if parsed.tzinfo is not None:
        return parsed.astimezone(CN_TZ).date()
    return parsed.date()


def _find_original_announcement(
    sqlite: Any,
    stock_code: str,
    report_date: date,
    correction_id: str,
) -> dict[str, Any] | None:
    """从 announcement_registry 找该报告期的原公告（供旧值版本的 provenance）。

    找不到就返回 None（调用方用 conservative unknown 旧版，不编造公告 id）。
    """
    if sqlite is None:
        return None
    try:
        rows = sqlite.query(
            "SELECT announcement_id, announcement_time, title FROM announcement_registry "
            "WHERE stock_code = ? ORDER BY announcement_time",
            [stock_code],
        )
    except Exception:
        return None
    year = str(report_date.year)
    tokens = _period_tokens(report_date)
    matches: list[tuple[date, str, str]] = []
    for row in rows or []:
        announcement_id = str(row.get("announcement_id") or "").strip()
        title = str(row.get("title") or "")
        if not announcement_id or announcement_id == correction_id:
            continue
        if any(word in title for word in ("更正", "修订", "补充")):
            continue
        if year not in title or not any(token in title for token in tokens):
            continue
        announced = _parse_registry_time(row.get("announcement_time"))
        if announced is None:
            continue
        matches.append((announced, announcement_id, title))
    if not matches:
        return None
    full = [item for item in matches if "摘要" not in item[2]]
    chosen = min(full or matches, key=lambda item: item[0])
    return {
        "announcement_id": chosen[1],
        "announcement_date": chosen[0],
        "title": chosen[2],
    }


def _new_version_key(
    *, stock_code: str, statement: str, report_date: date, field_name: str,
    value: float, announcement_id: str,
) -> str:
    return build_version_key(
        stock_code=stock_code,
        statement=statement,
        report_date=report_date,
        statement_scope=VERSION_STATEMENT_SCOPE,
        field_name=field_name,
        period_start=date(report_date.year, 1, 1),
        period_end=report_date,
        announcement_id=announcement_id,
        value=value,
        unit=VERSION_UNIT,
    )


def record_restatement_versions_in_connection(
    connection: Any,
    *,
    sqlite: Any,
    stock_code: str,
    fetched: dict[str, tuple[Any, list[dict[str, Any]]]],
    announcement: dict[str, Any],
    trading_dates: Any = None,
    ingested_at: Any = None,
) -> VersionImportResult | None:
    """把本次 restatement 实际变化字段的旧值/新值写入版本仓（调用方事务内）。

    参数
    ----
    connection : 调用方 DuckDB 事务连接（与主表/source_audit 同一个事务）
    sqlite : 可选 SQLiteStore，用于回查原公告（旧值 provenance）
    fetched : `_fetch_financial_trio(restatement=True)` 返回的瘦身行
    announcement : `select_restatement_announcement(...)` 的结果
    trading_dates : 可显式注入交易日历；None → 从 price_daily_raw 取
    """
    metadata = dict(announcement or {})
    announcement_id = str(metadata.get("announcement_id") or "").strip()
    announcement_date = _as_date(metadata.get("announcement_date"))
    if not announcement_id or announcement_date is None:
        raise ValueError(
            "restatement 版本写入必须有公告 announcement_id 与真实 announcement_date；"
            f"收到 id={announcement_id!r}, date={metadata.get('announcement_date')!r}"
        )
    title = str(metadata.get("title") or "")
    revision_kind = _revision_kind_for_title(title)

    dates: list[date] | None
    if trading_dates is None:
        dates = load_trading_dates(connection, announcement_date, sqlite=sqlite)
    else:
        dates = [_as_date(item) for item in trading_dates]
        dates = [day for day in dates if day is not None]
    if not dates:
        raise ValueError(
            f"缺少 {announcement_date.isoformat()} 附近的交易日历：无法按 date-only "
            "保守计算 available_at（不从自然日猜）"
        )

    inputs: list[FinancialVersionInput] = []
    changed_keys: set[tuple[str, date, str]] = set()
    for data_type, (result, rows) in fetched.items():
        if data_type not in FINANCIAL_TABLES:
            continue
        metadata_result = getattr(result, "metadata", None)
        source = str(getattr(metadata_result, "source", "") or "update")
        raw_hash = getattr(metadata_result, "raw_response_hash", None)
        for row in rows:
            report_date = _as_date(row.get("report_date"))
            old_map = row.get(RESTATEMENT_OLD_KEY)
            if report_date is None or not isinstance(old_map, dict) or not old_map:
                continue  # 无真实旧值的变化不写版本（缺口 ≠ 更正）
            for field_name, old_value in old_map.items():
                new_value = row.get(field_name)
                if (
                    old_value is None or new_value is None
                    or isinstance(new_value, bool)
                    or not isinstance(new_value, (int, float))
                ):
                    continue
                identity = (data_type, report_date, str(field_name))
                if identity in changed_keys:
                    continue
                changed_keys.add(identity)
                old_float = float(old_value)
                new_float = float(new_value)
                if old_float == new_float:
                    continue
                existing = connection.execute(
                    f"SELECT version_key, source_version_order FROM {VERSION_TABLE} "
                    "WHERE stock_code = ? AND statement = ? AND report_date = ? "
                    "AND statement_scope = ? AND field_name = ?",
                    [stock_code, data_type, report_date, VERSION_STATEMENT_SCOPE, field_name],
                ).fetchall()
                new_key = _new_version_key(
                    stock_code=stock_code, statement=data_type, report_date=report_date,
                    field_name=str(field_name), value=new_float,
                    announcement_id=announcement_id,
                )
                existing_keys = {str(item[0]) for item in existing}
                if new_key in existing_keys:
                    continue  # 已有同公告同值的新版：幂等跳过（含 002714 手工两版）
                if existing:
                    new_order = max(int(item[1]) for item in existing) + 1
                else:
                    new_order = 2
                    original = _find_original_announcement(
                        sqlite, stock_code, report_date, announcement_id,
                    )
                    if original is not None:
                        old_aid = str(original["announcement_id"])
                        old_date = original["announcement_date"]
                        old_kind = "original"
                        old_reason = str(original["title"] or "") or None
                    else:
                        # 原公告查不到：旧值版本保守挂"unknown"，可见时间取更正公告日；
                        # 不编造原公告 id，也不把旧值可见性提前到未知的过去。
                        old_aid = None
                        old_date = announcement_date
                        old_kind = "unknown"
                        old_reason = "pre-correction value; original announcement not resolved"
                    inputs.append(FinancialVersionInput(
                        stock_code=stock_code,
                        statement=data_type,
                        report_date=report_date,
                        field_name=str(field_name),
                        value=old_float,
                        announcement_id=old_aid,
                        announcement_date=old_date,
                        period_start=date(report_date.year, 1, 1),
                        period_end=report_date,
                        unit=VERSION_UNIT,
                        source=source,
                        source_version_order=1,
                        revision_kind=old_kind,
                        revision_reason=old_reason,
                        normalization_rule=VERSION_NORMALIZATION_RULE,
                        pit_certified=False,
                    ))
                inputs.append(FinancialVersionInput(
                    stock_code=stock_code,
                    statement=data_type,
                    report_date=report_date,
                    field_name=str(field_name),
                    value=new_float,
                    announcement_id=announcement_id,
                    announcement_date=announcement_date,
                    period_start=date(report_date.year, 1, 1),
                    period_end=report_date,
                    unit=VERSION_UNIT,
                    source=source,
                    source_version_order=new_order,
                    revision_kind=revision_kind,
                    revision_reason=title or revision_kind,
                    raw_evidence_hash=raw_hash,
                    raw_evidence_ref=(
                        f"raw_response_archive:{raw_hash}" if raw_hash else None
                    ),
                    normalization_rule=VERSION_NORMALIZATION_RULE,
                    pit_certified=False,
                ))

    if not inputs:
        return None
    result = record_versions_in_connection(
        connection, inputs, trading_dates=dates, ingested_at=ingested_at,
    )
    logger.info(
        "[增量] 更正版本落库 %s: 新增版本 %d、已存在 %d、新增事件 %d",
        stock_code, result.inserted, result.skipped, result.inserted_events,
    )
    return result
