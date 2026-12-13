"""Durable business-data health and read-only watchdog report appraisal.

Process completion (``last_success_at``), business catch-up and the external
watchdog are intentionally different facts. Only aggregate raw/qfq/retry
evidence may advance ``last_caught_up_at``.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.core.financial_period import CN_TZ, cn_now
from app.core.update_parts.calendar import latest_expected_trading_date

HEALTH_STATE_KEY = "business_data_health"
HEALTH_SCHEMA_VERSION = 1
WATCHDOG_SCHEMA_VERSION = 1
WATCHDOG_LATEST_PATH = Path("data/logs/watchdog-latest.json")
WATCHDOG_STALE_SECONDS = 15 * 60
LAGGING_CODE_LIMIT = 20


def _checked_at(now: datetime | None = None) -> tuple[datetime, str]:
    local_now = cn_now(now)
    return local_now, local_now.isoformat()


def _unknown_health(
    *,
    checked_at: str | None = None,
    last_caught_up_at: str | None = None,
    errors: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": HEALTH_SCHEMA_VERSION,
        "status": "unknown",
        "catch_up_status": "unknown",
        "checked_at": checked_at,
        "target_date": None,
        "active_count": None,
        "raw": {"latest_date": None, "current_count": None, "lagging_count": None},
        "qfq": {"latest_date": None, "current_count": None, "lagging_count": None},
        "lagging": {
            "stock_count": None,
            "raw_codes": [],
            "qfq_codes": [],
            "limit": LAGGING_CODE_LIMIT,
            "truncated": None,
        },
        "retry": {"pending_count": None, "due_count": None, "price_pending_count": None},
        "pending": None,
        "last_caught_up_at": last_caught_up_at,
        "errors": list(errors or []),
    }


def load_business_health(sqlite: Any) -> dict[str, Any]:
    """Restore the last durable observation without upgrading it to current proof."""
    try:
        rows = sqlite.query(
            "SELECT value FROM data_refresh_state WHERE key = ?",
            [HEALTH_STATE_KEY],
        )
        if not rows:
            return _unknown_health(errors=["no_persisted_evidence"])
        value = json.loads(rows[0].get("value") or "{}")
        if not isinstance(value, dict) or value.get("schema_version") != HEALTH_SCHEMA_VERSION:
            raise ValueError("unsupported business health payload")
        if value.get("status") not in {"healthy", "degraded", "unknown"}:
            raise ValueError("invalid business health status")
        return value
    except (json.JSONDecodeError, TypeError, ValueError, AttributeError, KeyError):
        return _unknown_health(errors=["invalid_persisted_evidence"])
    except Exception:  # noqa: BLE001 - status reads must remain available
        return _unknown_health(errors=["persisted_evidence_unavailable"])


def collect_business_health(
    duck: Any,
    sqlite: Any,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Collect aggregate evidence only; never infer health from a job status."""
    local_now, checked_at = _checked_at(now)
    previous = load_business_health(sqlite)
    previous_caught_up = previous.get("last_caught_up_at")
    health = _unknown_health(
        checked_at=checked_at,
        last_caught_up_at=(str(previous_caught_up) if previous_caught_up else None),
    )
    errors: list[str] = []
    target_date = latest_expected_trading_date(sqlite, now=local_now)
    if not target_date:
        errors.append("target_date")
    else:
        health["target_date"] = target_date

    lagging_rows: list[dict[str, Any]] = []
    if target_date:
        try:
            rows = duck.read_query(
                """WITH raw AS (
                     SELECT stock_code, MAX(trade_date) AS latest
                     FROM price_daily_raw GROUP BY stock_code
                   ), qfq AS (
                     SELECT stock_code, MAX(trade_date) AS latest
                     FROM price_daily_qfq GROUP BY stock_code
                   )
                   SELECT COUNT(*) AS active_count,
                          COUNT(*) FILTER (WHERE raw.latest >= CAST(? AS DATE)) AS raw_current_count,
                          COUNT(*) FILTER (WHERE qfq.latest >= CAST(? AS DATE)) AS qfq_current_count,
                          COUNT(*) FILTER (WHERE raw.latest IS NULL OR raw.latest < CAST(? AS DATE)) AS raw_lagging_count,
                          COUNT(*) FILTER (WHERE qfq.latest IS NULL OR qfq.latest < CAST(? AS DATE)) AS qfq_lagging_count,
                          COUNT(*) FILTER (WHERE raw.latest IS NULL OR raw.latest < CAST(? AS DATE)
                                                OR qfq.latest IS NULL OR qfq.latest < CAST(? AS DATE)) AS lagging_stock_count,
                          COUNT(*) FILTER (WHERE raw.latest IS NOT NULL
                                                AND (qfq.latest IS NULL OR qfq.latest < raw.latest)) AS qfq_behind_raw_count,
                          MAX(raw.latest) AS raw_latest_date,
                          MAX(qfq.latest) AS qfq_latest_date
                   FROM stock_meta stock
                   LEFT JOIN raw ON raw.stock_code = stock.stock_code
                   LEFT JOIN qfq ON qfq.stock_code = stock.stock_code
                   WHERE stock.is_listed IS TRUE
                     AND COALESCE(stock.is_suspended, FALSE) IS FALSE""",
                [target_date] * 6,
            )
            if not rows:
                raise ValueError("empty aggregate price watermark result")
            row = rows[0]
            active_count = int(row.get("active_count") or 0)
            health["active_count"] = active_count
            for name in ("raw", "qfq"):
                health[name] = {
                    "latest_date": (
                        str(row.get(f"{name}_latest_date"))[:10]
                        if row.get(f"{name}_latest_date") is not None else None
                    ),
                    "current_count": int(row.get(f"{name}_current_count") or 0),
                    "lagging_count": int(row.get(f"{name}_lagging_count") or 0),
                }
            health["lagging"]["stock_count"] = int(row.get("lagging_stock_count") or 0)
            health["qfq"]["behind_raw_count"] = int(row.get("qfq_behind_raw_count") or 0)
            if active_count <= 0:
                errors.append("active_universe")
            if health["lagging"]["stock_count"]:
                lagging_rows = duck.read_query(
                    """WITH raw AS (
                         SELECT stock_code, MAX(trade_date) AS latest
                         FROM price_daily_raw GROUP BY stock_code
                       ), qfq AS (
                         SELECT stock_code, MAX(trade_date) AS latest
                         FROM price_daily_qfq GROUP BY stock_code
                       )
                       SELECT stock.stock_code, raw.latest AS raw_latest, qfq.latest AS qfq_latest
                       FROM stock_meta stock
                       LEFT JOIN raw ON raw.stock_code = stock.stock_code
                       LEFT JOIN qfq ON qfq.stock_code = stock.stock_code
                       WHERE stock.is_listed IS TRUE
                         AND COALESCE(stock.is_suspended, FALSE) IS FALSE
                         AND (raw.latest IS NULL OR raw.latest < CAST(? AS DATE)
                              OR qfq.latest IS NULL OR qfq.latest < CAST(? AS DATE))
                       ORDER BY stock.stock_code LIMIT ?""",
                    [target_date, target_date, LAGGING_CODE_LIMIT],
                )
        except Exception:  # noqa: BLE001 - unavailable facts become explicit unknown
            errors.append("price_watermark")

    try:
        retry_rows = sqlite.query(
            """SELECT COUNT(*) AS pending_count,
                      COUNT(CASE WHEN retry_count < max_retries
                                      AND (next_retry_at IS NULL OR next_retry_at <= CURRENT_TIMESTAMP)
                                 THEN 1 END) AS due_count,
                      COUNT(CASE WHEN data_type = 'price_daily' THEN 1 END) AS price_pending_count
               FROM retry_list"""
        )
        if not retry_rows:
            raise ValueError("empty retry aggregate result")
        retry = retry_rows[0]
        health["retry"] = {
            "pending_count": int(retry.get("pending_count") or 0),
            "due_count": int(retry.get("due_count") or 0),
            "price_pending_count": int(retry.get("price_pending_count") or 0),
        }
    except Exception:  # noqa: BLE001 - unavailable facts become explicit unknown
        errors.append("retry_pending")

    raw_codes: list[str] = []
    qfq_codes: list[str] = []
    for row in lagging_rows:
        code = str(row.get("stock_code") or "")
        if not code:
            continue
        raw_latest = row.get("raw_latest")
        qfq_latest = row.get("qfq_latest")
        if raw_latest is None or str(raw_latest)[:10] < str(target_date):
            raw_codes.append(code)
        if qfq_latest is None or str(qfq_latest)[:10] < str(target_date):
            qfq_codes.append(code)
    health["lagging"].update({
        "raw_codes": raw_codes,
        "qfq_codes": qfq_codes,
        "truncated": (
            int(health["lagging"].get("stock_count") or 0) > len(lagging_rows)
            if not errors else None
        ),
    })
    health["errors"] = list(dict.fromkeys(errors))
    if errors:
        return health

    pending = bool(
        health["lagging"]["stock_count"]
        or health["retry"]["pending_count"]
    )
    health["pending"] = pending
    health["status"] = "degraded" if pending else "healthy"
    health["catch_up_status"] = "pending" if pending else "caught_up"
    if not pending:
        # checked_at is now backed by complete aggregate evidence, never last_success_at.
        health["last_caught_up_at"] = checked_at
    return health


def persist_business_health(sqlite: Any, health: dict[str, Any]) -> None:
    sqlite.execute(
        """INSERT INTO data_refresh_state (key, value, updated_at) VALUES (?, ?, ?)
           ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
        [
            HEALTH_STATE_KEY,
            json.dumps(health, ensure_ascii=False, default=str),
            health.get("checked_at") or datetime.now(UTC).isoformat(),
        ],
    )


def refresh_business_health(
    duck: Any,
    sqlite: Any,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Collect and durably publish one observation; persistence failure is not green."""
    health = collect_business_health(duck, sqlite, now=now)
    try:
        persist_business_health(sqlite, health)
    except Exception:  # noqa: BLE001 - caller must receive an honest failed result
        failed = dict(health)
        failed.update({"status": "unknown", "catch_up_status": "unknown", "pending": None})
        failed["errors"] = [*health.get("errors", []), "persistence"]
        return failed
    return health


def _watchdog_path() -> Path:
    override = os.environ.get("VD_WATCHDOG_LATEST_PATH")
    return Path(override) if override else WATCHDOG_LATEST_PATH


def _parse_watchdog_check_at(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("check_at is required")
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=CN_TZ)
    return parsed.astimezone(CN_TZ)


def read_watchdog_latest(*, now: datetime | None = None) -> dict[str, Any]:
    """Appraise the watchdog's latest JSON, treating stale/corrupt input as unknown."""
    result: dict[str, Any] = {
        "status": "unknown",
        "stale": None,
        "error": None,
        "check_at": None,
        "age_seconds": None,
        "last_report": None,
    }
    try:
        text = _watchdog_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        result["error"] = "report_missing"
        return result
    except OSError:
        result["error"] = "read_failed"
        return result
    try:
        report = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        result["error"] = "invalid_json"
        return result
    if not isinstance(report, dict):
        result["error"] = "invalid_report"
        return result
    if report.get("schema_version") != WATCHDOG_SCHEMA_VERSION:
        result["error"] = "unsupported_schema_version"
        return result
    required = {"schema_version", "check_at", "health", "issues", "action", "source"}
    if (
        not required <= set(report)
        or report.get("health") not in {"healthy", "degraded"}
        or not isinstance(report.get("issues"), list)
        or report.get("action") not in {None, "restart", "restart-failed"}
        or not isinstance(report.get("source"), str)
    ):
        result["error"] = "invalid_report"
        return result
    try:
        check_at = _parse_watchdog_check_at(report.get("check_at"))
    except (TypeError, ValueError):
        result["error"] = "invalid_report"
        return result
    current = cn_now(now)
    age_seconds = max((current - check_at).total_seconds(), 0.0)
    result.update({
        "stale": age_seconds > WATCHDOG_STALE_SECONDS,
        "check_at": report["check_at"],
        "age_seconds": age_seconds,
        "last_report": report,
    })
    if result["stale"]:
        result["error"] = "stale_report"
        return result
    result["status"] = report["health"]
    return result

