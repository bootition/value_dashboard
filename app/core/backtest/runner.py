"""Runnable entry helpers for the research backtest engine.

This module is a thin orchestration wrapper only: it does not relax or duplicate
any PIT / history / verdict gate.  All gates stay in ``run_backtest`` and the
individual engines.

Output written by :func:`run_definition_on_data` is the complete run record
(definition, hashes, verdict, payload, audit), suitable for external review.
"""
from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from contextlib import suppress
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from app.core.backtest import run_backtest
from app.core.backtest.contracts import BacktestError
from app.core.backtest.db_source import from_backtest_db
from app.core.backtest.staging import from_backtest_staging


def _write_json(path: str | Path, value: Any) -> None:
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )


def run_definition_on_data(
    definition: Mapping[str, Any],
    data: Any,
    *,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run one definition on an already-built BacktestData and optionally write JSON."""
    result = run_backtest(definition, data)
    if out_path is not None:
        _write_json(out_path, result)
    return result


def load_stock_codes(path: str | Path) -> list[str]:
    """Read a JSON list of codes (or ``{"stock_codes": [...]}`` / ``{"codes": [...]}``)."""
    source = Path(path).expanduser()
    raw = json.loads(source.read_text(encoding="utf-8"))
    if isinstance(raw, Mapping):
        raw = raw.get("stock_codes", raw.get("codes"))
    if not isinstance(raw, Iterable) or isinstance(raw, (str, bytes, Mapping)):
        raise BacktestError(f"stock codes file must be a JSON list: {source}")
    codes = [str(x) for x in raw if str(x)]
    if not codes:
        raise BacktestError(f"stock codes file is empty: {source}")
    return sorted(set(codes))


def _as_day(value: Any) -> date | None:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def default_price_window(definition: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """Infer the price/status load window needed by a definition.

    Loading the entire 1990–2026 price table for a 2016–2024 A/B would include
    pre-2015 rows whose per-stock ST/halt status is not collected yet; the
    engine (correctly) then treats the whole stock window as status-unknown and
    all A/B become U.  The price window is derived from the definition so only
    the relevant years are loaded.  This does not relax any state gate: any
    unknown status inside the loaded window still yields U.
    """
    mode = str(definition.get("mode") or "research_ab")
    formation = definition.get("formation") or {}
    earliest: date | None = None
    latest: date | None = None
    holding = 250
    with suppress(TypeError, ValueError):
        holding = int(formation.get("holding_days") or holding)
    if mode in ("research_ab", "industry_panel"):
        dates = formation.get("dates")
        if isinstance(dates, list) and dates:
            parsed = [d for d in (_as_day(x) for x in dates) if d is not None]
            if parsed:
                earliest, latest = min(parsed), max(parsed)
        elif formation.get("start") or formation.get("end"):
            earliest = _as_day(formation.get("start"))
            latest = _as_day(formation.get("end")) or earliest
        if mode == "industry_panel":
            panel = definition.get("panel") or {}
            as_of = _as_day(panel.get("as_of")) or latest
            market = definition.get("market") or {}
            with suppress(TypeError, ValueError):
                lookback = max(1, int(market.get("lookback_years") or 5))
            if as_of is not None:
                return (as_of - timedelta(days=lookback * 366 + 30)).isoformat(), as_of.isoformat()
            return None, None
    elif mode == "portfolio":
        portfolio = definition.get("portfolio") or {}
        earliest = _as_day(portfolio.get("start_date"))
        latest = _as_day(portfolio.get("end_date")) or earliest
    if earliest is None:
        return None, None
    load_from = date(earliest.year - 1, 1, 1)
    load_to = latest + timedelta(days=max(370, holding * 2 + 30))
    return load_from.isoformat(), load_to.isoformat()


def _prepare_definition_run(
    definition_path: str | Path,
    *,
    stock_codes_path: str | Path | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    price_from: str | None = None,
    price_to: str | None = None,
    benchmark_id: str | None = None,
) -> tuple[dict[str, Any], list[str] | None, str | None, str | None, dict[str, Any]]:
    """Shared definition loading + CLI override/load-window preparation."""
    definition_file = Path(definition_path).expanduser()
    if not definition_file.is_file():
        raise BacktestError(f"definition file not found: {definition_file}")
    try:
        definition = json.loads(definition_file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BacktestError(f"definition JSON is invalid: {definition_file}: {exc}") from exc
    if not isinstance(definition, dict):
        raise BacktestError("definition JSON must be an object")
    definition = dict(definition)

    formation = dict(definition.get("formation") or {})
    if date_from or date_to:
        if isinstance(formation.get("dates"), list):
            dates = list(formation["dates"])
            if date_from:
                dates = [d for d in dates if str(d) >= date_from]
            if date_to:
                dates = [d for d in dates if str(d) <= date_to]
            formation["dates"] = dates
        else:
            if date_from:
                formation["start"] = date_from
            if date_to:
                formation["end"] = date_to
    if formation:
        definition["formation"] = formation
    if benchmark_id:
        definition["benchmark_id"] = benchmark_id

    codes: list[str] | None = None
    if stock_codes_path is not None:
        codes = load_stock_codes(stock_codes_path)

    auto_from, auto_to = default_price_window(definition)
    # ``date_from/date_to`` are research-formation overrides (and also narrow the
    # load window); ``price_from/price_to`` only narrow/extend the loaded
    # price/status window without changing the definition's formation dates.
    load_from = price_from or date_from or auto_from
    load_to = price_to or date_to or auto_to
    price_window = {
        "date_from": load_from, "date_to": load_to,
        "inferred": not (price_from or date_from) and not (price_to or date_to),
        "price_override_only": bool(price_from or price_to) and not (date_from or date_to),
    }
    return definition, codes, load_from, load_to, price_window


def _envelope(
    definition: Mapping[str, Any],
    data: Any,
    *,
    price_window: dict[str, Any],
    out_path: str | Path | None,
) -> dict[str, Any]:
    result = run_definition_on_data(definition, data, out_path=out_path)
    return {
        "result": result,
        "price_window": price_window,
        "staging_warnings": list(data.staging_warnings),
        "staging_manifest": data.staging_manifest(),
    }


def run_definition_from_staging(
    definition_path: str | Path,
    staging_dir: str | Path,
    *,
    stock_codes_path: str | Path | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    price_from: str | None = None,
    price_to: str | None = None,
    benchmark_id: str | None = None,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    """Load a committed/staged definition + parquet staging and run the engine.

    Returns an envelope::

        {"result": <run record>, "staging_warnings": [...], "staging_manifest": {...}}

    ``out_path`` receives only the run record (same shape as ``run_backtest``).
    CLI overrides are applied to the in-memory definition and recorded in the run.
    """
    definition, codes, load_from, load_to, price_window = _prepare_definition_run(
        definition_path,
        stock_codes_path=stock_codes_path,
        date_from=date_from,
        date_to=date_to,
        price_from=price_from,
        price_to=price_to,
        benchmark_id=benchmark_id,
    )
    root = Path(staging_dir).expanduser().resolve()
    if not root.is_dir():
        raise BacktestError(f"staging dir not found: {root}")
    financial = root / "financial.parquet"
    if not financial.is_file():
        raise BacktestError(f"financial.parquet not found under staging dir: {root}")
    data = from_backtest_staging(
        root,
        financial_path=financial,
        stock_codes=codes,
        date_from=load_from,
        date_to=load_to,
        benchmark_id=str(definition.get("benchmark_id") or "000300"),
    )
    return _envelope(definition, data, price_window=price_window, out_path=out_path)


def run_definition_from_db(
    definition_path: str | Path,
    db_path: str | Path,
    *,
    stock_codes_path: str | Path | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    price_from: str | None = None,
    price_to: str | None = None,
    benchmark_id: str | None = None,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    """Run a definition reading ``backtest.*`` from the formal DuckDB (read-only).

    Same parameters, overrides and return envelope as
    :func:`run_definition_from_staging`; only the data source differs
    (``from_backtest_db`` instead of ``from_backtest_staging``).  ``out_path``
    still receives only the run record; the DB/staging provenance lives in the
    returned ``staging_manifest``.
    """
    definition, codes, load_from, load_to, price_window = _prepare_definition_run(
        definition_path,
        stock_codes_path=stock_codes_path,
        date_from=date_from,
        date_to=date_to,
        price_from=price_from,
        price_to=price_to,
        benchmark_id=benchmark_id,
    )
    db_file = Path(db_path).expanduser()
    if not db_file.exists() or not db_file.is_file():
        raise BacktestError(f"backtest DB not found: {db_file}")
    data = from_backtest_db(
        db_file,
        stock_codes=codes,
        date_from=load_from,
        date_to=load_to,
        benchmark_id=str(definition.get("benchmark_id") or "000300"),
    )
    return _envelope(definition, data, price_window=price_window, out_path=out_path)
