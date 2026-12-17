"""真实总回报（total return）纯函数与日频序列 API。

口径裁决（证据见 `.planning/2026-12-17-backtest-completion/actions-return-findings.md`）：

- **只用原始价 `price_daily_raw`**；`price_daily_qfq`（前复权）只允许进入 `compare_qfq_prices`
  做对照，严禁作为收益/成交价。`compute_total_return_series` 会拒绝 `adjust != ""` 的价行。
- 非事件日：``r_t = close_t / close_{t-1}``。
- 事件日（`xdxr.event_date` / `dividends.ex_date`，对配股是**除权基准日**）：

  * 全额认缴配股（默认 `subscription="exercise"`）::

      F = ((1 + B + T + R) * P_ex + D - R * K) / P_prev

  * 不认缴（`subscription="lapse"`，权利作废，无认缴现金、无新股）::

      F = ((1 + B + T) * P_ex + D) / P_prev

  其中 D 每股税前现金、B 每股送股、T 每股转增、R 每股配股比例、K 配股价（元/股）。
  实证：600030 2022-01-27 认缴 F=0.99642（不认缴 0.93969，差 5.67pp）；601916 2023-06-27
  认缴 F=0.983942（不认缴 0.927007，差 5.69pp）；600036 2010-03-15 F=0.972407、2013-09-05
  F=1.022362。qfq 的配股因子≈除权参考价口径 q1（601916 qfq 0.988328 vs 认缴 0.983942），
  不能当真实总回报。
- **停牌日不可成交**：`tradestatus==0`（Baostock 口径）优先；否则由 `volume` 推断
  （`volume in (0, None)` 视为停牌）。停牌日 ``factor=1.0``、`tradable=False`；不产生收益，
  prev 定位仍用停牌平价。若恰逢事件日，仍按事件因子计价但标 `event_on_suspended_day`
  且不可成交。
- **股份事件策略** `share_event_policy`（默认 `verified_only`）：xdxr-only 纯送转（含 2005–2013
  疑似股改对价 / 其余重整或未分类）默认**不**计入 (1+B+T)，在 `excluded_events` 中披露；
  `include_share_reform` 显式计入疑似股改对价；`include_all` 计入全部未分类股份事件。
- **冲突策略** `conflict_policy`（默认 `prefer_dividends`）：现金/送转冲突主值取 dividends，
  xdxr 原值留在账本；`prefer_xdxr` 取 xdxr；`exclude` 则冲突事件不可计算（unresolved）。
- **未解决事件** `unresolved_policy`（默认 `stop`）：配股缺比例/缺价（exercise）等不可计算事件
  使 `tr_index` 从该日 NaN、`total_return=None`、`completion_status="unresolved"`；
  `skip` 则跳过事件按原始价比例继续并 `partial` 披露（不得视作完整赛季）。
- **退市/换股终局**：绝不当末行可兑现。`terminal` 缺失结算信息 →
  `completion_status="unsettled"`、`settled=False`、`total_return=None`，只给
  `mark_nav`（最后价盯市）并披露 `delist_settlement_missing`；已核实结算才计算
  `realized_nav`（现金要约 `offer_price / P_last`；换股 `(swap_ratio*P_successor+cash)/P_last`）。
- quarantine 占位除权日事件永不应用；只进 `unresolved_events` 并使结果 `partial`。
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from app.core.corporate_actions import (
    STATUS_QUARANTINED,
    SUBSCRIPTION_POLICIES,
    has_flag,
    share_event_included,
)

#: `share_event_policy` 合法值（与 corporate_actions 一致）。
SHARE_POLICIES = ("verified_only", "include_share_reform", "include_all")
#: `conflict_policy` 合法值。
CONFLICT_POLICIES = ("prefer_dividends", "prefer_xdxr", "exclude")
#: `unresolved_policy` 合法值。
UNRESOLVED_POLICIES = ("stop", "skip")
#: 仅对照用；不得作 TR。
QFQ_MARKERS = frozenset({"qfq", "qfq-adjusted", "前复权", "forward_adjusted"})
#: 会让结果 `partial=True` 的事件 flag。
PARTIAL_FLAGS = frozenset(
    {
        "cash_source_conflict",
        "share_source_conflict",
        "rights_price_conflict",
        "rights_price_missing",
        "rights_ratio_missing",
        "share_event_unclassified",
        "xdxr_only_distribution",
        "share_event_excluded_by_policy",
        # AlphaPilot overlay：新增/冲突事件使结果 partial（minor diff 仅 flag，不 partial）。
        "alpha_only",
        "alpha_cash_added",
        "alpha_split_added",
        "alpha_cash_added_on_db",
        "alpha_share_added_on_db",
        "alpha_cash_conflict",
        "alpha_split_conflict",
    }
)
FLAG_SHARE_EXCLUDED = "share_event_excluded_by_policy"
FLAG_EVENT_ON_SUSPENDED = "event_on_suspended_day"
FLAG_DELIST_SETTLEMENT_MISSING = "delist_settlement_missing"
FLAG_NO_PREV_CLOSE = "event_without_prev_close"


# ── 小工具 ───────────────────────────────────────────────────────────
def _num(value: Any) -> float:
    if value is None:
        return 0.0
    try:
        out = float(value)
    except (TypeError, ValueError):
        return 0.0
    if math.isnan(out) or math.isinf(out):
        return 0.0
    return out


def _date(value: Any) -> dt.date | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = str(value).strip()
    if not text or text.lower() in {"nat", "none", "null"}:
        return None
    try:
        return dt.date.fromisoformat(text[:10])
    except ValueError:
        return None


def _finite(value: float) -> bool:
    return not (math.isnan(value) or math.isinf(value))


# ── 事件因子 ─────────────────────────────────────────────────────────
@dataclass(frozen=True)
class EventFactor:
    """单个事件日的真实总回报因子与披露。"""

    factor: float | None
    flags: tuple[str, ...] = ()
    unresolved: bool = False
    provisional: bool = False
    partial: bool = False
    exercised: bool = True
    cash: float = 0.0
    bonus: float = 0.0
    transfer: float = 0.0
    rights_ratio: float = 0.0
    rights_price: float = 0.0
    excluded_share_units: float = 0.0
    note: str = ""


def event_return_factor(
    event: Mapping[str, Any],
    prev_close: float,
    ex_close: float,
    *,
    subscription: str = "exercise",
    share_event_policy: str = "verified_only",
    conflict_policy: str = "prefer_dividends",
) -> EventFactor:
    """计算单个事件日（除权除息日）的 TR 因子。

    参数：
      event: 账本行（``corporate_actions.build_action_ledger`` 产出或 dict）。
      prev_close / ex_close: 事件日前收盘 / 事件日收盘（**原始价**，均 >0）。
      subscription: ``"exercise"`` 全额认缴（默认）| ``"lapse"`` 不认缴。
      share_event_policy: ``verified_only`` | ``include_share_reform`` | ``include_all``。
      conflict_policy: ``prefer_dividends``（默认）| ``prefer_xdxr`` | ``exclude``。

    返回 ``EventFactor``；`factor is None` 表示不可计算（见 `unresolved` / `note`）。
    本函数不会把 qfq 价带入；qfq 只允许 `compare_qfq_prices` 对照。
    """
    if subscription not in SUBSCRIPTION_POLICIES:
        raise ValueError(f"unknown subscription policy: {subscription}")
    if share_event_policy not in SHARE_POLICIES:
        raise ValueError(f"unknown share_event_policy: {share_event_policy}")
    if conflict_policy not in CONFLICT_POLICIES:
        raise ValueError(f"unknown conflict_policy: {conflict_policy}")
    prev_close = _num(prev_close)
    ex_close = _num(ex_close)
    if prev_close <= 0 or ex_close <= 0 or not _finite(prev_close) or not _finite(ex_close):
        raise ValueError("prev_close and ex_close must be positive raw prices")
    if not math.isfinite(prev_close) or not math.isfinite(ex_close):
        raise ValueError("prices must be finite")

    flags: list[str] = []
    raw_flags = event.get("flags") or []
    if isinstance(raw_flags, str):
        raw_flags = [f for f in raw_flags.split(";") if f]
    for name in raw_flags:
        if str(name) not in flags:
            flags.append(str(name))

    status = str(event.get("status") or "")
    if status == STATUS_QUARANTINED or has_flag(event, "placeholder_ex_date"):
        return EventFactor(
            factor=None,
            flags=tuple(sorted(set([*flags, "placeholder_ex_date"]))),
            unresolved=True,
            partial=True,
            note="quarantined placeholder ex-date must not be applied",
        )

    if has_flag(event, "rights_ratio_missing"):
        return EventFactor(
            factor=None,
            flags=tuple(sorted(set([*flags, "rights_ratio_missing"]))),
            unresolved=True,
            partial=True,
            note="rights ratio missing from xdxr; cannot adjust ex-rights drop",
        )

    conflict_names = [
        name
        for name in ("cash_source_conflict", "share_source_conflict", "rights_price_conflict")
        if name in flags
    ]
    if conflict_names and conflict_policy == "exclude":
        return EventFactor(
            factor=None,
            flags=tuple(sorted(set(flags))),
            unresolved=True,
            partial=True,
            note="event excluded by conflict_policy=exclude: " + ",".join(conflict_names),
        )

    cash = _num(event.get("cash_per_share"))
    bonus = _num(event.get("bonus_per_share"))
    transfer = _num(event.get("transfer_per_share"))
    rights_ratio = _num(event.get("rights_ratio"))
    rights_price = _num(event.get("rights_price"))
    if "cash_source_conflict" in flags and conflict_policy == "prefer_xdxr":
        cash = _num(event.get("xdxr_fenhong"))
    if "share_source_conflict" in flags and conflict_policy == "prefer_xdxr":
        bonus = _num(event.get("xdxr_songzhuangu"))
        transfer = 0.0

    # 股份事件是否计入 (1+B+T)。
    included = share_event_included(event, share_event_policy)
    excluded_units = 0.0
    if not included:
        excluded_units = bonus + transfer
        bonus = 0.0
        transfer = 0.0
        if FLAG_SHARE_EXCLUDED not in flags:
            flags.append(FLAG_SHARE_EXCLUDED)

    has_rights = rights_ratio > 0
    if subscription == "exercise" and has_rights and rights_price <= 0:
        return EventFactor(
            factor=None,
            flags=tuple(sorted(set([*flags, "rights_price_missing"]))),
            unresolved=True,
            partial=True,
            cash=cash,
            bonus=bonus,
            transfer=transfer,
            rights_ratio=rights_ratio,
            rights_price=rights_price,
            excluded_share_units=excluded_units,
            note="rights price missing under subscription=exercise",
        )

    if subscription == "exercise":
        factor = ((1.0 + bonus + transfer + rights_ratio) * ex_close + cash - rights_ratio * rights_price) / prev_close
        exercised = True
    else:
        factor = ((1.0 + bonus + transfer) * ex_close + cash) / prev_close
        exercised = False
        if has_rights and rights_price <= 0 and "rights_price_missing" not in flags:
            flags.append("rights_price_missing")

    provisional = status == "provisional" or bool(conflict_names) or any(
        name in flags
        for name in (
            "share_event_unclassified",
            "xdxr_only_distribution",
            "share_event_excluded_by_policy",
        )
    )
    partial = provisional or excluded_units > 0 or any(name in PARTIAL_FLAGS for name in flags)
    note_parts = []
    if has_rights and not exercised:
        note_parts.append("rights lapsed (no subscription cash, no new shares)")
    if excluded_units > 0:
        note_parts.append(f"unclassified share units excluded: {excluded_units:g}")
    if conflict_names:
        note_parts.append("conflict: " + ",".join(conflict_names))
    return EventFactor(
        factor=factor,
        flags=tuple(dict.fromkeys(flags)),
        unresolved=False,
        provisional=provisional,
        partial=partial,
        exercised=exercised,
        cash=cash,
        bonus=bonus,
        transfer=transfer,
        rights_ratio=rights_ratio if exercised else 0.0,
        rights_price=rights_price if exercised else 0.0,
        excluded_share_units=excluded_units,
        note="; ".join(note_parts),
    )


# ── 序列结果 ─────────────────────────────────────────────────────────
@dataclass
class TotalReturnResult:
    """日频 TR 序列结果。``frame`` 列：trade_date, close, prev_close, factor, tr_index,
    tradable, event_applied, day_status, day_flags, suspended, event_flags。"""

    stock_code: str
    frame: pd.DataFrame
    first_date: dt.date | None
    last_date: dt.date | None
    mark_nav: float | None
    realized_nav: float | None
    mark_return: float | None
    total_return: float | None
    settled: bool
    completion_status: str
    partial: bool
    flags: tuple[str, ...] = ()
    unresolved_events: list[dict[str, Any]] = field(default_factory=list)
    skipped_events: list[dict[str, Any]] = field(default_factory=list)
    excluded_events: list[dict[str, Any]] = field(default_factory=list)
    provisional_events: list[dict[str, Any]] = field(default_factory=list)
    terminal: dict[str, Any] | None = None
    policy: dict[str, Any] = field(default_factory=dict)

    @property
    def bar_count(self) -> int:
        return int(len(self.frame))

    def to_dict(self) -> dict[str, Any]:
        """可 JSON 序列化的摘要（不含逐日 frame）。"""
        def _iso(value: Any) -> Any:
            return value.isoformat() if isinstance(value, (dt.date, dt.datetime)) else value

        return {
            "stock_code": self.stock_code,
            "first_date": _iso(self.first_date),
            "last_date": _iso(self.last_date),
            "bar_count": self.bar_count,
            "mark_nav": self.mark_nav,
            "realized_nav": self.realized_nav,
            "mark_return": self.mark_return,
            "total_return": self.total_return,
            "settled": self.settled,
            "completion_status": self.completion_status,
            "partial": self.partial,
            "flags": list(self.flags),
            "unresolved_events": self.unresolved_events,
            "skipped_events": self.skipped_events,
            "excluded_events": self.excluded_events,
            "provisional_events": self.provisional_events,
            "terminal": self.terminal,
            "policy": self.policy,
        }


def _validate_raw_bar(bar: Mapping[str, Any]) -> dict[str, Any]:
    """只接受原始价；qfq/后复权/前复权标记一律拒绝。"""
    for marker_key in ("adjust", "adjustflag", "price_adjust", "source", "price_source"):
        value = bar.get(marker_key)
        if value is None:
            continue
        text = str(value).strip().lower()
        if text in QFQ_MARKERS or "qfq" in text or "前复权" in text or "后复权" in text or "hfq" in text:
            raise ValueError(
                f"raw prices only: bar has {marker_key}={value!r}; qfq/hfq is reference-only, not total return"
            )
    day = _date(bar.get("trade_date") or bar.get("date"))
    close = bar.get("close")
    close_f = _num(close)
    if day is None:
        raise ValueError(f"price bar missing trade_date: {bar!r}")
    if close is None or not _finite(close_f) or close_f <= 0:
        raise ValueError(f"price bar has invalid close on {day}: {close!r}")
    tradestatus = bar.get("tradestatus")
    if tradestatus is not None and str(tradestatus).strip() != "":
        tradable = int(_num(tradestatus)) == 1
    elif "volume" in bar:
        tradable = _num(bar.get("volume")) > 0
    else:
        tradable = True
    code = bar.get("stock_code")
    return {
        "trade_date": day,
        "close": close_f,
        "tradable": bool(tradable),
        "close_raw": close,
        "stock_code": None if code in (None, "") else str(code).strip(),
    }


def _normalize_events(events: Iterable[Mapping[str, Any]], stock_code: str | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    out: list[dict[str, Any]] = []
    quarantined: list[dict[str, Any]] = []
    for raw in events:
        ev = dict(raw)
        code = ev.get("stock_code")
        if stock_code is not None and code is not None and str(code) != str(stock_code):
            continue
        ev["_date"] = _date(ev.get("event_date"))
        if ev["_date"] is None:
            raise ValueError(f"ledger event missing event_date: {ev!r}")
        if str(ev.get("status") or "") == STATUS_QUARANTINED:
            quarantined.append(ev)
        else:
            out.append(ev)
    out.sort(key=lambda e: e["_date"])
    return out, quarantined


def compute_total_return_series(
    prices: Iterable[Mapping[str, Any]],
    events: Iterable[Mapping[str, Any]] = (),
    *,
    stock_code: str | None = None,
    subscription: str = "exercise",
    share_event_policy: str = "verified_only",
    conflict_policy: str = "prefer_dividends",
    unresolved_policy: str = "stop",
    start_date: Any = None,
    end_date: Any = None,
    terminal: Mapping[str, Any] | None = None,
) -> TotalReturnResult:
    """由**原始价序列** + 事件账本计算一只股票的真实总回报序列。

    prices: 按日期可乱序；每行 ``trade_date``/``close`` 必填，可选 ``volume`` / ``tradestatus``；
            **不得**含 qfq（见模块说明）。停牌行 ``tradestatus=0`` 或 volume 0/NULL 视为不可成交。
    events: 可传全部账本（用 ``stock_code`` 过滤）或该股子集；同股同日必须唯一。
    terminal: 终局信息（来自 staging ``terminal_flags.parquet`` 或人工核实表）：
      - 缺失结算：``{"settlement_status": "missing", ...}`` → unsettled，不默认末行兑现；
      - 现金要约：``{"settlement_status": "settled", "settlement_type": "cash_offer", "offer_price": x}``；
      - 换股合并：``{"settlement_status": "settled", "settlement_type": "swap_merger",
        "swap_ratio": r, "successor_price": p, "cash_per_old_share": c}``。
      ``settlement_type="missing"`` 或空同样按 unsettled。未提供 terminal → 结果只是未结算的
      mark-to-market（``settled=False``，``total_return=None``，``completion_status="open"``）。
    """
    if subscription not in SUBSCRIPTION_POLICIES:
        raise ValueError(f"unknown subscription: {subscription}")
    if share_event_policy not in SHARE_POLICIES:
        raise ValueError(f"unknown share_event_policy: {share_event_policy}")
    if conflict_policy not in CONFLICT_POLICIES:
        raise ValueError(f"unknown conflict_policy: {conflict_policy}")
    if unresolved_policy not in UNRESOLVED_POLICIES:
        raise ValueError(f"unknown unresolved_policy: {unresolved_policy}")

    raw_bars = list(prices)
    bars = [_validate_raw_bar(b) for b in raw_bars]
    if not bars:
        raise ValueError("prices is empty")
    bars.sort(key=lambda b: b["trade_date"])
    for i in range(1, len(bars)):
        if bars[i]["trade_date"] == bars[i - 1]["trade_date"]:
            raise ValueError(f"duplicate price date: {bars[i]['trade_date']}")
    # 股票代码：显式传入优先；否则取价格行 stock_code；都没有则事件账本缺代码时按该股处理。
    inferred_code = stock_code
    if inferred_code is None:
        codes = {
            str(b.get("stock_code")).strip()
            for b in raw_bars
            if b.get("stock_code") not in (None, "")
        }
        if len(codes) > 1:
            raise ValueError(f"prices contain multiple stock_code: {sorted(codes)}")
        inferred_code = next(iter(codes), "")
    start = _date(start_date)
    end = _date(end_date)
    if start is not None:
        bars = [b for b in bars if b["trade_date"] >= start]
    if end is not None:
        bars = [b for b in bars if b["trade_date"] <= end]
    if not bars:
        raise ValueError("no price bars in requested range")

    event_list, quarantined = _normalize_events(events, inferred_code or None)
    by_date: dict[dt.date, dict[str, Any]] = {}
    for ev in event_list:
        if ev["_date"] in by_date:
            raise ValueError(f"duplicate ledger event for {ev.get('stock_code')} on {ev['_date']}")
        by_date[ev["_date"]] = ev
    bar_dates = {b["trade_date"] for b in bars}

    policy = {
        "subscription": subscription,
        "share_event_policy": share_event_policy,
        "conflict_policy": conflict_policy,
        "unresolved_policy": unresolved_policy,
    }
    unresolved_events: list[dict[str, Any]] = []
    skipped_events: list[dict[str, Any]] = []
    excluded_events: list[dict[str, Any]] = []
    provisional_events: list[dict[str, Any]] = []
    flags_seen: list[str] = []

    def _audit(ev: Mapping[str, Any], **extra: Any) -> dict[str, Any]:
        raw_flags = ev.get("flags") or []
        if isinstance(raw_flags, str):
            raw_flags = [f for f in raw_flags.split(";") if f]
        rec = {
            "event_date": ev["_date"].isoformat(),
            "flags": [str(f) for f in raw_flags],
            "share_event_class": ev.get("share_event_class"),
            "status": ev.get("status"),
            **extra,
        }
        return rec

    # quarantine 占位日不应用；只披露，并使 partial=True。
    for ev in quarantined:
        unresolved_events.append(_audit(ev, reason="placeholder_ex_date_not_applied"))

    rows: list[dict[str, Any]] = []
    nav: float | None = 1.0
    last_close: float | None = None
    stopped = False
    fatal_unresolved = False
    partial = bool(quarantined)

    for idx, bar in enumerate(bars):
        day = bar["trade_date"]
        close = bar["close"]
        row_flags: list[str] = []
        ev = by_date.get(day)
        factor: float | None = None
        day_status = "ok"
        event_applied = False
        event_flags: list[str] = []
        if idx == 0:
            prev_close = None
            factor = 1.0
            nav = 1.0
            day_status = "base"
            if ev is not None:
                # 首日即事件：无前收，不可计算；披露。
                unresolved_events.append(_audit(ev, reason=FLAG_NO_PREV_CLOSE))
                partial = True
                row_flags.append(FLAG_NO_PREV_CLOSE)
                day_status = "event_without_prev_close"
                if unresolved_policy == "stop":
                    stopped = True
                    fatal_unresolved = True
                    day_status = "unresolved"
            row = {
                "trade_date": pd.Timestamp(day),
                "close": close,
                "prev_close": None,
                "factor": factor,
                "tr_index": nav,
                "tradable": bool(bar["tradable"]),
                "event_applied": False,
                "day_status": day_status,
                "day_flags": ";".join(row_flags),
                "suspended": not bool(bar["tradable"]),
                "event_flags": "",
            }
            rows.append(row)
            last_close = close
            continue

        prev_close = bars[idx - 1]["close"]
        if stopped:
            # 已遇未解决事件：NAV 不可用；后续日只给原始价与因子，不伪造收益。
            factor = close / prev_close
            nav = None
            row = {
                "trade_date": pd.Timestamp(day),
                "close": close,
                "prev_close": prev_close,
                "factor": factor,
                "tr_index": None,
                "tradable": bool(bar["tradable"]),
                "event_applied": False,
                "day_status": "after_unresolved",
                "day_flags": ";".join(row_flags),
                "suspended": not bool(bar["tradable"]),
                "event_flags": "",
            }
            rows.append(row)
            last_close = close
            continue

        prev_nav = nav
        if not bar["tradable"]:
            # 停牌日不可成交：持仓按上一收盘计价，收益 1.0。
            base_status = "suspended"
            factor = 1.0
            if ev is not None:
                res = event_return_factor(
                    ev,
                    prev_close,
                    close,
                    subscription=subscription,
                    share_event_policy=share_event_policy,
                    conflict_policy=conflict_policy,
                )
                event_flags = list(res.flags)
                for name in res.flags:
                    if name not in flags_seen:
                        flags_seen.append(name)
                if res.factor is not None:
                    factor = res.factor
                    event_applied = True
                    day_status = "event_on_suspended_day"
                    row_flags.append(FLAG_EVENT_ON_SUSPENDED)
                    partial = True
                    if res.provisional:
                        provisional_events.append(_audit(ev, factor=res.factor, note=res.note))
                    if res.excluded_share_units > 0:
                        excluded_events.append(
                            _audit(ev, excluded_share_units=res.excluded_share_units, factor=res.factor)
                        )
                else:
                    partial = True
                    unresolved_events.append(_audit(ev, reason=res.note, factor=None))
                    if unresolved_policy == "stop":
                        stopped = True
                        fatal_unresolved = True
                        factor = None
                        day_status = "unresolved"
                    else:
                        factor = close / prev_close
                        day_status = "event_skipped"
                        skipped_events.append(_audit(ev, reason=res.note))
                if not stopped:
                    nav = None if prev_nav is None else prev_nav * factor
            else:
                nav = prev_nav
                day_status = base_status
            row = {
                "trade_date": pd.Timestamp(day),
                "close": close,
                "prev_close": prev_close,
                "factor": factor,
                "tr_index": nav,
                "tradable": False,
                "event_applied": event_applied,
                "day_status": day_status,
                "day_flags": ";".join(row_flags),
                "suspended": True,
                "event_flags": ";".join(event_flags),
            }
            rows.append(row)
            last_close = close
            continue

        if ev is not None:
            res = event_return_factor(
                ev,
                prev_close,
                close,
                subscription=subscription,
                share_event_policy=share_event_policy,
                conflict_policy=conflict_policy,
            )
            event_flags = list(res.flags)
            for name in res.flags:
                if name not in flags_seen:
                    flags_seen.append(name)
            if res.factor is None:
                partial = True
                unresolved_events.append(_audit(ev, reason=res.note, factor=None))
                if unresolved_policy == "stop":
                    stopped = True
                    fatal_unresolved = True
                    factor = None
                    nav = None
                    day_status = "unresolved"
                    event_applied = False
                else:
                    factor = close / prev_close
                    nav = None if prev_nav is None else prev_nav * factor
                    day_status = "event_skipped"
                    event_applied = False
                    skipped_events.append(_audit(ev, reason=res.note))
            else:
                factor = res.factor
                nav = None if prev_nav is None else prev_nav * factor
                event_applied = True
                day_status = "event_provisional" if res.provisional else "event"
                if res.partial:
                    partial = True
                if res.provisional:
                    provisional_events.append(_audit(ev, factor=res.factor, note=res.note))
                if res.excluded_share_units > 0:
                    excluded_events.append(
                        _audit(ev, excluded_share_units=res.excluded_share_units, factor=res.factor)
                    )
        else:
            factor = close / prev_close
            nav = None if prev_nav is None else prev_nav * factor
            day_status = "ok"

        row = {
            "trade_date": pd.Timestamp(day),
            "close": close,
            "prev_close": prev_close,
            "factor": factor,
            "tr_index": nav,
            "tradable": True,
            "event_applied": event_applied,
            "day_status": day_status,
            "day_flags": ";".join(row_flags),
            "suspended": False,
            "event_flags": ";".join(event_flags),
        }
        rows.append(row)
        last_close = close

    # 事件在价格区间内但没有对应交易日（如除权日早于首个价/晚于最后价/停牌缺行）。
    for ev in event_list:
        if ev["_date"] not in bar_dates:
            before_window = ev["_date"] < bars[0]["trade_date"]
            after_window = ev["_date"] > bars[-1]["trade_date"]
            if (before_window and start is not None) or (after_window and end is not None):
                # 显式 start/end 之外的事件不影响窗口内收益，不标 partial。
                continue
            if before_window or after_window:
                skipped_events.append(_audit(ev, reason="event_date_outside_price_range"))
                partial = True
            else:
                # 区间内但无该交易日（原始价缺口/停牌无行）：不能应用，标缺失。
                unresolved_events.append(_audit(ev, reason="event_date_without_price_bar"))
                if unresolved_policy == "stop":
                    fatal_unresolved = True
                partial = True

    frame = pd.DataFrame(
        rows,
        columns=[
            "trade_date",
            "close",
            "prev_close",
            "factor",
            "tr_index",
            "tradable",
            "event_applied",
            "day_status",
            "day_flags",
            "suspended",
            "event_flags",
        ],
    )
    mark_nav = None if (not rows or rows[-1]["tr_index"] is None) else float(rows[-1]["tr_index"])
    mark_return = None if mark_nav is None else mark_nav - 1.0

    # ── 终局结算 ────────────────────────────────────────────────────
    terminal = dict(terminal) if terminal is not None else None
    settled = False
    realized_nav: float | None = None
    completion_status: str
    terminal_flags: list[str] = []
    if fatal_unresolved:
        completion_status = "unresolved"
    elif terminal is None:
        completion_status = "open"
    else:
        st_status = str(
            terminal.get("settlement_status") or terminal.get("status") or "missing"
        ).strip().lower()
        st_type = str(terminal.get("settlement_type") or "").strip().lower()
        if st_status in {"missing", "unsettled", "delist_settlement_missing"} or st_type in {"", "missing"}:
            completion_status = "unsettled"
            terminal_flags.append(FLAG_DELIST_SETTLEMENT_MISSING)
        elif st_type == "cash_offer":
            offer = _num(terminal.get("offer_price"))
            if offer > 0 and last_close and mark_nav is not None:
                realized_nav = mark_nav * (offer / last_close)
                settled = True
                completion_status = "settled"
            else:
                completion_status = "unsettled"
                terminal_flags.append("terminal_settlement_unverified")
        elif st_type == "swap_merger":
            ratio = _num(terminal.get("swap_ratio"))
            succ = _num(terminal.get("successor_price"))
            cash = _num(terminal.get("cash_per_old_share"))
            if ratio > 0 and succ > 0 and last_close and mark_nav is not None:
                realized_nav = mark_nav * ((ratio * succ + cash) / last_close)
                settled = True
                completion_status = "settled"
            else:
                completion_status = "unsettled"
                terminal_flags.append("terminal_settlement_unverified")
        else:
            completion_status = "unsettled"
            terminal_flags.append("terminal_settlement_unknown_type")

    if completion_status in {"open", "settled"} and not partial and not provisional_events and not excluded_events:
        if completion_status == "open":
            completion_status = "complete"
    elif completion_status in {"open", "settled"} and partial:
        completion_status = "partial"

    total_return = None
    if settled and realized_nav is not None:
        total_return = realized_nav - 1.0
    flags_out = list(dict.fromkeys([*flags_seen, *terminal_flags]))
    if not settled and terminal is not None and completion_status == "unsettled":
        flags_out = list(dict.fromkeys([*flags_out, FLAG_DELIST_SETTLEMENT_MISSING]))
    return TotalReturnResult(
        stock_code=str(inferred_code),
        frame=frame,
        first_date=bars[0]["trade_date"],
        last_date=bars[-1]["trade_date"],
        mark_nav=mark_nav,
        realized_nav=realized_nav,
        mark_return=mark_return,
        total_return=total_return,
        settled=settled,
        completion_status=completion_status,
        partial=partial,
        flags=tuple(flags_out),
        unresolved_events=unresolved_events,
        skipped_events=skipped_events,
        excluded_events=excluded_events,
        provisional_events=provisional_events,
        terminal=terminal,
        policy=policy,
    )


# ── 事件因子序列（不给价格时的逐事件 TR 因子工具）────────────────────
def compute_event_factors(
    events: Iterable[Mapping[str, Any]],
    price_by_date: Mapping[Any, tuple[float, float] | Mapping[str, float]],
    *,
    subscription: str = "exercise",
    share_event_policy: str = "verified_only",
    conflict_policy: str = "prefer_dividends",
) -> pd.DataFrame:
    """对账本中每个事件日，按 ``date -> (prev_close, ex_close)`` 计算 TR 因子。

    ``price_by_date`` 由调用方提供原始价；便于无行情全序列时的样本回归/审计。
    输出列：stock_code, event_date, prev_close, ex_close, factor, exercised, provisional,
    partial, excluded_share_units, flags, note。
    """
    price_map: dict[dt.date, tuple[float, float]] = {}
    for key, value in price_by_date.items():
        day = _date(key)
        if day is None:
            continue
        if isinstance(value, Mapping):
            pair = (_num(value.get("prev_close")), _num(value.get("close")))
        else:
            pair = (_num(value[0]), _num(value[1]))
        price_map[day] = pair
    records: list[dict[str, Any]] = []
    for raw in events:
        ev = dict(raw)
        day = _date(ev.get("event_date"))
        if day is None or day not in price_map:
            continue
        prev_close, ex_close = price_map[day]
        res = event_return_factor(
            ev,
            prev_close,
            ex_close,
            subscription=subscription,
            share_event_policy=share_event_policy,
            conflict_policy=conflict_policy,
        )
        records.append(
            {
                "stock_code": ev.get("stock_code"),
                "event_date": day,
                "prev_close": prev_close,
                "ex_close": ex_close,
                "factor": res.factor,
                "exercised": res.exercised,
                "provisional": res.provisional,
                "partial": res.partial,
                "excluded_share_units": res.excluded_share_units,
                "flags": ";".join(res.flags),
                "note": res.note,
            }
        )
    return pd.DataFrame(
        records,
        columns=[
            "stock_code",
            "event_date",
            "prev_close",
            "ex_close",
            "factor",
            "exercised",
            "provisional",
            "partial",
            "excluded_share_units",
            "flags",
            "note",
        ],
    )


# ── qfq 仅对照 ───────────────────────────────────────────────────────
def compare_qfq_prices(
    raw_prices: Iterable[Mapping[str, Any]],
    qfq_prices: Iterable[Mapping[str, Any]],
) -> pd.DataFrame:
    """把原始价比例与 qfq 比例并排对照；**只用于审计 qfq 偏差，不用于 TR**。

    输出 trade_date, raw_close, qfq_close, raw_ratio, qfq_ratio, ratio_diff,
    qfq_minus_raw_close。使用 ``raw_prices``/``qfq_prices`` 各自 close 与 lag 计算。
    """
    def _frame(items: Iterable[Mapping[str, Any]], name: str) -> pd.DataFrame:
        recs = []
        for bar in items:
            day = _date(bar.get("trade_date") or bar.get("date"))
            if day is None:
                continue
            recs.append({"trade_date": pd.Timestamp(day), "close": _num(bar.get("close"))})
        frame = pd.DataFrame(recs, columns=["trade_date", "close"]).sort_values("trade_date")
        frame = frame.reset_index(drop=True)
        frame[f"{name}_ratio"] = frame["close"] / frame["close"].shift(1)
        return frame.rename(columns={"close": f"{name}_close"})

    raw = _frame(raw_prices, "raw")
    qfq = _frame(qfq_prices, "qfq")
    merged = raw.merge(qfq, on="trade_date", how="inner")
    merged["ratio_diff"] = merged["qfq_ratio"] - merged["raw_ratio"]
    merged["qfq_minus_raw_close"] = merged["qfq_close"] - merged["raw_close"]
    return merged[
        [
            "trade_date",
            "raw_close",
            "qfq_close",
            "raw_ratio",
            "qfq_ratio",
            "ratio_diff",
            "qfq_minus_raw_close",
        ]
    ]


def load_ledger_parquet(path: str) -> pd.DataFrame:
    """读取 staging 账本 Parquet（保持 event_date 为 date）。"""
    frame = pd.read_parquet(path)
    for col in ("event_date", "announcement_date", "funding_announce_date", "funding_list_date"):
        if col in frame.columns:
            frame[col] = pd.to_datetime(frame[col], errors="coerce").dt.date
    return frame
