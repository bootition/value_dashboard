"""Durable business-data health and read-only watchdog report appraisal.

Process completion (``last_success_at``), business catch-up and the external
watchdog are intentionally different facts. Only aggregate raw/qfq/retry
evidence may advance ``last_caught_up_at``.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from app.core.financial_period import CN_TZ, cn_now
from app.core.update_parts.calendar import latest_expected_trading_date

HEALTH_STATE_KEY = "business_data_health"
HEALTH_SCHEMA_VERSION = 1
WATCHDOG_SCHEMA_VERSION = 1
WATCHDOG_LATEST_PATH = Path("data/logs/watchdog-latest.json")
WATCHDOG_STALE_SECONDS = 15 * 60
BUSINESS_HEALTH_STALE_SECONDS = 15 * 60
MAX_FUTURE_SKEW_SECONDS = 5.0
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
        "qfq": {
            "latest_date": None,
            "current_count": None,
            "lagging_count": None,
            "behind_raw_count": None,
        },
        "lagging": {
            "stock_count": None,
            "raw_codes": [],
            "qfq_codes": [],
            "qfq_behind_raw_codes": [],
            "limit": LAGGING_CODE_LIMIT,
            "truncated": None,
        },
        "retry": {"pending_count": None, "due_count": None, "price_pending_count": None},
        "pending": None,
        "pending_reasons": [],
        "last_caught_up_at": last_caught_up_at,
        "errors": list(errors or []),
        "stale": None,
        "observation_age_seconds": None,
        "last_observation": None,
    }


def _timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("timestamp is required")
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("persisted timestamps must include a timezone")
    return parsed.astimezone(UTC)


def _is_count(value: Any) -> bool:
    return type(value) is int and value >= 0


def _calendar_day(value: Any) -> date:
    if not isinstance(value, str):
        raise ValueError("calendar day must be a string")
    parsed = datetime.strptime(value, "%Y-%m-%d").date()
    if parsed.isoformat() != value:
        raise ValueError("calendar day must use naive producer format YYYY-MM-DD")
    return parsed


@dataclass(frozen=True)
class WatermarkFacts:
    latest: date | None
    current: int
    lagging: int

    def validate(self, *, active: int, target: date) -> None:
        if self.current + self.lagging != active:
            raise ValueError("current plus lagging must equal active universe")
        has_current_watermark = self.latest is not None and self.latest >= target
        if (self.current > 0) != has_current_watermark:
            raise ValueError("current count and latest watermark disagree")


@dataclass(frozen=True)
class LaggingSampleFacts:
    stock_count: int
    raw_codes: tuple[str, ...]
    qfq_codes: tuple[str, ...]
    qfq_behind_raw_codes: tuple[str, ...]
    truncated: bool

    def validate(
        self, *, raw_lagging: int, qfq_lagging: int, qfq_behind_raw: int,
    ) -> None:
        samples = (self.raw_codes, self.qfq_codes, self.qfq_behind_raw_codes)
        for codes in samples:
            if len(set(codes)) != len(codes) or any(not code or code.strip() != code for code in codes):
                raise ValueError("lagging samples must be unique non-empty trimmed stock codes")
        if not set(self.qfq_behind_raw_codes) <= set(self.qfq_codes):
            raise ValueError("behind-raw sample must be included in qfq lagging sample")
        union = set(self.raw_codes) | set(self.qfq_codes)
        if self.stock_count == 0:
            if union or self.truncated:
                raise ValueError("zero lagging stocks cannot have samples or truncation")
        else:
            if len(union) != min(self.stock_count, LAGGING_CODE_LIMIT):
                raise ValueError("lagging sample count disagrees with stock_count")
            if self.truncated != (self.stock_count > LAGGING_CODE_LIMIT):
                raise ValueError("lagging truncation marker disagrees with stock_count")
        domain_max = max(raw_lagging, qfq_lagging, qfq_behind_raw)
        domain_union_ceiling = raw_lagging + qfq_lagging + qfq_behind_raw
        if not domain_max <= self.stock_count <= domain_union_ceiling:
            raise ValueError("lagging stock_count disagrees with source-domain counts")
        if raw_lagging == 0 and self.raw_codes:
            raise ValueError("raw sample exists despite zero raw lagging stocks")
        if qfq_lagging + qfq_behind_raw == 0 and (
            self.qfq_codes or self.qfq_behind_raw_codes
        ):
            raise ValueError("qfq sample exists despite zero qfq lagging stocks")
        if qfq_behind_raw == 0 and self.qfq_behind_raw_codes:
            raise ValueError("behind-raw sample exists despite zero behind-raw count")
        if self.truncated:
            if len(self.raw_codes) > min(raw_lagging, LAGGING_CODE_LIMIT):
                raise ValueError("raw sample exceeds raw lagging count")
            # qfq_codes is sampled from qfq_target_lag ∪ qfq_behind_raw, so a
            # truncated sample cannot expose more codes than those source domains.
            if len(self.qfq_codes) > min(
                qfq_lagging + qfq_behind_raw, LAGGING_CODE_LIMIT,
            ):
                raise ValueError("truncated qfq sample exceeds qfq source counts")
            if len(self.qfq_behind_raw_codes) > min(qfq_behind_raw, LAGGING_CODE_LIMIT):
                raise ValueError("behind-raw sample exceeds its source count")
        else:
            if len(self.raw_codes) != raw_lagging:
                raise ValueError("complete raw sample must equal raw lagging count")
            if len(self.qfq_behind_raw_codes) != qfq_behind_raw:
                raise ValueError("complete behind-raw sample must equal its source count")
            if not (
                max(qfq_lagging, qfq_behind_raw)
                <= len(self.qfq_codes)
                <= qfq_lagging + qfq_behind_raw
            ):
                raise ValueError("complete qfq sample disagrees with qfq source counts")


def _validate_persisted_health(value: Any) -> datetime:
    """Validate shape and semantic consistency before trusting durable health."""
    top_required = {
        "schema_version", "status", "catch_up_status", "checked_at", "target_date",
        "active_count", "raw", "qfq", "lagging", "retry", "pending",
        "pending_reasons", "last_caught_up_at", "errors",
    }
    if not isinstance(value, dict) or not top_required <= set(value):
        raise ValueError("incomplete business health payload")
    if value["schema_version"] != HEALTH_SCHEMA_VERSION:
        raise ValueError("unsupported business health payload")
    status = value["status"]
    if not isinstance(status, str) or status not in {"healthy", "degraded", "unknown"}:
        raise ValueError("invalid business health status")
    checked_at = _timestamp(value["checked_at"])
    if value["catch_up_status"] not in {"caught_up", "pending", "unknown"}:
        raise ValueError("invalid catch-up status")
    if not isinstance(value["errors"], list) or not all(
        isinstance(error, str) for error in value["errors"]
    ):
        raise ValueError("invalid health errors")
    if not isinstance(value["pending_reasons"], list) or not all(
        isinstance(reason, str) for reason in value["pending_reasons"]
    ):
        raise ValueError("invalid pending reasons")
    raw = value["raw"]
    qfq = value["qfq"]
    lagging = value["lagging"]
    retry = value["retry"]
    if not isinstance(raw, dict) or not {"latest_date", "current_count", "lagging_count"} <= set(raw):
        raise ValueError("invalid raw watermark")
    if not isinstance(qfq, dict) or not {
        "latest_date", "current_count", "lagging_count", "behind_raw_count",
    } <= set(qfq):
        raise ValueError("invalid qfq watermark")
    if not isinstance(lagging, dict) or not {
        "stock_count", "raw_codes", "qfq_codes", "qfq_behind_raw_codes", "limit", "truncated",
    } <= set(lagging):
        raise ValueError("invalid lagging stocks")
    if not isinstance(retry, dict) or not {
        "pending_count", "due_count", "price_pending_count",
    } <= set(retry):
        raise ValueError("invalid retry facts")
    if lagging["limit"] != LAGGING_CODE_LIMIT:
        raise ValueError("invalid lagging sample limit")
    for key in ("raw_codes", "qfq_codes", "qfq_behind_raw_codes"):
        codes = lagging[key]
        if (
            not isinstance(codes, list)
            or len(codes) > LAGGING_CODE_LIMIT
            or not all(isinstance(code, str) for code in codes)
        ):
            raise ValueError("invalid lagging code sample")
    if lagging["truncated"] is not None and type(lagging["truncated"]) is not bool:
        raise ValueError("invalid lagging truncation marker")
    last_caught_up = value["last_caught_up_at"]
    if last_caught_up is not None:
        caught_up_at = _timestamp(last_caught_up)
        if (caught_up_at - checked_at).total_seconds() > MAX_FUTURE_SKEW_SECONDS:
            raise ValueError("last caught-up time is after its observation")

    expected = {
        "healthy": ("caught_up", False),
        "degraded": ("pending", True),
        "unknown": ("unknown", None),
    }[status]
    if (value["catch_up_status"], value["pending"]) != expected:
        raise ValueError("inconsistent business health status")
    if status == "unknown":
        if not value["errors"]:
            raise ValueError("unknown health requires an explicit reason")
        return checked_at

    counts = [
        value["active_count"], raw["current_count"], raw["lagging_count"],
        qfq["current_count"], qfq["lagging_count"], qfq["behind_raw_count"],
        lagging["stock_count"], retry["pending_count"], retry["due_count"],
        retry["price_pending_count"],
    ]
    if not all(_is_count(count) for count in counts) or value["active_count"] <= 0:
        raise ValueError("invalid health counts")
    active = value["active_count"]
    if (
        not isinstance(value["target_date"], str)
        or value["errors"]
        or any(count > active for count in counts)
        or raw["current_count"] + raw["lagging_count"] != active
        or qfq["current_count"] + qfq["lagging_count"] != active
        or retry["due_count"] > retry["pending_count"]
        or retry["price_pending_count"] > retry["pending_count"]
        or type(lagging["truncated"]) is not bool
    ):
        raise ValueError("inconsistent health evidence")
    target_day = _calendar_day(value["target_date"])
    for watermark in (raw, qfq):
        WatermarkFacts(
            latest=(
                _calendar_day(watermark["latest_date"])
                if watermark["latest_date"] is not None else None
            ),
            current=watermark["current_count"],
            lagging=watermark["lagging_count"],
        ).validate(active=active, target=target_day)
    LaggingSampleFacts(
        stock_count=lagging["stock_count"],
        raw_codes=tuple(lagging["raw_codes"]),
        qfq_codes=tuple(lagging["qfq_codes"]),
        qfq_behind_raw_codes=tuple(lagging["qfq_behind_raw_codes"]),
        truncated=lagging["truncated"],
    ).validate(
        raw_lagging=raw["lagging_count"],
        qfq_lagging=qfq["lagging_count"],
        qfq_behind_raw=qfq["behind_raw_count"],
    )
    pending_reasons = set(value["pending_reasons"])
    expected_reasons = set()
    if raw["lagging_count"]:
        expected_reasons.add("raw_target_lag")
    if qfq["lagging_count"]:
        expected_reasons.add("qfq_target_lag")
    if qfq["behind_raw_count"]:
        expected_reasons.add("qfq_behind_raw")
    if retry["pending_count"]:
        expected_reasons.add("retry_pending")
    if pending_reasons != expected_reasons:
        raise ValueError("pending reasons do not match evidence")
    if status == "healthy":
        if (
            expected_reasons
            or lagging["stock_count"]
            or last_caught_up is None
            or _timestamp(last_caught_up) != checked_at
        ):
            raise ValueError("healthy snapshot lacks complete catch-up evidence")
    elif not expected_reasons:
        raise ValueError("degraded snapshot needs pending evidence")
    return checked_at


def load_business_health(sqlite: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Restore only complete, fresh evidence; stale green stays history only."""
    value: Any = None
    try:
        rows = sqlite.query(
            "SELECT value FROM data_refresh_state WHERE key = ?",
            [HEALTH_STATE_KEY],
        )
        if not rows:
            return _unknown_health(errors=["no_persisted_evidence"])
        value = json.loads(rows[0].get("value") or "{}")
        checked_at = _validate_persisted_health(value)
        age_seconds = (cn_now(now).astimezone(UTC) - checked_at).total_seconds()
        if age_seconds < -MAX_FUTURE_SKEW_SECONDS:
            raise ValueError("persisted observation is too far in the future")
        age_seconds = max(age_seconds, 0.0)
        if age_seconds >= BUSINESS_HEALTH_STALE_SECONDS:
            stale = _unknown_health(
                checked_at=value["checked_at"],
                last_caught_up_at=value["last_caught_up_at"],
                errors=["stale_persisted_evidence"],
            )
            stale.update({
                "stale": True,
                "observation_age_seconds": age_seconds,
                "last_observation": value,
            })
            return stale
        fresh = dict(value)
        fresh.update({
            "stale": False,
            "observation_age_seconds": age_seconds,
            "last_observation": None,
        })
        return fresh
    except (json.JSONDecodeError, TypeError, ValueError, AttributeError, KeyError, OverflowError):
        checked_at = None
        last_caught_up_at = None
        current = cn_now(now).astimezone(UTC)
        if isinstance(value, dict):
            try:
                parsed_checked = _timestamp(value.get("checked_at"))
                if (parsed_checked - current).total_seconds() <= MAX_FUTURE_SKEW_SECONDS:
                    checked_at = value.get("checked_at")
            except (TypeError, ValueError, OverflowError):
                pass
            try:
                parsed_caught_up = _timestamp(value.get("last_caught_up_at"))
                if (parsed_caught_up - current).total_seconds() <= MAX_FUTURE_SKEW_SECONDS:
                    last_caught_up_at = value.get("last_caught_up_at")
            except (TypeError, ValueError, OverflowError):
                pass
        invalid = _unknown_health(
            checked_at=checked_at,
            last_caught_up_at=last_caught_up_at,
            errors=["invalid_persisted_evidence"],
        )
        invalid["last_observation"] = value if isinstance(value, dict) else None
        return invalid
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
    previous = load_business_health(sqlite, now=local_now)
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
                                                OR qfq.latest IS NULL OR qfq.latest < CAST(? AS DATE)
                                                OR qfq.latest < raw.latest) AS lagging_stock_count,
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
                              OR qfq.latest IS NULL OR qfq.latest < CAST(? AS DATE)
                              OR qfq.latest < raw.latest)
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
    qfq_behind_raw_codes: list[str] = []
    for row in lagging_rows:
        code = str(row.get("stock_code") or "")
        if not code:
            continue
        raw_latest = row.get("raw_latest")
        qfq_latest = row.get("qfq_latest")
        if raw_latest is None or str(raw_latest)[:10] < str(target_date):
            raw_codes.append(code)
        target_or_raw_lag = (
            qfq_latest is None
            or str(qfq_latest)[:10] < str(target_date)
            or (raw_latest is not None and str(qfq_latest)[:10] < str(raw_latest)[:10])
        )
        if target_or_raw_lag:
            qfq_codes.append(code)
        if (
            raw_latest is not None
            and (qfq_latest is None or str(qfq_latest)[:10] < str(raw_latest)[:10])
        ):
            qfq_behind_raw_codes.append(code)
    health["lagging"].update({
        "raw_codes": raw_codes,
        "qfq_codes": qfq_codes,
        "qfq_behind_raw_codes": qfq_behind_raw_codes,
        "truncated": (
            int(health["lagging"].get("stock_count") or 0) > len(lagging_rows)
            if not errors else None
        ),
    })
    health["errors"] = list(dict.fromkeys(errors))
    health.update({"stale": False, "observation_age_seconds": 0.0})
    if errors:
        return health

    pending = bool(
        health["lagging"]["stock_count"]
        or health["qfq"]["behind_raw_count"]
        or health["retry"]["pending_count"]
    )
    pending_reasons = []
    if health["raw"]["lagging_count"]:
        pending_reasons.append("raw_target_lag")
    if health["qfq"]["lagging_count"]:
        pending_reasons.append("qfq_target_lag")
    if health["qfq"]["behind_raw_count"]:
        pending_reasons.append("qfq_behind_raw")
    if health["retry"]["pending_count"]:
        pending_reasons.append("retry_pending")
    health["pending_reasons"] = pending_reasons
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
    except UnicodeError:
        result["error"] = "invalid_json"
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
    health = report.get("health")
    action = report.get("action")
    if (
        not required <= set(report)
        or not isinstance(health, str)
        or health not in {"healthy", "degraded"}
        or not isinstance(report.get("issues"), list)
        or not (action is None or isinstance(action, str))
        or action not in {None, "restart", "restart-failed"}
        or not isinstance(report.get("source"), str)
    ):
        result["error"] = "invalid_report"
        return result
    try:
        check_at = _parse_watchdog_check_at(report.get("check_at"))
    except (TypeError, ValueError, OverflowError):
        result["error"] = "invalid_report"
        return result
    current = cn_now(now)
    age_seconds = (current - check_at).total_seconds()
    if age_seconds < -MAX_FUTURE_SKEW_SECONDS:
        result["error"] = "invalid_report"
        return result
    # Small cross-process clock skew is fresh but has zero observed age; large
    # future timestamps above the explicit boundary are not current evidence.
    age_seconds = max(age_seconds, 0.0)
    result.update({
        "stale": age_seconds > WATCHDOG_STALE_SECONDS,
        "check_at": report["check_at"],
        "age_seconds": age_seconds,
        "last_report": report,
    })
    if result["stale"]:
        result["error"] = "stale_report"
        return result
    result["status"] = health
    return result
