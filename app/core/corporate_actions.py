"""公司行动归一账本：把 dividends / xdxr / funding.rights / quarantine 并为事件。

纯函数、无数据库依赖。口径依据 `.planning/2026-12-17-backtest-completion/actions-return-findings.md`：

- `dividends`：每股 D（`dividend_per_share`）、送股 B、转增 T；`rights_issue*` 实测全空。
- `xdxr`（category=1）：每股 `fenhong`、`songzhuangu`、`peigu`（每股配股比例）、`peigujia`（元/股）；
  `event_date` 对配股是**除权基准日**（不是配股上市日）。
- `funding_events(event_type='rights')`：`issue_price` 元/股、`list_date` 与 xdxr 除权日可差 0–16 天
  （实测 966/984 在 ±30 天内可配；18 条 funding-only；21 条 xdxr-only）。
- `dividends_quarantine`：除权日全是报告期末占位（6/30、12/31），只入账本作审计，**不得应用**。

归一后的每股字段：`cash_per_share`=D、`bonus_per_share`=B、`transfer_per_share`=T、
`rights_ratio`=R（股/股）、`rights_price`=K（元/股）。

冲突/特殊股份事件不再静默计入或丢弃，而是保留两边原始值并打 `flags` + `share_event_class` + `status`：
- `cash_source_conflict`：dividends 与 xdxr 现金差 > 0.005（实测 47 行；含 6 行 10 倍/跨源冲突）；
  主值取 CNINFO dividends（官方实施口径），xdxr 原值保留在 `xdxr_fenhong`；`status=provisional`。
- `share_source_conflict`：送转合计差 > 0.005；主值取 dividends 的 B/T 拆分。
- `rights_price_conflict`：xdxr.peigujia 与 funding.issue_price 差 > 0.02；主值取 xdxr。
- xdxr-only 纯送转：`share_event_unclassified` + `share_reform_suspected`（2005–2013，含 2006 股改
  对价 725 行）/ `restructuring_suspected`（其余年份）；`status=provisional`；默认 **不**计入 TR 的
  (1+B+T)，须由调用方显式选择 `share_event_policy`。
- `placeholder_ex_date` / `status=quarantined`：quarantine-only 行；TR 序列只披露、不应用。
- `rights_price_missing` / `rights_ratio_missing` / `rights_missing_funding`：配股缺价/缺比例/缺 funding。
- xdxr-only 的现金(+送转)事件（实测 51 纯现金、62 现金+送转）是 CNINFO 分红源缺口，保留并应用，
  标 `xdxr_only_distribution`（`status=provisional`，仅用于审计提示）。
"""

from __future__ import annotations

import datetime as dt
import json
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping
from typing import Any

# ── 常量 ─────────────────────────────────────────────────────────────
CASH_TOL = 0.005
SHARE_TOL = 0.005
RIGHTS_PRICE_TOL = 0.02
FUNDING_MATCH_DAYS = 30

STATUS_COMPLETE = "complete"
STATUS_PROVISIONAL = "provisional"
STATUS_UNRESOLVED = "unresolved"
STATUS_QUARANTINED = "quarantined"

SHARE_CLASS_NONE = "none"
SHARE_CLASS_DISTRIBUTION = "distribution"
SHARE_CLASS_XDXR_ONLY_DISTRIBUTION = "xdxr_only_distribution"
SHARE_CLASS_XDXR_ONLY_SHARE = "xdxr_only_share"
SHARE_CLASS_SHARE_REFORM = "suspected_share_reform_consideration"
SHARE_CLASS_RESTRUCTURING = "suspected_restructuring_or_unclassified"
SHARE_CLASS_QUARANTINED = "quarantined_cash"
#: AlphaPilot opendata `splits/cn` 独有（DB 缺失）的送转事件：`bonus_per_share = numerator/denominator - 1`。
#: 注意 Alpha numerator 与 DB 送转合计 95/5,488 条有 >0.005 差异（见 alpha-overlay 报告），
#: 冲突时保留 DB 主值，仅 Alpha 独有/DB 无送转时采用。
SHARE_CLASS_ALPHA_SPLIT = "alpha_split"
#: AlphaPilot 偶发反向拆股/缩股（numerator < denominator → bonus 为负；实测 0 条）。
SHARE_CLASS_ALPHA_REVERSE = "alpha_reverse_split"

#: 默认计入 TR 的股份事件类别（dividends 官方送转/转增）。其余类别由调用方策略决定。
INCLUDE_DEFAULT_CLASSES = frozenset(
    {
        SHARE_CLASS_DISTRIBUTION,
        SHARE_CLASS_XDXR_ONLY_DISTRIBUTION,
        SHARE_CLASS_ALPHA_SPLIT,
        SHARE_CLASS_ALPHA_REVERSE,
    }
)
#: 股改对价类别：调用方用 `share_event_policy="include_share_reform"` 显式计入。
SHARE_REFORM_CLASSES = frozenset({SHARE_CLASS_SHARE_REFORM})
#: 其余未分类股份事件：用 `share_event_policy="include_all"` 显式计入。
UNCLASSIFIED_SHARE_CLASSES = frozenset(
    {SHARE_CLASS_RESTRUCTURING, SHARE_CLASS_XDXR_ONLY_SHARE}
)
#: 冲突/未分类/配额缺口等只提示、不阻止事件应用（配股缺价在 exercise 下由 total_return 阻止）。
FLAG_ORDER = (
    "cash_source_conflict",
    "share_source_conflict",
    "rights_price_conflict",
    "rights_price_missing",
    "rights_ratio_missing",
    "rights_missing_funding",
    "share_event_unclassified",
    "share_reform_suspected",
    "restructuring_suspected",
    "share_only_from_xdxr",
    "cash_only_from_xdxr",
    "xdxr_only_distribution",
    "placeholder_ex_date",
    "quarantine_overlap",
    # AlphaPilot overlay（actions-alpha-overlay.parquet）新增 flags。
    "alpha_only",
    "alpha_cash_added",
    "alpha_split_added",
    "alpha_cash_added_on_db",
    "alpha_share_added_on_db",
    "alpha_cash_conflict",
    "alpha_cash_minor_diff",
    "alpha_split_conflict",
    "alpha_split_minor_diff",
    "alpha_cash_missing",
    "alpha_split_missing",
    "alpha_overlap_quarantine_placeholder",
    "alpha_reverse_split",
    # placeholder 除权日修复 / alpha_only 现金升级（scripts/resolve_action_placeholder_dates.py）
    "resolved_placeholder_from_alpha_dividend",
    "resolved_alpha_only_cash_from_alpha_dividend",
)
#: 未在 FLAG_ORDER 内的 flag 仍会追加到末尾；此集合用于稳定排序。
_FLAG_INDEX = {name: i for i, name in enumerate(FLAG_ORDER)}


# ── 小工具 ───────────────────────────────────────────────────────────
def _num(value: Any) -> float:
    """把 None/NaN/字符串安全转为有限 float；NaN → 0.0（缺失按 0 处理，另由 flag 表达）。"""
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
    """date/datetime/Timestamp/ISO 字符串 → ``datetime.date``；NaT/空 → None。"""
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


def _flag(ev: dict[str, Any], name: str) -> None:
    if name not in ev["flags"]:
        ev["flags"].append(name)


def _new_event(code: str, day: dt.date) -> dict[str, Any]:
    return {
        "stock_code": code,
        "event_date": day,
        "cash_per_share": 0.0,
        "bonus_per_share": 0.0,
        "transfer_per_share": 0.0,
        "rights_ratio": None,
        "rights_price": None,
        "announcement_date": None,
        "dividend_source": None,
        "share_source": None,
        "rights_source": None,
        "rights_price_source": None,
        "xdxr_fenhong": None,
        "xdxr_songzhuangu": None,
        "xdxr_peigu": None,
        "xdxr_peigujia": None,
        "div_dividend_per_share": None,
        "div_stock_dividend": None,
        "div_transfer_share": None,
        "funding_issue_price": None,
        "funding_issue_shares": None,
        "funding_raise_funds": None,
        "funding_announce_date": None,
        "funding_list_date": None,
        "quarantine_reason": None,
        "share_event_class": SHARE_CLASS_NONE,
        "status": STATUS_COMPLETE,
        "flags": [],
        "sources": "",
        "_has_dividends": False,
        "_has_xdxr": False,
        "_has_funding": False,
        "_quarantined_only": False,
        "_cash_conflict": False,
        "_share_conflict": False,
        "_rights_conflict": False,
    }


def _event_or_new(
    events: dict[tuple[str, dt.date], dict[str, Any]],
    code: str,
    day: dt.date,
) -> dict[str, Any]:
    key = (code, day)
    ev = events.get(key)
    if ev is None:
        ev = _new_event(code, day)
        events[key] = ev
    return ev


# ── 三源归一 ─────────────────────────────────────────────────────────
def _apply_dividends(events: dict[tuple[str, dt.date], dict[str, Any]], rows: Iterable[Mapping[str, Any]]) -> None:
    for row in rows:
        code = str(row.get("stock_code") or "").strip()
        day = _date(row.get("ex_date"))
        if not code or day is None:
            continue
        ev = _event_or_new(events, code, day)
        ev["_has_dividends"] = True
        d = _num(row.get("dividend_per_share"))
        b = _num(row.get("stock_dividend"))
        t = _num(row.get("transfer_share"))
        ev["div_dividend_per_share"] = d
        ev["div_stock_dividend"] = b
        ev["div_transfer_share"] = t
        if d > 0:
            ev["cash_per_share"] = d
            ev["dividend_source"] = "dividends"
        if b > 0:
            ev["bonus_per_share"] = b
            ev["share_source"] = "dividends"
        if t > 0:
            ev["transfer_per_share"] = t
            ev["share_source"] = "dividends"
        ann = _date(row.get("announcement_date"))
        if ann is not None:
            ev["announcement_date"] = ann
        # 兼容未来 dividends 表若补上配股字段（当前正式库全 NULL，不依赖）。
        r = _num(row.get("rights_issue"))
        k = _num(row.get("rights_issue_price"))
        if r > 0:
            ev["rights_ratio"] = r
            ev["rights_source"] = "dividends"
            if k > 0:
                ev["rights_price"] = k
                ev["rights_price_source"] = "dividends"


def _apply_xdxr(events: dict[tuple[str, dt.date], dict[str, Any]], rows: Iterable[Mapping[str, Any]]) -> None:
    for row in rows:
        category = row.get("category")
        if category is not None and int(category) != 1:
            continue
        code = str(row.get("stock_code") or "").strip()
        day = _date(row.get("event_date"))
        if not code or day is None:
            continue
        ev = _event_or_new(events, code, day)
        ev["_has_xdxr"] = True
        fh = _num(row.get("fenhong"))
        sz = _num(row.get("songzhuangu"))
        pg = _num(row.get("peigu"))
        pj = _num(row.get("peigujia"))
        ev["xdxr_fenhong"] = fh
        ev["xdxr_songzhuangu"] = sz
        ev["xdxr_peigu"] = pg
        ev["xdxr_peigujia"] = pj
        # 现金：dividends 为主（官方实施口径）；缺失时 xdxr 补。
        if fh > 0:
            if ev["_has_dividends"]:
                d_primary = _num(ev["div_dividend_per_share"])
                if d_primary > 0:
                    if abs(fh - d_primary) > CASH_TOL:
                        _flag(ev, "cash_source_conflict")
                        ev["_cash_conflict"] = True
                else:
                    ev["cash_per_share"] = fh
                    ev["dividend_source"] = "xdxr"
                    _flag(ev, "cash_only_from_xdxr")
            else:
                ev["cash_per_share"] = fh
                ev["dividend_source"] = "xdxr"
                _flag(ev, "cash_only_from_xdxr")
        # 送转：dividends 分送/转；xdxr 只有合计 songzhuangu。
        if sz > 0:
            if ev["_has_dividends"]:
                d_share = _num(ev["div_stock_dividend"]) + _num(ev["div_transfer_share"])
                if d_share > 0:
                    if abs(sz - d_share) > SHARE_TOL:
                        _flag(ev, "share_source_conflict")
                        ev["_share_conflict"] = True
                else:
                    # 分红表未给送转、xdxr 给了合计：拆不出送/转，全记 bonus 并标未分类。
                    ev["bonus_per_share"] = sz
                    ev["share_source"] = "xdxr"
                    _flag(ev, "share_only_from_xdxr")
            else:
                ev["bonus_per_share"] = sz
                ev["share_source"] = "xdxr"
        # 配股：xdxr 每股比例 + 元/股配股价。
        if pg > 0:
            ev["rights_ratio"] = pg
            ev["rights_source"] = "xdxr"
            if pj > 0:
                ev["rights_price"] = pj
                ev["rights_price_source"] = "xdxr"
            # pj==0 时先不标 missing：funding.rights 可能补上 issue_price（如 600626 1993-06-21）；
            # 最终缺价在 `_classify_and_finalize` 按归一后的 rights_price 判定。


def _apply_funding_rights(
    events: dict[tuple[str, dt.date], dict[str, Any]],
    rows: Iterable[Mapping[str, Any]],
) -> None:
    """把 funding_events(rights) 按同股最近日期(±30d) 配到 xdxr 配股事件；未配到的单列。"""
    funding_rows: list[dict[str, Any]] = []
    for row in rows:
        if str(row.get("event_type") or "") != "rights":
            continue
        code = str(row.get("stock_code") or "").strip()
        list_day = _date(row.get("list_date")) or _date(row.get("announce_date"))
        if not code or list_day is None:
            continue
        funding_rows.append(
            {
                "stock_code": code,
                "list_day": list_day,
                "announce_day": _date(row.get("announce_date")),
                "issue_price": _num(row.get("issue_price")),
                "issue_shares": _num(row.get("issue_shares")),
                "raise_funds": _num(row.get("raise_funds")),
                "issue_price_raw": row.get("issue_price"),
            }
        )
    funding_rows.sort(key=lambda r: (r["stock_code"], r["list_day"]))

    # xdxr 配股事件（含与 dividends 同日合并后的）按股票分组，按日期取最近。
    rights_by_code: dict[str, list[tuple[dt.date, dict[str, Any]]]] = defaultdict(list)
    for ev in events.values():
        if _num(ev.get("rights_ratio")) > 0 and ev.get("rights_source") == "xdxr":
            rights_by_code[ev["stock_code"]].append((ev["event_date"], ev))
    for code in rights_by_code:
        rights_by_code[code].sort(key=lambda pair: pair[0])

    used: set[tuple[str, dt.date]] = set()
    for fr in funding_rows:
        code = fr["stock_code"]
        candidates = rights_by_code.get(code, [])
        best_i: int | None = None
        best_days = FUNDING_MATCH_DAYS + 1
        for idx, (xday, _ev) in enumerate(candidates):
            if (code, xday) in used:
                continue
            diff = abs((xday - fr["list_day"]).days)
            if diff <= FUNDING_MATCH_DAYS and diff < best_days:
                best_days = diff
                best_i = idx
        if best_i is None:
            # funding-only：有配股事实/价格，但缺配股比例（R=None）→ unresolved。
            ev = _event_or_new(events, code, fr["list_day"])
            ev["_has_funding"] = True
            ev["funding_issue_price"] = fr["issue_price_raw"]
            ev["funding_issue_shares"] = fr["issue_shares"]
            ev["funding_raise_funds"] = fr["raise_funds"]
            ev["funding_announce_date"] = fr["announce_day"]
            ev["funding_list_date"] = fr["list_day"]
            ev["rights_ratio"] = None
            ev["rights_source"] = "funding_only"
            if fr["issue_price"] > 0:
                ev["rights_price"] = fr["issue_price"]
                ev["rights_price_source"] = "funding"
            _flag(ev, "rights_ratio_missing")
            continue

        ev = candidates[best_i][1]
        used.add((ev["stock_code"], ev["event_date"]))  # type: ignore[arg-type]
        ev["_has_funding"] = True
        ev["funding_issue_price"] = fr["issue_price_raw"]
        ev["funding_issue_shares"] = fr["issue_shares"]
        ev["funding_raise_funds"] = fr["raise_funds"]
        ev["funding_announce_date"] = fr["announce_day"]
        ev["funding_list_date"] = fr["list_day"]
        x_price = _num(ev.get("rights_price"))
        if x_price <= 0 and fr["issue_price"] > 0:
            ev["rights_price"] = fr["issue_price"]
            ev["rights_price_source"] = "funding"
        elif x_price > 0 and fr["issue_price"] > 0:
            if abs(x_price - fr["issue_price"]) > RIGHTS_PRICE_TOL:
                _flag(ev, "rights_price_conflict")
                ev["_rights_conflict"] = True
            ev["rights_price_source"] = "xdxr+funding"


def _apply_quarantine(
    events: dict[tuple[str, dt.date], dict[str, Any]],
    rows: Iterable[Mapping[str, Any]],
) -> None:
    for row in rows:
        code = str(row.get("stock_code") or "").strip()
        day = _date(row.get("ex_date"))
        if not code or day is None:
            continue
        reason = row.get("quarantine_reason")
        key = (code, day)
        if key in events:
            ev = events[key]
            ev["quarantine_reason"] = reason
            _flag(ev, "quarantine_overlap")
            continue
        ev = _event_or_new(events, code, day)
        ev["_quarantined_only"] = True
        ev["quarantine_reason"] = reason
        ev["div_dividend_per_share"] = _num(row.get("dividend_per_share"))
        ev["div_stock_dividend"] = _num(row.get("stock_dividend"))
        ev["div_transfer_share"] = _num(row.get("transfer_share"))
        ev["cash_per_share"] = _num(row.get("dividend_per_share"))
        ev["bonus_per_share"] = _num(row.get("stock_dividend"))
        ev["transfer_per_share"] = _num(row.get("transfer_share"))
        if ev["cash_per_share"] > 0:
            ev["dividend_source"] = "quarantine"
        _flag(ev, "placeholder_ex_date")
        month_day = (day.month, day.day)
        if month_day not in {(6, 30), (12, 31)} and "placeholder" not in str(reason or ""):
            # 理论上 quarantine 全为占位日；非占位日的隔离行仍不得静默应用，单独标 reason。
            _flag(ev, "quarantine_unverified")


def _classify_and_finalize(ev: dict[str, Any]) -> dict[str, Any]:
    flags: list[str] = ev["flags"]
    day: dt.date = ev["event_date"]
    d = _num(ev["cash_per_share"])
    b = _num(ev["bonus_per_share"])
    t = _num(ev["transfer_per_share"])
    has_share = (b + t) > 0
    r = ev.get("rights_ratio")
    has_rights = r is not None and _num(r) > 0

    # ── 股份事件分类（不静默计入或丢弃）────────────────────────────
    share_class = SHARE_CLASS_NONE
    if ev["_quarantined_only"]:
        share_class = SHARE_CLASS_QUARANTINED
    elif has_share:
        if ev["_share_conflict"]:
            # 有 dividends 行且拆分已知：主值取 dividends；冲突 flag 已打。
            share_class = SHARE_CLASS_DISTRIBUTION
        elif ev.get("share_source") == "dividends":
            share_class = SHARE_CLASS_DISTRIBUTION
        elif ev.get("share_source") == "xdxr":
            if ev["_has_dividends"]:
                # dividends 有现金/无送转、xdxr 单独给 songzhuangu。
                share_class = SHARE_CLASS_XDXR_ONLY_SHARE
                _flag(ev, "share_event_unclassified")
            elif d > 0:
                # xdxr-only 的现金+送转：CNINFO 分红源缺口，保留并应用。
                share_class = SHARE_CLASS_XDXR_ONLY_DISTRIBUTION
                _flag(ev, "xdxr_only_distribution")
            elif dt.date(2005, 1, 1) <= day <= dt.date(2013, 12, 31):
                share_class = SHARE_CLASS_SHARE_REFORM
                _flag(ev, "share_event_unclassified")
                _flag(ev, "share_reform_suspected")
            else:
                share_class = SHARE_CLASS_RESTRUCTURING
                _flag(ev, "share_event_unclassified")
                _flag(ev, "restructuring_suspected")
    ev["share_event_class"] = share_class

    # ── 配股缺口 flag ─────────────────────────────────────────────
    if ev.get("rights_source") == "xdxr" and not ev["_has_funding"]:
        _flag(ev, "rights_missing_funding")
    if has_rights and _num(ev.get("rights_price")) <= 0:
        _flag(ev, "rights_price_missing")

    # ── status ─────────────────────────────────────────────────────
    if ev["_quarantined_only"]:
        status = STATUS_QUARANTINED
    elif "rights_ratio_missing" in flags or "rights_price_missing" in flags:
        status = STATUS_UNRESOLVED
    elif (
        ev["_cash_conflict"]
        or ev["_share_conflict"]
        or ev["_rights_conflict"]
        or share_class
        in {
            SHARE_CLASS_XDXR_ONLY_SHARE,
            SHARE_CLASS_SHARE_REFORM,
            SHARE_CLASS_RESTRUCTURING,
            SHARE_CLASS_XDXR_ONLY_DISTRIBUTION,
        }
    ):
        status = STATUS_PROVISIONAL
    else:
        status = STATUS_COMPLETE
    ev["status"] = status

    # ── provenance ─────────────────────────────────────────────────
    parts: list[str] = []
    if d > 0:
        parts.append(f"cash={ev.get('dividend_source') or 'unknown'}")
    if has_share:
        src = ev.get("share_source") or "unknown"
        if ev.get("share_source") == "xdxr" and ev["_has_dividends"]:
            src = "xdxr(+dividends_cash)"
        parts.append(f"share={src}")
    if r is not None:
        parts.append(f"rights_ratio={ev.get('rights_source') or 'unknown'}")
    if ev.get("rights_price") is not None:
        parts.append(f"rights_price={ev.get('rights_price_source') or 'unknown'}")
    ev["sources"] = ";".join(parts)

    # ── flags 稳定排序 ─────────────────────────────────────────────
    unique = list(dict.fromkeys(flags))
    unique.sort(key=lambda name: _FLAG_INDEX.get(name, len(FLAG_ORDER)))
    ev["flags"] = unique

    # 内部辅助键不再输出。
    for key in [k for k in ev if k.startswith("_")]:
        ev.pop(key, None)
    ev["event_date"] = day
    return ev


# ── 公共 API ─────────────────────────────────────────────────────────
def build_action_ledger(
    dividends_rows: Iterable[Mapping[str, Any]],
    xdxr_rows: Iterable[Mapping[str, Any]],
    funding_rows: Iterable[Mapping[str, Any]] = (),
    quarantine_rows: Iterable[Mapping[str, Any]] = (),
) -> list[dict[str, Any]]:
    """把四类源行归一为按 ``(stock_code, event_date)`` 唯一的事件账本。

    返回按 ``(stock_code, event_date)`` 升序排列的 list[dict]；``event_date`` 为
    ``datetime.date``；每行字段见模块 docstring / README。纯函数、可重复调用。
    """
    events: dict[tuple[str, dt.date], dict[str, Any]] = {}
    _apply_dividends(events, dividends_rows)
    _apply_xdxr(events, xdxr_rows)
    _apply_funding_rights(events, funding_rows)
    _apply_quarantine(events, quarantine_rows)
    rows = [_classify_and_finalize(ev) for ev in events.values()]
    rows.sort(key=lambda ev: (ev["stock_code"], ev["event_date"]))
    return rows


def has_flag(event: Mapping[str, Any], name: str) -> bool:
    flags = event.get("flags") or []
    if isinstance(flags, str):
        return name in flags.split(";")
    return name in flags


def event_is_applicable(event: Mapping[str, Any]) -> bool:
    """事件是否可进入 TR 计算：quarantined 占位行永不应用；其余按 flags 由 TR 层裁决。"""
    return str(event.get("status") or "") != STATUS_QUARANTINED


def share_event_included(event: Mapping[str, Any], policy: str = "verified_only") -> bool:
    """按策略判断 xdxr-only/股改送转是否计入 ``(1+B+T)``。

    policy:
    - ``verified_only``（默认）：仅 dividends 官方送转/转增 + xdxr-only 现金+送转；
    - ``include_share_reform``：再加入 2005–2013 疑似股改对价；
    - ``include_all``：所有未分类股份事件均计入（含重整转增等，须自行核实）。
    """
    cls = str(event.get("share_event_class") or SHARE_CLASS_NONE)
    if cls in INCLUDE_DEFAULT_CLASSES or cls == SHARE_CLASS_NONE:
        return True
    if policy == "include_share_reform":
        return cls in SHARE_REFORM_CLASSES
    if policy == "include_all":
        return cls in SHARE_REFORM_CLASSES or cls in UNCLASSIFIED_SHARE_CLASSES
    return False


def ledger_schema_columns() -> list[str]:
    """账本列顺序（staging Parquet 与空账本 DataFrame 共用）。"""
    return [
        "stock_code",
        "event_date",
        "cash_per_share",
        "bonus_per_share",
        "transfer_per_share",
        "rights_ratio",
        "rights_price",
        "announcement_date",
        "dividend_source",
        "share_source",
        "rights_source",
        "rights_price_source",
        "xdxr_fenhong",
        "xdxr_songzhuangu",
        "xdxr_peigu",
        "xdxr_peigujia",
        "div_dividend_per_share",
        "div_stock_dividend",
        "div_transfer_share",
        "funding_issue_price",
        "funding_issue_shares",
        "funding_raise_funds",
        "funding_announce_date",
        "funding_list_date",
        "quarantine_reason",
        "share_event_class",
        "status",
        "flags",
        "sources",
    ]


def ledger_to_dataframe(rows: Iterable[Mapping[str, Any]]):
    """list[dict] → pandas DataFrame（列顺序固定；``flags`` 存分号串）。"""
    import pandas as pd

    columns = ledger_schema_columns()
    records = []
    for row in rows:
        rec = {col: row.get(col) for col in columns}
        flags = rec.get("flags") or []
        if not isinstance(flags, str):
            rec["flags"] = ";".join(str(f) for f in flags)
        records.append(rec)
    frame = pd.DataFrame(records, columns=columns)
    if len(frame):
        frame["event_date"] = pd.to_datetime(frame["event_date"]).dt.date
        for col in ("announcement_date", "funding_announce_date", "funding_list_date"):
            frame[col] = pd.to_datetime(frame[col], errors="coerce")
    return frame


#: 便于外部读取的常量导出（与 total_return 的策略名对齐）。
SHARE_POLICIES = ("verified_only", "include_share_reform", "include_all")
SUBSCRIPTION_POLICIES = ("exercise", "lapse")


def summarize_ledger(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """账本覆盖/flag/类别统计（纯函数；build 脚本与测试共用）。"""
    events = [dict(r) for r in rows]
    from collections import Counter

    status_counts = Counter(str(e.get("status")) for e in events)
    flag_counts: Counter[str] = Counter()
    class_counts = Counter(str(e.get("share_event_class")) for e in events)
    sources_counts: Counter[str] = Counter()
    for ev in events:
        for flag in ev.get("flags") or []:
            flag_counts[str(flag)] += 1
        for part in str(ev.get("sources") or "").split(";"):
            if part:
                sources_counts[part.split("=")[0]] += 1
    rights_events = [e for e in events if _num(e.get("rights_ratio")) > 0 or "rights_ratio_missing" in (e.get("flags") or [])]
    stocks = {e["stock_code"] for e in events}
    unresolved_stocks = {
        e["stock_code"] for e in events if str(e.get("status")) == STATUS_UNRESOLVED
    }
    quarantined_only_stocks = {
        e["stock_code"]
        for e in events
        if str(e.get("status")) == STATUS_QUARANTINED
    }
    return {
        "events": len(events),
        "stocks": len(stocks),
        "status": dict(status_counts),
        "share_event_class": dict(class_counts),
        "flags": dict(flag_counts),
        "rights_events": len(rights_events),
        "rights_stocks": len({e["stock_code"] for e in rights_events}),
        "unresolved_stocks": sorted(unresolved_stocks),
        "quarantined_only_stocks": sorted(quarantined_only_stocks),
        "date_min": str(min((e["event_date"] for e in events), default="")),
        "date_max": str(max((e["event_date"] for e in events), default="")),
        "provenance_keys": dict(sources_counts),
    }


def events_to_jsonable(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """日期转 ISO 字符串，供 JSON 审计输出。"""
    out = []
    for row in rows:
        rec = dict(row)
        if isinstance(rec.get("event_date"), dt.date):
            rec["event_date"] = rec["event_date"].isoformat()
        for key in ("announcement_date", "funding_announce_date", "funding_list_date"):
            if isinstance(rec.get(key), dt.date):
                rec[key] = rec[key].isoformat()
        flags = rec.get("flags")
        if flags is not None and not isinstance(flags, str):
            rec["flags"] = [str(f) for f in flags]
        out.append(rec)
    return out


def dump_ledger_json(rows: Iterable[Mapping[str, Any]], path: str) -> None:
    """写 JSON 审计副本（UTF-8）。"""
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(events_to_jsonable(rows), handle, ensure_ascii=False, indent=1)
