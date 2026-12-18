"""回测数据适配协议 + 内存合成数据实现。

``BacktestData`` 是 engine 与真实数据之间的唯一边界。真实 staging 适配见 ``staging.py``；
本文件不读正式库、不依赖 schema。

PIT 纪律：
- ``financial_at`` / ``industry_as_of`` / ``total_shares_at`` 的 ``cutoff`` 为 None 时，
  默认抛 ``FutureDataError``；只有显式 ``allow_latest=True``（L 模式/描述性）才允许取最新值。
- ``certified_only=True`` 时只返回认证观测；用于 P 模式。
"""

from __future__ import annotations

import abc
import datetime as dt
import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

from app.core.backtest.contracts import (
    LATEST_ONLY_DERIVED_FIELDS,
    LATEST_ONLY_DERIVED_SOURCE,
    BenchmarkPoint,
    CorporateActionEvent,
    DataContractError,
    FinancialObservation,
    FutureDataError,
    IndustryObservation,
    PriceBar,
    SecurityInfo,
    ShareObservation,
    TerminalInfo,
    TradingCalendar,
    as_date,
    as_datetime,
    canonicalize,
    stable_hash,
)


def _snapshot_item_json(value: Any) -> str:
    """Canonical JSON for one item (small); identical to stable_hash's encoding."""
    return json.dumps(
        canonicalize(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


def _snapshot_stream_list(h: Any, items: Iterable[Any]) -> None:
    h.update(b"[")
    first = True
    for item in items:
        if not first:
            h.update(b",")
        first = False
        h.update(_snapshot_item_json(item).encode("utf-8"))
    h.update(b"]")


def _snapshot_stream_map(h: Any, items: Iterable[tuple[str, Any]], *, lists: bool) -> None:
    h.update(b"{")
    first = True
    for key, value in sorted(((str(k), v) for k, v in items), key=lambda kv: kv[0]):
        if not first:
            h.update(b",")
        first = False
        h.update(_snapshot_item_json(key).encode("utf-8"))
        h.update(b":")
        if lists:
            _snapshot_stream_list(h, value)
        else:
            h.update(_snapshot_item_json(value).encode("utf-8"))
    h.update(b"}")


class BacktestData(abc.ABC):
    """数据适配协议（结构化 Python 记录；实现可来自 parquet/staging/DB 只读导出）。"""

    @abc.abstractmethod
    def trading_dates(self) -> list[dt.date]:
        raise NotImplementedError

    @abc.abstractmethod
    def securities(self) -> list[SecurityInfo]:
        raise NotImplementedError

    @abc.abstractmethod
    def price_bar(self, stock_code: str, day: dt.date) -> PriceBar | None:
        raise NotImplementedError

    @abc.abstractmethod
    def price_bars(
        self, stock_code: str, start: dt.date | None = None, end: dt.date | None = None
    ) -> list[PriceBar]:
        raise NotImplementedError

    @abc.abstractmethod
    def corporate_actions(self, stock_code: str | None = None) -> list[CorporateActionEvent]:
        raise NotImplementedError

    @abc.abstractmethod
    def terminal(self, stock_code: str) -> TerminalInfo | None:
        raise NotImplementedError

    @abc.abstractmethod
    def financial_at(
        self,
        stock_code: str,
        report_date: dt.date,
        cutoff: dt.datetime | None,
        *,
        fields: Iterable[str] | None = None,
        certified_only: bool = False,
        allow_latest: bool = False,
        observation_kinds: Iterable[str] | None = None,
    ) -> dict[str, FinancialObservation]:
        raise NotImplementedError

    @abc.abstractmethod
    def industry_as_of(
        self,
        stock_code: str,
        cutoff: dt.datetime | None,
        *,
        taxonomy: str,
        level: str = "L1",
        certified_only: bool = False,
        allow_latest: bool = False,
    ) -> IndustryObservation | None:
        raise NotImplementedError

    @abc.abstractmethod
    def total_shares_at(
        self,
        stock_code: str,
        cutoff: dt.datetime | None,
        *,
        allow_latest: bool = False,
    ) -> ShareObservation | None:
        raise NotImplementedError

    def annual_metric_supplement_for(
        self,
        stock_code: str,
        target_year: int,
        cutoff: dt.datetime | None,
    ) -> list[dict[str, Any]]:
        """Optional derived annual metric supplement available at cutoff.

        Default: none.  Synthetic/Staging implementations return records only
        when explicitly loaded, so canonical runs are unchanged.
        """
        return []

    def latest_only_derived_observations(
        self, stock_code: str, report_date: dt.date
    ) -> list[FinancialObservation]:
        """L-only derived (not_mapped) observations; default none.

        Kept OUTSIDE the PIT snapshot/ledger; only ``allow_latest`` reads may
        merge them for latest-restated descriptive panels.
        """
        return []

    def latest_only_derived_manifest(self) -> dict[str, Any]:
        return {"present": False, "n_rows": 0}

    def annual_metric_supplement_manifest(self) -> dict[str, Any]:
        return {"present": False, "n_rows": 0}

    @abc.abstractmethod
    def benchmark_points(
        self, benchmark_id: str, start: dt.date | None = None, end: dt.date | None = None
    ) -> list[BenchmarkPoint]:
        raise NotImplementedError

    @abc.abstractmethod
    def snapshot_payload(self) -> dict[str, Any]:
        raise NotImplementedError

    def calendar(self) -> TradingCalendar:
        return TradingCalendar(tuple(self.trading_dates()))

    def snapshot_hash(self) -> str:
        return stable_hash(self.snapshot_payload())

    def snapshot_manifest(self) -> dict[str, Any]:
        payload = self.snapshot_payload()
        return {
            "snapshot_hash": stable_hash(payload),
            "counts": {
                "trading_dates": len(payload.get("trading_dates", [])),
                "securities": len(payload.get("securities", [])),
                "prices": sum(len(v) for v in payload.get("prices", {}).values()),
                "corporate_actions": len(payload.get("corporate_actions", [])),
                "terminals": len(payload.get("terminals", {})),
                "financial_observations": len(payload.get("financial_observations", [])),
                "industry_observations": len(payload.get("industry_observations", [])),
                "share_observations": len(payload.get("share_observations", [])),
                "benchmark_points": sum(len(v) for v in payload.get("benchmarks", {}).values()),
            },
        }


def _sorted_records(records: Iterable[Any], key: Any) -> list[Any]:
    return sorted(list(records), key=key)


class SyntheticBacktestData(BacktestData):
    """纯内存数据集：由记录列表构造；用于 tests、demo 和可复现实验。

    记录可为 dataclass（见 contracts.py）。构造时按不可变事实排序并校验；任何写操作都不碰正式库。
    """

    def __init__(
        self,
        *,
        calendar: Iterable[dt.date] | TradingCalendar,
        securities: Iterable[SecurityInfo] = (),
        prices: Mapping[str, Iterable[PriceBar]] | Iterable[PriceBar] = (),
        corporate_actions: Iterable[CorporateActionEvent] = (),
        terminals: Mapping[str, TerminalInfo] | Iterable[TerminalInfo] = (),
        financial: Iterable[FinancialObservation] = (),
        latest_only_derived_financial: Iterable[FinancialObservation] = (),
        industry: Iterable[IndustryObservation] = (),
        shares: Iterable[ShareObservation] = (),
        benchmarks: Mapping[str, Iterable[BenchmarkPoint]] | Iterable[BenchmarkPoint] = (),
        annual_metric_supplement: Iterable[Mapping[str, Any]] = (),
    ) -> None:
        self._calendar = calendar if isinstance(calendar, TradingCalendar) else TradingCalendar(tuple(calendar))
        self._securities = {s.stock_code: s for s in securities}
        if not self._securities:
            raise DataContractError("SyntheticBacktestData requires securities")
        by_code: dict[str, list[PriceBar]] = defaultdict(list)
        if isinstance(prices, Mapping):
            for code, rows in prices.items():
                by_code[str(code)].extend(rows)
        else:
            for bar in prices:
                by_code[bar.stock_code].append(bar)
        self._prices: dict[str, list[PriceBar]] = {}
        self._price_index: dict[str, dict[dt.date, PriceBar]] = {}
        for code, rows in by_code.items():
            ordered = _sorted_records(rows, key=lambda b: b.trade_date)
            if len({b.trade_date for b in ordered}) != len(ordered):
                raise DataContractError(f"duplicate price bars for {code}")
            self._prices[code] = ordered
            self._price_index[code] = {b.trade_date: b for b in ordered}
        self._events_by_code: dict[str, list[CorporateActionEvent]] = defaultdict(list)
        for ev in corporate_actions:
            self._events_by_code[ev.stock_code].append(ev)
        for code in self._events_by_code:
            self._events_by_code[code] = _sorted_records(
                self._events_by_code[code], key=lambda e: (e.event_date, e.evidence_id)
            )
            dates = [e.event_date for e in self._events_by_code[code]]
            if len(set(dates)) != len(dates):
                raise DataContractError(
                    f"duplicate corporate action event_date for {code}; total_return requires unique ex-dates"
                )
        self._terminals: dict[str, TerminalInfo] = {}
        if isinstance(terminals, Mapping):
            self._terminals = {str(k): v for k, v in terminals.items()}
        else:
            self._terminals = {t.stock_code: t for t in terminals}
        self._financial: dict[tuple[str, dt.date], list[FinancialObservation]] = defaultdict(list)
        for obs in financial:
            self._financial[(obs.stock_code, obs.report_date)].append(obs)
        self._latest_only_derived: dict[tuple[str, dt.date], list[FinancialObservation]] = defaultdict(list)
        for obs in latest_only_derived_financial:
            self._latest_only_derived[(obs.stock_code, obs.report_date)].append(obs)
        self._industry_by_code: dict[str, list[IndustryObservation]] = defaultdict(list)
        for ind in industry:
            self._industry_by_code[ind.stock_code].append(ind)
        for code in self._industry_by_code:
            self._industry_by_code[code] = _sorted_records(
                self._industry_by_code[code], key=lambda o: o.rank_key()
            )
        self._shares_by_code: dict[str, list[ShareObservation]] = defaultdict(list)
        for sh in shares:
            self._shares_by_code[sh.stock_code].append(sh)
        for code in self._shares_by_code:
            self._shares_by_code[code] = _sorted_records(
                self._shares_by_code[code], key=lambda s: (s.effective_date, s.available_at)
            )
        bench: dict[str, list[BenchmarkPoint]] = defaultdict(list)
        if isinstance(benchmarks, Mapping):
            for bid, rows in benchmarks.items():
                bench[str(bid)].extend(rows)
        else:
            for pt in benchmarks:
                bench[pt.benchmark_id].append(pt)
        self._benchmarks: dict[str, list[BenchmarkPoint]] = {}
        for bid, rows in bench.items():
            ordered = _sorted_records(rows, key=lambda p: p.trade_date)
            if len({p.trade_date for p in ordered}) != len(ordered):
                raise DataContractError(f"duplicate benchmark point for {bid}")
            self._benchmarks[bid] = ordered
        self._snapshot_cache: str | None = None
        # Optional Baostock-original-derived supplement rows.  Absent for
        # canonical staging; when present they are part of the snapshot hash
        # and only fill missing target-year metrics (never overwrite Alpha).
        self._annual_metric_supplement: list[dict[str, Any]] = _sorted_records(
            (dict(r) for r in annual_metric_supplement),
            key=lambda r: (
                str(r.get("stock_code") or ""),
                int(r.get("target_year") or 0),
                str(r.get("pub_date") or ""),
                str(r.get("source") or ""),
            ),
        )
        #: 状态可用性（Synthetic 视为全代码已知；StagingData 按逐行 status_known 覆盖）。
        #: ``*_known_codes`` 为 None 表示无需逐股集合（Synthetic 全已知）；StagingData 提供集合。
        self.st_status_available: bool = True
        self.suspend_status_available: bool = True
        self.st_known_codes: set[str] | None = None
        self.suspend_known_codes: set[str] | None = None
        self.status_gap_warnings: list[str] = []

    @property
    def financial(self) -> list[FinancialObservation]:
        """已加载的财务观测（按 key/字段/版本排序；供审计/测试；不参与 PIT 选择）。"""
        return [
            obs for key in sorted(self._financial, key=lambda k: (k[0], k[1]))
            for obs in sorted(self._financial[key], key=lambda o: (o.field_name, o.rank_key()))
        ]

    def financial_observations(
        self, stock_code: str, report_date: dt.date
    ) -> list[FinancialObservation]:
        """All financial observations for one stock/report_date (no selection).

        Public accessor so annual-period selection can inspect every version
        without reaching into the private ``_financial`` storage or falling
        back to a lossy latest-only read.
        """
        return list(self._financial.get((str(stock_code), as_date(report_date)), []))

    def latest_only_derived_observations(
        self, stock_code: str, report_date: dt.date
    ) -> list[FinancialObservation]:
        """Non-PIT derived observations for L descriptive reads only."""
        return list(self._latest_only_derived.get((str(stock_code), as_date(report_date)), []))

    def latest_only_derived_manifest(self) -> dict[str, Any]:
        rows = [
            obs for key in sorted(self._latest_only_derived, key=lambda k: (k[0], k[1]))
            for obs in sorted(self._latest_only_derived[key], key=lambda o: (o.field_name, o.rank_key()))
        ]
        if not rows:
            return {"present": False, "n_rows": 0}
        by_field: dict[str, int] = {}
        by_review: dict[str, int] = {}
        for obs in rows:
            by_field[obs.field_name] = by_field.get(obs.field_name, 0) + 1
            by_review[obs.review_status] = by_review.get(obs.review_status, 0) + 1
        return {
            "present": True,
            "n_rows": len(rows),
            "fields": dict(sorted(by_field.items())),
            "review_status": dict(sorted(by_review.items())),
            "source": LATEST_ONLY_DERIVED_SOURCE,
            "allowed_fields": list(LATEST_ONLY_DERIVED_FIELDS),
            "policy": "L latest-restated descriptive only; NOT PIT; NOT backtest eligible; excluded from PIT snapshot",
            "sha256": stable_hash(rows),
        }

    def annual_metric_supplement_for(
        self,
        stock_code: str,
        target_year: int,
        cutoff: dt.datetime | None,
    ) -> list[dict[str, Any]]:
        if cutoff is None or not self._annual_metric_supplement:
            return []
        cut = as_datetime(cutoff)
        out: list[dict[str, Any]] = []
        for rec in self._annual_metric_supplement:
            if str(rec.get("stock_code")) != str(stock_code):
                continue
            try:
                year = int(rec.get("target_year"))
            except (TypeError, ValueError):
                continue
            if year != int(target_year):
                continue
            adv = as_datetime(rec.get("available_at"))
            if adv is not None and adv <= cut:
                out.append(dict(rec))
        return out

    def annual_metric_supplement_manifest(self) -> dict[str, Any]:
        if not self._annual_metric_supplement:
            return {"present": False, "n_rows": 0}
        sources = sorted({str(r.get("source") or "") for r in self._annual_metric_supplement})
        return {
            "present": True,
            "n_rows": len(self._annual_metric_supplement),
            "sources": sources,
            "policy": "fill_missing_target_year_metrics_only",
            "never_overwrites_alpha": True,
            "derivation_version": sorted({
                str(r.get("derivation_version") or "") for r in self._annual_metric_supplement
                if r.get("derivation_version")
            }),
        }

    @property
    def industry(self) -> list[IndustryObservation]:
        return [
            o for code in sorted(self._industry_by_code) for o in self._industry_by_code[code]
        ]

    # ── 基础读取 ──────────────────────────────────────────────────────
    def trading_dates(self) -> list[dt.date]:
        return list(self._calendar.dates)

    def securities(self) -> list[SecurityInfo]:
        return [self._securities[c] for c in sorted(self._securities)]

    def security(self, stock_code: str) -> SecurityInfo | None:
        return self._securities.get(str(stock_code))

    def price_bar(self, stock_code: str, day: dt.date) -> PriceBar | None:
        return self._price_index.get(str(stock_code), {}).get(day)

    def price_bars(
        self, stock_code: str, start: dt.date | None = None, end: dt.date | None = None
    ) -> list[PriceBar]:
        rows = self._prices.get(str(stock_code), [])
        return [b for b in rows if (start is None or b.trade_date >= start) and (end is None or b.trade_date <= end)]

    def corporate_actions(self, stock_code: str | None = None) -> list[CorporateActionEvent]:
        if stock_code is not None:
            return list(self._events_by_code.get(str(stock_code), []))
        out: list[CorporateActionEvent] = []
        for code in sorted(self._events_by_code):
            out.extend(self._events_by_code[code])
        return out

    def terminal(self, stock_code: str) -> TerminalInfo | None:
        return self._terminals.get(str(stock_code))

    def financial_at(
        self,
        stock_code: str,
        report_date: dt.date,
        cutoff: dt.datetime | None,
        *,
        fields: Iterable[str] | None = None,
        certified_only: bool = False,
        allow_latest: bool = False,
        observation_kinds: Iterable[str] | None = None,
    ) -> dict[str, FinancialObservation]:
        if cutoff is None and not allow_latest:
            raise FutureDataError(
                "cutoff is required for PIT financial_at; latest_restated values may not enter a backtest"
            )
        rd = as_date(report_date)
        rows = self._financial.get((str(stock_code), rd), [])
        wanted = set(fields) if fields is not None else None
        kinds = {str(k).strip().lower() for k in observation_kinds} if observation_kinds is not None else None
        cutoff_dt = None if cutoff is None else as_datetime(cutoff)
        best: dict[str, FinancialObservation] = {}
        for obs in rows:
            if wanted is not None and obs.field_name not in wanted:
                continue
            if kinds is not None and obs.observation_kind not in kinds:
                continue
            # 隔离/歧义/非 usable 候选不得进入任何财务读取（P 或 L）；PIT 候选口径由 contract 单一实现
            if not obs.pit_candidate_usable:
                continue
            # task-39 已把 AlphaPilot 观测统一为 usable candidate flags 并撤回自证 certified；
            # P 读取的财务认证门槛由 pit_candidate_usable（上面已强制）唯一承担，不能再用
            # 永远为 False 的 certified 列把全部候选静默清空。最终对外仍按复审披露“候选”。
            if cutoff_dt is not None and obs.available_at > cutoff_dt:
                continue
            current = best.get(obs.field_name)
            if current is None or obs.rank_key() > current.rank_key():
                best[obs.field_name] = obs
        return best

    def industry_as_of(
        self,
        stock_code: str,
        cutoff: dt.datetime | None,
        *,
        taxonomy: str,
        level: str = "L1",
        certified_only: bool = False,
        allow_latest: bool = False,
    ) -> IndustryObservation | None:
        if cutoff is None and not allow_latest:
            raise FutureDataError("cutoff is required for PIT industry_as_of")
        cutoff_dt = None if cutoff is None else as_datetime(cutoff)
        cutoff_day = None if cutoff_dt is None else cutoff_dt.date()
        best: IndustryObservation | None = None
        for obs in self._industry_by_code.get(str(stock_code), []):
            if obs.taxonomy != taxonomy:
                continue
            code, _ = obs.code_for(level)
            if not code:
                continue
            if certified_only and not obs.pit_verified:
                continue
            if cutoff_dt is not None and obs.available_at > cutoff_dt:
                continue
            if cutoff_day is not None and obs.effective_from is not None and obs.effective_from > cutoff_day:
                continue
            if obs.effective_to is not None and cutoff_day is not None and cutoff_day >= obs.effective_to:
                continue
            if best is None or obs.rank_key() > best.rank_key():
                best = obs
        return best

    def total_shares_at(
        self,
        stock_code: str,
        cutoff: dt.datetime | None,
        *,
        allow_latest: bool = False,
    ) -> ShareObservation | None:
        if cutoff is None and not allow_latest:
            raise FutureDataError("cutoff is required for total_shares_at")
        cutoff_dt = None if cutoff is None else as_datetime(cutoff)
        best: ShareObservation | None = None
        for obs in self._shares_by_code.get(str(stock_code), []):
            if cutoff_dt is not None and obs.available_at > cutoff_dt:
                continue
            if cutoff_dt is not None and obs.effective_date > cutoff_dt.date():
                continue
            if best is None or (obs.effective_date, obs.available_at) > (best.effective_date, best.available_at):
                best = obs
        return best

    def benchmark_points(
        self, benchmark_id: str, start: dt.date | None = None, end: dt.date | None = None
    ) -> list[BenchmarkPoint]:
        rows = self._benchmarks.get(str(benchmark_id), [])
        return [p for p in rows if (start is None or p.trade_date >= start) and (end is None or p.trade_date <= end)]

    def snapshot_payload(self) -> dict[str, Any]:
        payload = {
            "trading_dates": list(self._calendar.dates),
            "securities": [s for s in self.securities()],
            "prices": {code: list(self._prices[code]) for code in sorted(self._prices)},
            "corporate_actions": [
                e for code in sorted(self._events_by_code) for e in self._events_by_code[code]
            ],
            "terminals": {code: self._terminals[code] for code in sorted(self._terminals)},
            "financial_observations": [
                obs
                for key in sorted(self._financial, key=lambda k: (k[0], k[1]))
                for obs in sorted(self._financial[key], key=lambda o: (o.field_name, o.rank_key()))
            ],
            "industry_observations": [
                o for code in sorted(self._industry_by_code) for o in self._industry_by_code[code]
            ],
            "share_observations": [
                s for code in sorted(self._shares_by_code) for s in self._shares_by_code[code]
            ],
            "benchmarks": {bid: list(self._benchmarks[bid]) for bid in sorted(self._benchmarks)},
        }
        if self._annual_metric_supplement:
            payload["annual_metric_supplement"] = list(self._annual_metric_supplement)
        return payload

    def snapshot_hash(self) -> str:
        if self._snapshot_cache is None:
            # Memory-safe streaming of exactly the same canonical JSON that
            # stable_hash(snapshot_payload()) produced.  Full-market loads hold
            # millions of records; materialising one giant dict for json.dumps
            # raises MemoryError.  This stream is byte-identical (tested against
            # stable_hash(snapshot_payload()) on synthetic fixtures) so existing
            # snapshot hashes stay reproducible.
            h = hashlib.sha256()
            h.update(b"{")
            first = True

            def section(key: str, kind: str, value: Any) -> None:
                nonlocal first
                if not first:
                    h.update(b",")
                first = False
                h.update(_snapshot_item_json(key).encode("utf-8"))
                h.update(b":")
                if kind == "list":
                    _snapshot_stream_list(h, value)
                elif kind == "map_list":
                    _snapshot_stream_map(h, value, lists=True)
                else:
                    _snapshot_stream_map(h, value, lists=False)

            # Top-level keys in sorted order (json.dumps(sort_keys=True)).
            if self._annual_metric_supplement:
                section("annual_metric_supplement", "list", self._annual_metric_supplement)
            section("benchmarks", "map_list", (
                (bid, self._benchmarks[bid]) for bid in sorted(self._benchmarks)
            ))
            section("corporate_actions", "list", (
                e for code in sorted(self._events_by_code)
                for e in self._events_by_code[code]
            ))
            section("financial_observations", "list", (
                obs for key in sorted(self._financial, key=lambda k: (k[0], k[1]))
                for obs in sorted(
                    self._financial[key], key=lambda o: (o.field_name, o.rank_key())
                )
            ))
            section("industry_observations", "list", (
                o for code in sorted(self._industry_by_code)
                for o in self._industry_by_code[code]
            ))
            section("prices", "map_list", (
                (code, self._prices[code]) for code in sorted(self._prices)
            ))
            section("securities", "list", (
                self._securities[c] for c in sorted(self._securities)
            ))
            section("share_observations", "list", (
                s for code in sorted(self._shares_by_code)
                for s in self._shares_by_code[code]
            ))
            section("terminals", "map_obj", (
                (code, self._terminals[code]) for code in sorted(self._terminals)
            ))
            section("trading_dates", "list", self._calendar.dates)
            h.update(b"}")
            self._snapshot_cache = h.hexdigest()
        return self._snapshot_cache

    def snapshot_manifest(self) -> dict[str, Any]:
        manifest = {
            "snapshot_hash": self.snapshot_hash(),
            "counts": {
                "trading_dates": len(self._calendar.dates),
                "securities": len(self._securities),
                "prices": sum(len(v) for v in self._prices.values()),
                "corporate_actions": sum(len(v) for v in self._events_by_code.values()),
                "terminals": len(self._terminals),
                "financial_observations": sum(len(v) for v in self._financial.values()),
                "industry_observations": sum(
                    len(v) for v in self._industry_by_code.values()
                ),
                "share_observations": sum(
                    len(v) for v in self._shares_by_code.values()
                ),
                "benchmark_points": sum(
                    len(v) for v in self._benchmarks.values()
                ),
            },
        }
        if self._annual_metric_supplement:
            manifest["counts"]["annual_metric_supplement"] = len(self._annual_metric_supplement)
            manifest["annual_metric_supplement"] = self.annual_metric_supplement_manifest()
        return manifest
