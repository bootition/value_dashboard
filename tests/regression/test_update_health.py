"""Business catch-up needs durable price/retry evidence, not a green job flag."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.core.storage.duckdb_store import DuckDBStore
from app.core.storage.sqlite_store import SQLiteStore
from app.core.update_health import (
    HEALTH_STATE_KEY,
    collect_business_health,
    load_business_health,
    persist_business_health,
    read_watchdog_latest,
    refresh_business_health,
)

CN_TZ = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 11, 16, 0, tzinfo=CN_TZ)
TARGET = "2026-12-11"
parametrize = pytest.mark.parametrize


def _seed_prices(duck: DuckDBStore, *, qfq_lagging: bool = False) -> None:
    with duck.write_connection() as connection:
        connection.executemany(
            """INSERT INTO stock_meta (stock_code, name, exchange, is_listed, is_suspended)
               VALUES (?, ?, 'SZSE', TRUE, FALSE)""",
            [("000001", "平安银行"), ("000002", "万科A")],
        )
        for code in ("000001", "000002"):
            connection.execute(
                "INSERT INTO price_daily_raw (stock_code, trade_date, close) VALUES (?, ?, 10)",
                [code, TARGET],
            )
            connection.execute(
                "INSERT INTO price_daily_qfq (stock_code, trade_date, close) VALUES (?, ?, 10)",
                [code, "2026-12-10" if qfq_lagging and code == "000002" else TARGET],
            )


def _seed_calendar(sqlite: SQLiteStore) -> None:
    sqlite.execute("INSERT INTO trading_dates (trade_date) VALUES (?)", [TARGET])


def test_complete_aggregate_evidence_persists_real_caught_up_time(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
) -> None:
    _seed_calendar(sqlite_store)
    _seed_prices(duckdb_store)

    health = refresh_business_health(duckdb_store, sqlite_store, now=NOW)

    assert health["status"] == "healthy"
    assert health["catch_up_status"] == "caught_up"
    assert health["pending"] is False
    assert health["active_count"] == 2
    assert health["raw"]["lagging_count"] == 0
    assert health["qfq"]["lagging_count"] == 0
    assert health["retry"]["pending_count"] == 0
    assert health["last_caught_up_at"] == NOW.isoformat()
    # Recovery reads the durable observation, not a success timestamp from another table.
    assert load_business_health(sqlite_store, now=NOW) == health
    persisted = sqlite_store.query(
        "SELECT value FROM data_refresh_state WHERE key = ?", [HEALTH_STATE_KEY],
    )
    assert json.loads(persisted[0]["value"])["last_caught_up_at"] == NOW.isoformat()


def test_qfq_lag_and_retry_are_degraded_and_preserve_only_historical_caught_up(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
) -> None:
    _seed_calendar(sqlite_store)
    _seed_prices(duckdb_store)
    refresh_business_health(duckdb_store, sqlite_store, now=NOW)
    sqlite_store.execute(
        """INSERT INTO retry_list
               (stock_code, data_type, adapter, error, retry_count, max_retries, error_kind)
           VALUES ('000002', 'price_daily', 'fake', 'timeout', 0, 5, 'source_unavailable')"""
    )
    with duckdb_store.write_connection() as connection:
        connection.execute(
            "UPDATE price_daily_qfq SET trade_date = DATE '2026-12-10' WHERE stock_code = '000002'"
        )

    later = NOW + timedelta(minutes=5)
    health = refresh_business_health(duckdb_store, sqlite_store, now=later)

    assert health["status"] == "degraded"
    assert health["catch_up_status"] == "pending"
    assert health["pending"] is True
    assert health["raw"]["lagging_count"] == 0
    assert health["qfq"]["lagging_count"] == 1
    assert health["qfq"]["behind_raw_count"] == 1
    assert health["lagging"]["qfq_codes"] == ["000002"]
    assert health["retry"] == {"pending_count": 1, "due_count": 1, "price_pending_count": 1}
    assert health["last_caught_up_at"] == NOW.isoformat()
    assert health["last_caught_up_at"] != later.isoformat()


def test_missing_target_or_empty_store_is_unknown_never_fabricates_caught_up(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
) -> None:
    health = refresh_business_health(duckdb_store, sqlite_store, now=NOW)

    assert health["status"] == "unknown"
    assert health["catch_up_status"] == "unknown"
    assert health["pending"] is None
    assert health["last_caught_up_at"] is None
    assert "target_date" in health["errors"]
    assert health["active_count"] is None
    assert load_business_health(sqlite_store)["status"] == "unknown"


def test_query_failure_is_unknown_and_cannot_advance_last_caught_up(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_calendar(sqlite_store)
    _seed_prices(duckdb_store)
    refresh_business_health(duckdb_store, sqlite_store, now=NOW)

    def fail_query(*args, **kwargs):
        raise RuntimeError("temporary duckdb failure")

    monkeypatch.setattr(duckdb_store, "read_query", fail_query)
    later = NOW + timedelta(minutes=5)
    failed = collect_business_health(duckdb_store, sqlite_store, now=later)

    assert failed["status"] == "unknown"
    assert failed["catch_up_status"] == "unknown"
    assert failed["pending"] is None
    assert "price_watermark" in failed["errors"]
    assert failed["last_caught_up_at"] == NOW.isoformat()
    assert failed["last_caught_up_at"] != later.isoformat()


def test_incomplete_healthy_json_cannot_be_promoted_to_green(
    sqlite_store: SQLiteStore,
) -> None:
    persist_business_health(sqlite_store, {"schema_version": 1, "status": "healthy"})

    restored = load_business_health(sqlite_store, now=NOW)

    assert restored["status"] == "unknown"
    assert restored["errors"] == ["invalid_persisted_evidence"]
    assert restored["checked_at"] is None
    assert restored["last_observation"] == {"schema_version": 1, "status": "healthy"}


def test_stale_or_inconsistent_healthy_snapshot_is_history_not_current_green(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
) -> None:
    _seed_calendar(sqlite_store)
    _seed_prices(duckdb_store)
    healthy = refresh_business_health(duckdb_store, sqlite_store, now=NOW)

    stale = load_business_health(sqlite_store, now=NOW + timedelta(minutes=16))

    assert stale["status"] == "unknown"
    assert stale["stale"] is True
    assert stale["errors"] == ["stale_persisted_evidence"]
    assert stale["checked_at"] == NOW.isoformat()
    assert stale["last_caught_up_at"] == NOW.isoformat()
    assert stale["last_observation"]["status"] == "healthy"

    inconsistent = dict(healthy)
    inconsistent["retry"] = {"pending_count": 2, "due_count": 0, "price_pending_count": 0}
    persist_business_health(sqlite_store, inconsistent)
    invalid = load_business_health(sqlite_store, now=NOW)
    assert invalid["status"] == "unknown"
    assert invalid["errors"] == ["invalid_persisted_evidence"]

@parametrize("age_seconds", [900, 900.001])
def test_business_observation_is_stale_at_the_declared_boundary(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore, age_seconds: float,
) -> None:
    _seed_calendar(sqlite_store)
    _seed_prices(duckdb_store)
    refresh_business_health(duckdb_store, sqlite_store, now=NOW)

    stale = load_business_health(sqlite_store, now=NOW + timedelta(seconds=age_seconds))

    assert stale["status"] == "unknown"
    assert stale["stale"] is True
    assert stale["observation_age_seconds"] == age_seconds
    assert stale["last_caught_up_at"] == NOW.isoformat()


def test_business_observation_just_inside_boundary_is_still_valid(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
) -> None:
    _seed_calendar(sqlite_store)
    _seed_prices(duckdb_store)
    refresh_business_health(duckdb_store, sqlite_store, now=NOW)

    fresh = load_business_health(sqlite_store, now=NOW + timedelta(seconds=899.999))

    assert fresh["status"] == "healthy"
    assert fresh["stale"] is False
    assert fresh["last_observation"] is None


def test_invalid_date_watermark_and_lagging_sample_shapes_are_historical_only(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
) -> None:
    _seed_calendar(sqlite_store)
    _seed_prices(duckdb_store)
    healthy = refresh_business_health(duckdb_store, sqlite_store, now=NOW)

    def missing_raw_watermark(value: dict) -> None:
        value["raw"]["latest_date"] = None

    def malformed_target(value: dict) -> None:
        value["target_date"] = "definitely-not-a-day"

    def impossible_sample(value: dict) -> None:
        value["lagging"].update({
            "stock_count": 0, "qfq_codes": ["000001", "000001", "000001"], "truncated": True,
        })

    for corrupt in (missing_raw_watermark, malformed_target, impossible_sample):
        candidate = deepcopy(healthy)
        corrupt(candidate)
        persist_business_health(sqlite_store, candidate)
        restored = load_business_health(sqlite_store, now=NOW)
        assert restored["status"] == "unknown", corrupt.__name__
        assert restored["errors"] == ["invalid_persisted_evidence"], corrupt.__name__
        assert restored["last_caught_up_at"] == NOW.isoformat(), corrupt.__name__
        assert restored["last_observation"]["status"] == "healthy", corrupt.__name__


def test_domain_counts_must_agree_with_union_samples_and_pending_state(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
) -> None:
    _seed_calendar(sqlite_store)
    _seed_prices(duckdb_store)
    healthy = refresh_business_health(duckdb_store, sqlite_store, now=NOW)

    no_raw_but_empty_union = deepcopy(healthy)
    no_raw_but_empty_union.update({
        "status": "degraded", "catch_up_status": "pending", "pending": True,
        "pending_reasons": ["raw_target_lag"],
    })
    no_raw_but_empty_union["raw"] = {
        "latest_date": None, "current_count": 0, "lagging_count": 2,
    }

    behind_raw_but_empty_union = deepcopy(healthy)
    behind_raw_but_empty_union.update({
        "status": "degraded", "catch_up_status": "pending", "pending": True,
        "pending_reasons": ["qfq_behind_raw"],
    })
    behind_raw_but_empty_union["qfq"]["behind_raw_count"] = 1

    for candidate in (no_raw_but_empty_union, behind_raw_but_empty_union):
        persist_business_health(sqlite_store, candidate)
        restored = load_business_health(sqlite_store, now=NOW)
        assert restored["status"] == "unknown"
        assert restored["errors"] == ["invalid_persisted_evidence"]
        assert restored["last_caught_up_at"] == NOW.isoformat()
        assert restored["last_observation"]["status"] == "degraded"


def _degraded_lagging_payload(
    healthy: dict,
    *,
    raw: dict,
    qfq: dict,
    lagging: dict,
    pending_reasons: list[str],
) -> dict:
    """改写真实健康快照，得到只差样本证据的合成 degraded 观测。"""
    candidate = deepcopy(healthy)
    candidate.update({
        "status": "degraded", "catch_up_status": "pending", "pending": True,
        "active_count": 100, "pending_reasons": pending_reasons,
    })
    candidate["raw"] = raw
    candidate["qfq"] = qfq
    candidate["lagging"] = lagging
    return candidate


def test_truncated_qfq_sample_cannot_exceed_its_source_domains(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
) -> None:
    """I4 反例：截断分支曾漏掉 qfq_codes 上界，20 个 raw 码可全被说成 qfq 滞后。

    qfq_codes 来自 qfq_target_lag ∪ qfq_behind_raw，因此截断样本也必须满足
    len(qfq_codes) <= min(qfq_lagging + qfq_behind_raw, 20)；本观测 qfq 来源域合计
    只有 1 个码，却声称 20 个码 qfq 滞后，真实 loader 必须判为无效并保留历史观测。
    """
    _seed_calendar(sqlite_store)
    _seed_prices(duckdb_store)
    healthy = refresh_business_health(duckdb_store, sqlite_store, now=NOW)
    codes = [f"{index:06d}" for index in range(1, 21)]

    over_broad = _degraded_lagging_payload(
        healthy,
        raw={"latest_date": TARGET, "current_count": 80, "lagging_count": 20},
        qfq={
            "latest_date": TARGET, "current_count": 99,
            "lagging_count": 1, "behind_raw_count": 0,
        },
        lagging={
            "stock_count": 21, "raw_codes": codes, "qfq_codes": list(codes),
            "qfq_behind_raw_codes": [], "limit": 20, "truncated": True,
        },
        pending_reasons=["raw_target_lag", "qfq_target_lag"],
    )
    persist_business_health(sqlite_store, over_broad)

    restored = load_business_health(sqlite_store, now=NOW)

    assert restored["status"] == "unknown"
    assert restored["errors"] == ["invalid_persisted_evidence"]
    assert restored["checked_at"] == NOW.isoformat()
    assert restored["last_caught_up_at"] == NOW.isoformat()
    assert restored["last_observation"] == over_broad


def test_truncated_same_code_overlap_stays_valid_degraded(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
) -> None:
    """上界只能按并集判，不能退化成 sum 强等：同一码可同时属于 qfq 两个来源域。"""
    _seed_calendar(sqlite_store)
    _seed_prices(duckdb_store)
    healthy = refresh_business_health(duckdb_store, sqlite_store, now=NOW)
    codes = [f"{index:06d}" for index in range(1, 21)]

    overlapped = _degraded_lagging_payload(
        healthy,
        raw={"latest_date": TARGET, "current_count": 80, "lagging_count": 20},
        qfq={
            "latest_date": TARGET, "current_count": 98,
            "lagging_count": 2, "behind_raw_count": 2,
        },
        lagging={
            "stock_count": 21, "raw_codes": codes,
            "qfq_codes": codes[:2], "qfq_behind_raw_codes": [codes[1]],
            "limit": 20, "truncated": True,
        },
        pending_reasons=["raw_target_lag", "qfq_target_lag", "qfq_behind_raw"],
    )
    persist_business_health(sqlite_store, overlapped)

    restored = load_business_health(sqlite_store, now=NOW)

    assert restored["status"] == "degraded"
    assert restored["catch_up_status"] == "pending"
    assert restored["pending"] is True
    assert restored["errors"] == []
    assert restored["stale"] is False
    assert restored["last_observation"] is None


def test_raw_sample_over_report_is_rejected_in_both_sample_modes(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
) -> None:
    """既有 raw 校验保持不变：完整/截断两种样本模式都不得多报 raw 滞后码。"""
    _seed_calendar(sqlite_store)
    _seed_prices(duckdb_store)
    healthy = refresh_business_health(duckdb_store, sqlite_store, now=NOW)
    codes = [f"{index:06d}" for index in range(1, 21)]

    complete = _degraded_lagging_payload(
        healthy,
        raw={"latest_date": TARGET, "current_count": 99, "lagging_count": 1},
        qfq={
            "latest_date": TARGET, "current_count": 98,
            "lagging_count": 2, "behind_raw_count": 0,
        },
        lagging={
            "stock_count": 2, "raw_codes": codes[:2], "qfq_codes": codes[:2],
            "qfq_behind_raw_codes": [], "limit": 20, "truncated": False,
        },
        pending_reasons=["raw_target_lag", "qfq_target_lag"],
    )
    truncated = _degraded_lagging_payload(
        healthy,
        raw={"latest_date": TARGET, "current_count": 98, "lagging_count": 2},
        qfq={
            "latest_date": TARGET, "current_count": 80,
            "lagging_count": 20, "behind_raw_count": 0,
        },
        lagging={
            "stock_count": 21, "raw_codes": codes[:3], "qfq_codes": list(codes),
            "qfq_behind_raw_codes": [], "limit": 20, "truncated": True,
        },
        pending_reasons=["raw_target_lag", "qfq_target_lag"],
    )

    for candidate in (complete, truncated):
        persist_business_health(sqlite_store, candidate)
        restored = load_business_health(sqlite_store, now=NOW)
        assert restored["status"] == "unknown"
        assert restored["errors"] == ["invalid_persisted_evidence"]
        assert restored["last_observation"] == candidate


def test_overlapping_raw_qfq_lag_is_a_valid_deduplicated_degraded_snapshot(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
) -> None:
    _seed_calendar(sqlite_store)
    _seed_prices(duckdb_store)
    with duckdb_store.write_connection() as connection:
        connection.execute(
            "UPDATE price_daily_raw SET trade_date = DATE '2026-12-10' WHERE stock_code = '000002'"
        )
        connection.execute(
            "UPDATE price_daily_qfq SET trade_date = DATE '2026-12-09' WHERE stock_code = '000002'"
        )

    produced = refresh_business_health(duckdb_store, sqlite_store, now=NOW)
    restored = load_business_health(sqlite_store, now=NOW)

    assert produced["status"] == "degraded"
    assert produced["raw"]["lagging_count"] == 1
    assert produced["qfq"]["lagging_count"] == 1
    assert produced["qfq"]["behind_raw_count"] == 1
    assert produced["lagging"]["stock_count"] == 1
    assert produced["lagging"]["raw_codes"] == ["000002"]
    assert produced["lagging"]["qfq_codes"] == ["000002"]
    assert produced["lagging"]["qfq_behind_raw_codes"] == ["000002"]
    assert produced["pending_reasons"] == [
        "raw_target_lag", "qfq_target_lag", "qfq_behind_raw",
    ]
    assert restored["status"] == "degraded"
    assert restored["pending"] is True


def test_qfq_behind_raw_alone_is_pending_even_when_target_lags_are_zero(
    duckdb_store: DuckDBStore, sqlite_store: SQLiteStore,
) -> None:
    _seed_calendar(sqlite_store)
    _seed_prices(duckdb_store)
    healthy = refresh_business_health(duckdb_store, sqlite_store, now=NOW)
    with duckdb_store.write_connection() as connection:
        connection.execute(
            "UPDATE price_daily_raw SET trade_date = DATE '2026-12-12' WHERE stock_code = '000002'"
        )

    later = NOW + timedelta(minutes=5)
    health = refresh_business_health(duckdb_store, sqlite_store, now=later)

    assert health["raw"]["lagging_count"] == 0
    assert health["qfq"]["lagging_count"] == 0
    assert health["qfq"]["behind_raw_count"] == 1
    assert health["lagging"]["stock_count"] == 1
    assert health["lagging"]["qfq_codes"] == ["000002"]
    assert health["lagging"]["qfq_behind_raw_codes"] == ["000002"]
    assert health["status"] == "degraded"
    assert health["pending_reasons"] == ["qfq_behind_raw"]
    assert health["last_caught_up_at"] == healthy["last_caught_up_at"]
    assert health["last_caught_up_at"] != later.isoformat()


def _write_watchdog(path: Path, *, check_at: str, health: str = "healthy") -> None:
    path.write_text(json.dumps({
        "schema_version": 1,
        "check_at": check_at,
        "health": health,
        "issues": [] if health == "healthy" else [{"name": "heartbeat", "status": "FAIL"}],
        "action": None,
        "source": "watch_service.py",
    }), encoding="utf-8")


def test_fresh_watchdog_report_preserves_health_and_original_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "watchdog-latest.json"
    monkeypatch.setenv("VD_WATCHDOG_LATEST_PATH", str(path))
    _write_watchdog(path, check_at="2026-12-13 12:19:00")

    now = datetime(2026, 12, 13, 12, 20, tzinfo=CN_TZ)
    result = read_watchdog_latest(now=now)

    assert result["status"] == "healthy"
    assert result["stale"] is False
    assert result["error"] is None
    assert result["check_at"] == "2026-12-13 12:19:00"
    assert result["age_seconds"] == 60
    assert result["last_report"]["source"] == "watch_service.py"


def test_stale_healthy_watchdog_is_unknown_but_keeps_historical_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "watchdog-latest.json"
    monkeypatch.setenv("VD_WATCHDOG_LATEST_PATH", str(path))
    _write_watchdog(path, check_at="2026-12-13 12:00:00")

    now = datetime(2026, 12, 13, 12, 20, tzinfo=CN_TZ)
    result = read_watchdog_latest(now=now)

    assert result["status"] == "unknown"
    assert result["stale"] is True
    assert result["error"] == "stale_report"
    assert result["last_report"]["health"] == "healthy"

@parametrize(
    ("payload", "error"),
    [("{bad json", "invalid_json"), ('{"schema_version": 999}', "unsupported_schema_version")],
)
def test_bad_watchdog_payload_is_explicit_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: str, error: str,
) -> None:
    path = tmp_path / "watchdog-latest.json"
    monkeypatch.setenv("VD_WATCHDOG_LATEST_PATH", str(path))
    path.write_text(payload, encoding="utf-8")

    result = read_watchdog_latest()

    assert result["status"] == "unknown"
    assert result["stale"] is None
    assert result["error"] == error
    assert result["last_report"] is None


def test_missing_watchdog_report_is_compatible_and_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VD_WATCHDOG_LATEST_PATH", str(tmp_path / "absent.json"))

    result = read_watchdog_latest()

    assert result == {
        "status": "unknown", "stale": None, "error": "report_missing",
        "check_at": None, "age_seconds": None, "last_report": None,
    }


def test_unhashable_watchdog_enums_are_invalid_report_not_reader_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "watchdog-latest.json"
    monkeypatch.setenv("VD_WATCHDOG_LATEST_PATH", str(path))
    for field in ("health", "action"):
        report = {
            "schema_version": 1, "check_at": "2026-12-13 12:19:00",
            "health": "healthy", "issues": [], "action": None,
            "source": "watch_service.py", field: [],
        }
        path.write_text(json.dumps(report), encoding="utf-8")
        result = read_watchdog_latest()
        assert result["status"] == "unknown", field
        assert result["error"] == "invalid_report", field


def test_watchdog_timezone_underflow_is_invalid_report_not_reader_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "watchdog-latest.json"
    monkeypatch.setenv("VD_WATCHDOG_LATEST_PATH", str(path))
    path.write_text(json.dumps({
        "schema_version": 1, "check_at": "0001-01-01T00:00:00+14:00",
        "health": "healthy", "issues": [], "action": None,
        "source": "watch_service.py",
    }), encoding="utf-8")

    result = read_watchdog_latest()

    assert result["status"] == "unknown"
    assert result["error"] == "invalid_report"
    assert result["last_report"] is None


def test_watchdog_future_clock_skew_has_explicit_bounded_tolerance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "watchdog-latest.json"
    monkeypatch.setenv("VD_WATCHDOG_LATEST_PATH", str(path))
    now = datetime(2026, 12, 13, 12, 20, tzinfo=CN_TZ)
    for check_at in ("2026-12-13 12:20:01", "2026-12-13 12:20:05"):
        _write_watchdog(path, check_at=check_at)
        result = read_watchdog_latest(now=now)
        assert result["status"] == "healthy"
        assert result["stale"] is False
        assert result["age_seconds"] == 0
    for check_at in ("2026-12-13 12:20:05.001000", "2099-01-01 00:00:00"):
        _write_watchdog(path, check_at=check_at)
        result = read_watchdog_latest(now=now)
        assert result["status"] == "unknown"
        assert result["error"] == "invalid_report"
        assert result["last_report"] is None


def test_data_status_overlay_exposes_recovered_health_and_watchdog(
    sqlite_store: SQLiteStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.web.api.data_status import _with_operational_health

    monkeypatch.setenv("VD_WATCHDOG_LATEST_PATH", str(tmp_path / "absent.json"))
    monkeypatch.setattr(sqlite_store, "query", lambda *args, **kwargs: [])

    summary = _with_operational_health({"last_update_status": "success"}, sqlite_store)

    assert summary["last_update_status"] == "success"
    assert summary["data_health"]["status"] == "unknown"
    assert summary["data_health"]["errors"] == ["no_persisted_evidence"]
    assert summary["watchdog"]["status"] == "unknown"
    assert summary["watchdog"]["error"] == "report_missing"
