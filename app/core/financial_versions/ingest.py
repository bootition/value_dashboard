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
from datetime import date, datetime, time, timedelta
from typing import Any

from app.core.financial_period import CN_TZ
from app.core.financial_versions.models import (
    PRECISION_DATE_ONLY_CONSERVATIVE,
    VERSION_TABLE,
    FinancialVersionInput,
    VersionImportResult,
    build_version_key,
    next_trading_day,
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


def _find_frd_announcement_date(
    connection: Any,
    stock_code: str,
    report_date: date,
    correction_date: date,
    *,
    table: str = "financial_report_dates",
) -> date | None:
    """registry 查不到原公告时的回退：`financial_report_dates` 的最早公告日。

    只接受 ``announce_date <= 更正日``（不允许用更正日之后才出现的"原公告日"，
    也不猜更早日期）；找不到返回 None（调用方不得用更正日顶替旧可见日）。
    """
    try:
        row = connection.execute(
            f"SELECT MIN(announce_date) AS d FROM {table} "
            "WHERE stock_code = ? AND report_date = ? AND announce_date <= ?",
            [stock_code, report_date, correction_date],
        ).fetchone()
    except Exception:
        return None
    if not row or row[0] is None:
        return None
    return _as_date(row[0])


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

    explicit_calendar = trading_dates is not None
    if explicit_calendar:
        calendar = sorted({day for day in (_as_date(item) for item in trading_dates) if day})
    else:
        calendar = sorted(set(load_trading_dates(
            connection, announcement_date, sqlite=sqlite,
        )))
    if not calendar:
        raise ValueError(
            f"缺少 {announcement_date.isoformat()} 附近的交易日历：无法按 date-only "
            "保守计算 available_at（不从自然日猜）"
        )

    def ensure_calendar_around(day: date) -> None:
        """旧值原公告日可能远早于更正日窗口：补取该日附近的交易日历。"""
        nonlocal calendar
        if explicit_calendar:
            return
        if calendar and min(calendar) <= day and any(item > day for item in calendar):
            return
        extra = load_trading_dates(connection, day, sqlite=sqlite)
        if extra:
            calendar = sorted(set(calendar) | set(extra))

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
                    old_input: FinancialVersionInput | None = None
                    old_aid: str | None = None
                    old_date: date | None = None
                    old_kind = "unknown"
                    old_reason: str | None = None
                    original = _find_original_announcement(
                        sqlite, stock_code, report_date, announcement_id,
                    )
                    if original is not None:
                        old_aid = str(original["announcement_id"])
                        old_date = original["announcement_date"]
                        old_kind = "original"
                        old_reason = str(original["title"] or "") or None
                        ensure_calendar_around(old_date)
                    else:
                        # registry 无原公告：回退 financial_report_dates 的 MIN(announce_date)
                        # （仅 <= 更正日；date-only 规则照走 next_trading_day）。仍无可靠
                        # 日期则**不写旧值版**——绝不把更正日当旧可见日。
                        frd_date = _find_frd_announcement_date(
                            connection, stock_code, report_date, announcement_date,
                        )
                        if frd_date is not None:
                            old_date = frd_date
                            old_kind = "unknown"
                            old_reason = (
                                "pre-correction value; original announcement date from "
                                "financial_report_dates"
                            )
                            ensure_calendar_around(old_date)
                        else:
                            logger.warning(
                                "[增量] %s %s %s.%s 无可靠原公告日期（registry 无、"
                                "financial_report_dates 无 <= 更正日的行）：不写旧值版",
                                stock_code, report_date, data_type, field_name,
                            )
                    if old_date is not None:
                        old_input = FinancialVersionInput(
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
                        )
                    if old_input is not None:
                        inputs.append(old_input)
                        new_order = 2
                    else:
                        new_order = 1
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
        connection, inputs, trading_dates=calendar, ingested_at=ingested_at,
    )
    logger.info(
        "[增量] 更正版本落库 %s: 新增版本 %d、已存在 %d、新增事件 %d",
        stock_code, result.inserted, result.skipped, result.inserted_events,
    )
    return result


def repair_unknown_old_version_visibilities(
    store: Any,
    *,
    apply: bool = False,
    trading_dates: Any = None,
    sqlite: Any = None,
) -> dict[str, Any]:
    """幂等修复 ``announcement_id IS NULL`` 的 unknown 旧值版可见日期（task-8）。

    背景：旧逻辑在 registry 查不到原公告时，把旧值版 ``announcement_date`` 设为
    更正日（导致更正前 as-of 查不到旧值）。现在：

    * 候选 = ``financial_statement_version`` 中 ``announcement_id IS NULL AND
      revision_kind = 'unknown'``；
    * 更正日上界 = `financial_revision_event.announcement_date`
      （``previous_version_key = 旧版 version_key``，无事件时退回旧版当前
      ``announcement_date``）；
    * 原公告日 = ``financial_report_dates`` 同 (stock_code, report_date) 且
      ``announce_date <= 更正日`` 的 MIN；
    * 目标 = ``announcement_date=原公告日``、``available_at=next_trading_day(原公告日)
      00:00``、``available_precision='date_only_conservative'``；
    * **只 UPDATE 这三列**（保留 version_key/value/ingested_at/previous_version_key/
      event 链/announcement_id/revision_kind）；无可靠 FRD 或下一交易日的列入
      ``unrepairable``，不猜。重复运行幂等（第二次 applied=0）。

    ``apply=False`` 默认 dry-run；``apply=True`` 在单个事务内更新并逐行校验。
    """
    planned: list[dict[str, Any]] = []
    unrepairable: list[dict[str, Any]] = []
    already_ok = 0
    candidates = 0
    applied = 0
    with store.transaction() as connection:
        cursor = connection.execute(
            f"SELECT v.version_key, v.stock_code, v.statement, v.report_date, v.field_name, "
            f"v.announcement_date, v.available_at, v.available_precision, "
            f"(SELECT MIN(e.announcement_date) FROM financial_revision_event e "
            f" WHERE e.previous_version_key = v.version_key) AS correction_date "
            f"FROM {VERSION_TABLE} v "
            "WHERE v.announcement_id IS NULL AND v.revision_kind = 'unknown' "
            "ORDER BY v.stock_code, v.report_date, v.field_name, v.version_key"
        )
        columns = [item[0] for item in cursor.description]
        rows = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]
        candidates = len(rows)

        if trading_dates is None:
            date_rows = connection.execute(
                "SELECT DISTINCT trade_date FROM price_daily_raw ORDER BY 1"
            ).fetchall()
            days = [_as_date(row[0]) for row in date_rows]
            if not any(days) and sqlite is not None:
                try:
                    day_rows = sqlite.query(
                        "SELECT trade_date FROM trading_dates ORDER BY 1"
                    )
                    days = [_as_date(row.get("trade_date")) for row in day_rows or []]
                except Exception:
                    days = []
            calendar = [day for day in days if day is not None]
        else:
            calendar = [day for day in (_as_date(item) for item in trading_dates) if day]

        for row in rows:
            version_key = str(row["version_key"])
            stock_code = str(row["stock_code"])
            report_date = _as_date(row["report_date"])
            field_name = str(row["field_name"])
            current_date = _as_date(row["announcement_date"])
            correction_date = _as_date(row["correction_date"]) or current_date
            base = {
                "version_key": version_key,
                "stock_code": stock_code,
                "report_date": report_date.isoformat() if report_date else None,
                "field_name": field_name,
                "current_announcement_date": (
                    current_date.isoformat() if current_date else None
                ),
                "correction_date": (
                    correction_date.isoformat() if correction_date else None
                ),
            }
            if report_date is None or correction_date is None:
                unrepairable.append({**base, "reason": "missing report_date/correction_date"})
                continue
            if not calendar:
                unrepairable.append({**base, "reason": "no trading calendar"})
                continue
            frd_date = _find_frd_announcement_date(
                connection, stock_code, report_date, correction_date,
            )
            if frd_date is None:
                unrepairable.append({
                    **base,
                    "reason": "no financial_report_dates announce_date <= correction_date",
                })
                continue
            try:
                next_day = next_trading_day(frd_date, calendar)
            except ValueError as error:
                unrepairable.append({**base, "reason": str(error)})
                continue
            target_available = datetime.combine(next_day, time.min)
            current_available = row.get("available_at")
            if isinstance(current_available, str):
                try:
                    current_available = datetime.fromisoformat(current_available)
                except ValueError:
                    current_available = None
            current_precision = str(row.get("available_precision") or "")
            if (
                current_date == frd_date
                and current_available == target_available
                and current_precision == PRECISION_DATE_ONLY_CONSERVATIVE
            ):
                already_ok += 1
                continue
            change = {
                **base,
                "from": {
                    "announcement_date": base["current_announcement_date"],
                    "available_at": (
                        current_available.isoformat() if current_available else None
                    ),
                    "available_precision": current_precision,
                },
                "to": {
                    "announcement_date": frd_date.isoformat(),
                    "available_at": target_available.isoformat(),
                    "available_precision": PRECISION_DATE_ONLY_CONSERVATIVE,
                },
            }
            if apply:
                connection.execute(
                    f"UPDATE {VERSION_TABLE} SET announcement_date = ?, available_at = ?, "
                    "available_precision = ? WHERE version_key = ? "
                    "AND announcement_id IS NULL AND revision_kind = 'unknown'",
                    [frd_date, target_available, PRECISION_DATE_ONLY_CONSERVATIVE, version_key],
                )
                verify = connection.execute(
                    f"SELECT announcement_date, available_at, available_precision "
                    f"FROM {VERSION_TABLE} WHERE version_key = ?",
                    [version_key],
                ).fetchone()
                verified_available = verify[1] if verify else None
                if isinstance(verified_available, str):
                    try:
                        verified_available = datetime.fromisoformat(verified_available)
                    except ValueError:
                        verified_available = None
                if (
                    verify is None
                    or _as_date(verify[0]) != frd_date
                    or verified_available != target_available
                    or str(verify[2]) != PRECISION_DATE_ONLY_CONSERVATIVE
                ):
                    raise RuntimeError(f"修复写后校验失败（将回滚）: {version_key}")
            planned.append(change)
        if apply:
            applied = len(planned)
    return {
        "apply": apply,
        "candidates": candidates,
        "already_ok": already_ok,
        "updatable": len(planned),
        "unrepairable": unrepairable,
        "applied": applied,
        "changes": planned,
    }


def main(argv: list[str] | None = None) -> int:
    """维护 CLI：修复 unknown 旧值版可见日期（默认 dry-run，--apply 才写）。"""
    import argparse
    import json

    from app.core.storage.duckdb_store import DuckDBStore
    from app.core.storage.path_policy import require_formal_maintenance_paths
    from app.core.storage.sqlite_store import SQLiteStore
    from app.core.storage.update_lock import exclusive_update

    parser = argparse.ArgumentParser(
        description=(
            "修复 announcement_id IS NULL 的 unknown 旧值版可见日期："
            "financial_report_dates 原公告日（<= 更正日）+ next_trading_day；默认 dry-run"
        )
    )
    parser.add_argument("--apply", action="store_true", help="写库（默认只读 dry-run）")
    args = parser.parse_args(argv)
    paths = require_formal_maintenance_paths()
    store = DuckDBStore(paths=paths)
    sqlite = SQLiteStore(paths=paths)
    if args.apply:
        with exclusive_update(paths.duckdb_path):
            result = repair_unknown_old_version_visibilities(
                store, apply=True, sqlite=sqlite,
            )
    else:
        result = repair_unknown_old_version_visibilities(store, apply=False, sqlite=sqlite)
    print(json.dumps(result, ensure_ascii=False, default=str, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
