"""构建公司行动归一账本 staging（只读正式库；不写正式库/共享 schema）。

用法（在仓库根目录，正式库默认 ``data/valuedashboard.duckdb`` 只读打开）::

    python scripts/build_corporate_action_ledger.py \
        --db D:/Mr.Q/掌控经济/value-dashboard/data/valuedashboard.duckdb \
        --out-dir .planning/2026-12-17-backtest-completion/actions-return-staging

产出（均在本目录，不触碰正式库）：
- ``corporate_action_ledger.parquet``：为 ``(stock_code, event_date)`` 唯一事件账本，
  每股口径 D/B/T/R/K + provenance 原始字段 + flags + share_event_class + status。
- ``terminal_flags.parquet``：``stock_meta.is_listed=false`` 的退市/换股终局 flags
  （``delist_settlement_missing``；**不**含结算价/换股比例）。
- ``build_stats.json``：事件/flag/status/覆盖统计 + 600030/601916/600036/600519 回归核对。
- ``sample_ledger_600030.json`` 等审计样本（600030/601916/600036/600519/600001）。

不修改正式库、不改 schema、不改 docs；staging 目录由调用方指定。
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

import duckdb
import pandas as pd

# 允许 `python scripts/build_corporate_action_ledger.py` 直接运行。
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.core.corporate_actions import (  # noqa: E402
    build_action_ledger,
    events_to_jsonable,
    ledger_to_dataframe,
    summarize_ledger,
)
from app.core.total_return import (  # noqa: E402
    compare_qfq_prices,
    compute_event_factors,
    compute_total_return_series,
)

DEFAULT_OUT_DIR = _REPO_ROOT / ".planning" / "2026-12-17-backtest-completion" / "actions-return-staging"
DEFAULT_DB = _REPO_ROOT / "data" / "valuedashboard.duckdb"

SAMPLE_CODES = ["600030", "601916", "600036", "600519", "600001"]
#: 回归基准（findings 手算/原始源实测；与 `actions-return-gapfill.json` / `qfq.json` 一致）。
REGRESSION_CASES: list[dict[str, Any]] = [
    {"code": "600030", "date": "2022-01-27", "sub": "exercise", "expected": 0.99642, "note": "配股 R=.15 K=14.43; 25.70->24.15"},
    {"code": "600030", "date": "2022-01-27", "sub": "lapse", "expected": 0.93969, "note": "不认缴/权利作废 24.15/25.70"},
    {"code": "600030", "date": "2022-08-26", "sub": "exercise", "expected": 0.991054, "note": "现金 D=.54; 20.12->19.40"},
    {"code": "601916", "date": "2023-06-27", "sub": "exercise", "expected": 0.983942, "note": "配股 R=.3 K=2.02; 2.74->2.54"},
    {"code": "601916", "date": "2023-06-27", "sub": "lapse", "expected": 0.927007, "note": "不认缴 2.54/2.74"},
    {"code": "600036", "date": "2010-03-15", "sub": "exercise", "expected": 0.972407, "note": "配股 R=.13 K=8.85; 16.12->14.89"},
    {"code": "600036", "date": "2013-09-05", "sub": "exercise", "expected": 1.022362, "note": "配股 R=.174 K=9.29; 10.66->10.66"},
    {"code": "600519", "date": "2024-06-19", "sub": "exercise", "expected": 1.00682, "note": "现金 D=30.876; 1521.5->1501.0"},
    {"code": "600519", "date": "2002-07-25", "sub": "exercise", "expected": 0.992885, "note": "转增1派6; 36.40->32.31"},
    {"code": "600519", "date": "2003-07-14", "sub": "exercise", "expected": 1.025603, "note": "送1派2; 25.70->23.78"},
]


def _rows_from_query(con: duckdb.DuckDBPyConnection, sql: str) -> list[dict[str, Any]]:
    cur = con.execute(sql)
    columns = [desc[0] for desc in cur.description]
    return [dict(zip(columns, row, strict=True)) for row in cur.fetchall()]


def load_action_sources(con: duckdb.DuckDBPyConnection) -> dict[str, list[dict[str, Any]]]:
    """只读加载四类源行（列名与正式库一致；不写库）。"""
    return {
        "dividends": _rows_from_query(
            con,
            """
            SELECT stock_code, ex_date, announcement_date, dividend_per_share,
                   stock_dividend, transfer_share, rights_issue, rights_issue_price
            FROM dividends
            """,
        ),
        "xdxr": _rows_from_query(
            con,
            """
            SELECT stock_code, event_date, category, fenhong, songzhuangu, peigu, peigujia
            FROM xdxr WHERE category = 1
            """,
        ),
        "funding_rights": _rows_from_query(
            con,
            """
            SELECT stock_code, event_type, announce_date, list_date,
                   issue_price, issue_shares, raise_funds
            FROM funding_events WHERE event_type = 'rights'
            """,
        ),
        "quarantine": _rows_from_query(
            con,
            """
            SELECT stock_code, ex_date, announcement_date, dividend_per_share,
                   stock_dividend, transfer_share, quarantine_reason
            FROM dividends_quarantine
            """,
        ),
    }


def load_terminal_flags(con: duckdb.DuckDBPyConnection) -> list[dict[str, Any]]:
    """退市/换股终局 flags：仅身份 + 本地价格/行动覆盖；结算一律 missing（结构化免费源无）。"""
    sql = """
    WITH p AS (
      SELECT stock_code, COUNT(*) AS price_rows, MIN(trade_date) AS first_price_date,
             MAX(trade_date) AS last_price_date
      FROM price_daily_raw GROUP BY stock_code
    ), x AS (
      SELECT stock_code, COUNT(*) AS xdxr_rows FROM xdxr GROUP BY stock_code
    ), d AS (
      SELECT stock_code, COUNT(*) AS dividend_rows FROM dividends GROUP BY stock_code
    )
    SELECT m.stock_code, m.name, m.listing_date, m.is_listed,
           COALESCE(p.price_rows, 0) AS price_rows,
           p.first_price_date, p.last_price_date,
           COALESCE(x.xdxr_rows, 0) AS xdxr_rows,
           COALESCE(d.dividend_rows, 0) AS dividend_rows
    FROM stock_meta m
    LEFT JOIN p ON p.stock_code = m.stock_code
    LEFT JOIN x ON x.stock_code = m.stock_code
    LEFT JOIN d ON d.stock_code = m.stock_code
    WHERE NOT m.is_listed
    ORDER BY m.stock_code
    """
    rows = _rows_from_query(con, sql)
    out: list[dict[str, Any]] = []
    for row in rows:
        code = str(row["stock_code"])
        if code.startswith(("200", "900")):
            group = "b_share"
        elif code.startswith("920"):
            group = "bj_920"
        else:
            group = "a_share"
        flags = ["delist_settlement_missing"]
        if row["price_rows"] == 0:
            flags.append("no_local_raw_price")
        if row["xdxr_rows"] == 0 and row["dividend_rows"] == 0:
            flags.append("no_local_action_events")
        if row["listing_date"] is None:
            flags.append("listing_date_missing")
        out.append(
            {
                "stock_code": code,
                "name": row["name"],
                "listing_date": row["listing_date"],
                "is_listed": bool(row["is_listed"]),
                "market_group": group,
                "price_rows": int(row["price_rows"]),
                "first_price_date": row["first_price_date"],
                "last_price_date": row["last_price_date"],
                "xdxr_rows": int(row["xdxr_rows"]),
                "dividend_rows": int(row["dividend_rows"]),
                "settlement_status": "delist_settlement_missing",
                "flags": ";".join(flags),
            }
        )
    return out


def _price_bars(con: duckdb.DuckDBPyConnection, code: str) -> list[dict[str, Any]]:
    cur = con.execute(
        """
        SELECT stock_code, trade_date, close, volume
        FROM price_daily_raw WHERE stock_code = ? ORDER BY trade_date
        """,
        [code],
    )
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row, strict=True)) for row in cur.fetchall()]


def _qfq_bars(con: duckdb.DuckDBPyConnection, code: str) -> list[dict[str, Any]]:
    cur = con.execute(
        "SELECT trade_date, close FROM price_daily_qfq WHERE stock_code = ? ORDER BY trade_date",
        [code],
    )
    return [{"trade_date": r[0], "close": r[1]} for r in cur.fetchall()]


def sample_regression(con: duckdb.DuckDBPyConnection, events: list[dict[str, Any]]) -> dict[str, Any]:
    """用账本 + 原始价做样本回归；同时核对 qfq 与 TR 的差（只对照）。"""
    ev_by_code: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in events:
        ev_by_code[ev["stock_code"]].append(ev)

    price_maps: dict[str, dict[dt.date, tuple[float, float]]] = {}
    for code in sorted({c["code"] for c in REGRESSION_CASES}):
        bars = _price_bars(con, code)
        by_day = {b["trade_date"]: b["close"] for b in bars}
        days = sorted(by_day)
        pmap: dict[dt.date, tuple[float, float]] = {}
        for i in range(1, len(days)):
            pmap[days[i]] = (by_day[days[i - 1]], by_day[days[i]])
        price_maps[code] = pmap

    checks: list[dict[str, Any]] = []
    skipped_cases: list[dict[str, Any]] = []
    for case in REGRESSION_CASES:
        code, day, sub = case["code"], dt.date.fromisoformat(case["date"]), case["sub"]
        pmap = price_maps[code]
        if not pmap or not ev_by_code.get(code):
            skipped_cases.append({"code": code, "event_date": case["date"], "reason": "fixture_absent"})
            continue
        factor_frame = compute_event_factors(
            ev_by_code[code], pmap, subscription=sub, share_event_policy="verified_only"
        )
        hit = factor_frame[factor_frame["event_date"] == day]
        actual = None if hit.empty else float(hit.iloc[0]["factor"])
        flags = "" if hit.empty else str(hit.iloc[0]["flags"])
        diff = None if actual is None else abs(actual - case["expected"])
        checks.append(
            {
                "code": code,
                "event_date": case["date"],
                "subscription": sub,
                "expected": case["expected"],
                "actual": actual,
                "abs_diff": diff,
                "pass": bool(diff is not None and diff <= 5e-4),
                "event_flags": flags,
                "note": case["note"],
            }
        )

    qfq_checks: list[dict[str, Any]] = []
    for code, day in [
        ("600030", "2022-01-27"),
        ("601916", "2023-06-27"),
        ("600036", "2010-03-15"),
        ("600036", "2013-09-05"),
    ]:
        raw = _price_bars(con, code)
        qfq = _qfq_bars(con, code)
        cmp_frame = compare_qfq_prices(raw, qfq)
        target = cmp_frame[cmp_frame["trade_date"] == dt.datetime.fromisoformat(day)]
        if target.empty:
            continue
        row = target.iloc[0]
        factor_frame = compute_event_factors(ev_by_code[code], price_maps[code])
        hit = factor_frame[factor_frame["event_date"] == dt.date.fromisoformat(day)]
        tr_factor = None if hit.empty else float(hit.iloc[0]["factor"])
        qfq_checks.append(
            {
                "code": code,
                "event_date": day,
                "raw_ratio": round(float(row["raw_ratio"]), 6),
                "qfq_ratio": round(float(row["qfq_ratio"]), 6),
                "tr_factor_exercise": None if tr_factor is None else round(tr_factor, 6),
                "qfq_minus_tr": None
                if tr_factor is None
                else round(float(row["qfq_ratio"]) - tr_factor, 6),
                "note": "qfq 只对照：不得当 TR；配股日 qfq≈除权参考价口径 q1",
            }
        )

    # 四个在市样本的全序列（含停牌日/配股日/送转日；未传 terminal → settled=False，仅 mark）。
    # 对比三种股份事件策略：verified_only / include_share_reform / include_all。
    series_demo: dict[str, Any] = {}
    for code in ("600030", "601916", "600036", "600519"):
        bars = _price_bars(con, code)
        if not bars or not ev_by_code.get(code):
            series_demo[code] = {"skipped": "fixture_absent"}
            continue
        per_policy: dict[str, Any] = {}
        for policy in ("verified_only", "include_share_reform", "include_all"):
            seq = compute_total_return_series(
                bars,
                ev_by_code[code],
                stock_code=code,
                share_event_policy=policy,
                unresolved_policy="stop",
            )
            per_policy[policy] = {
                "completion_status": seq.completion_status,
                "partial": seq.partial,
                "settled": seq.settled,
                "mark_return": None if seq.mark_return is None else round(seq.mark_return, 6),
                "total_return": None if seq.total_return is None else round(seq.total_return, 6),
                "bar_count": seq.bar_count,
                "provisional_events": len(seq.provisional_events),
                "excluded_events": len(seq.excluded_events),
                "unresolved_events": len(seq.unresolved_events),
                "flags": list(seq.flags),
            }
        series_demo[code] = per_policy
    terminal_demo = {
        "600001": {
            "note": "本地无 raw 价/无行动；Sina+Baostock 可补价与行动，但换股结算仍缺 → 不默认末行可兑现",
            "settlement_status": "delist_settlement_missing",
            "completion_status": "unsettled",
        }
    }
    return {
        "checks": checks,
        "skipped_cases": skipped_cases,
        "all_pass": bool(checks) and all(c["pass"] for c in checks),
        "qfq_reference_only": qfq_checks,
        "series_demo": series_demo,
        "terminal_demo": terminal_demo,
    }


def build(
    con: duckdb.DuckDBPyConnection,
    out_dir: str | Path,
    *,
    write: bool = True,
) -> dict[str, Any]:
    """构建并写出 staging；返回统计（纯只读数据库连接）。"""
    t0 = time.time()
    out = Path(out_dir)
    sources = load_action_sources(con)
    events = build_action_ledger(
        sources["dividends"], sources["xdxr"], sources["funding_rights"], sources["quarantine"]
    )
    summary = summarize_ledger(events)
    ledger_frame = ledger_to_dataframe(events)
    terminal = load_terminal_flags(con)

    stocks_with_price = int(
        con.execute("SELECT COUNT(DISTINCT stock_code) FROM price_daily_raw").fetchone()[0]
    )
    price_rows = int(con.execute("SELECT COUNT(*) FROM price_daily_raw").fetchone()[0])
    price_stocks = {
        r[0] for r in con.execute("SELECT DISTINCT stock_code FROM price_daily_raw").fetchall()
    }
    stock_events: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in events:
        stock_events[ev["stock_code"]].append(ev)
    complete_stocks = sorted(
        code
        for code, evs in stock_events.items()
        if all(
            e["status"] == "complete"
            and "cash_source_conflict" not in e["flags"]
            and "share_source_conflict" not in e["flags"]
            for e in evs
        )
    )
    provisional_stocks = sorted(
        {e["stock_code"] for e in events if e["status"] == "provisional"}
    )
    unresolved_stocks = sorted({e["stock_code"] for e in events if e["status"] == "unresolved"})
    quarantined_only_stocks = sorted(
        {e["stock_code"] for e in events if e["status"] == "quarantined"}
    )
    ledger_stocks = set(stock_events)
    coverage = {
        "stocks_with_raw_price": stocks_with_price,
        "price_rows": price_rows,
        "ledger_stocks": len(ledger_stocks),
        "stocks_with_price_and_ledger_events": len(price_stocks & ledger_stocks),
        "ledger_stocks_without_price": len(ledger_stocks - price_stocks),
        "stocks_all_events_complete": len(complete_stocks),
        "stocks_with_provisional_events": len(provisional_stocks),
        "stocks_with_unresolved_events": len(unresolved_stocks),
        "stocks_with_only_quarantined_placeholder_events": len(quarantined_only_stocks),
        "stocks_tr_computable_exercise_strict": len(
            (price_stocks & ledger_stocks) - set(unresolved_stocks)
        ),
        "note": (
            "stocks_tr_computable_exercise_strict = 有原始价且有账本事件、无 unresolved"
            "(xdxr 缺配股价 / funding-only 缺配股比例) 的股票数；仍可能含 provisional/占位/"
            "未分类股份事件(partial)，root 回测应按 completion_status/partial 披露。"
        ),
    }
    regression = sample_regression(con, events)

    stats: dict[str, Any] = {
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "db_read_only": True,
        "sources": {
            "dividends_rows": len(sources["dividends"]),
            "xdxr_cat1_rows": len(sources["xdxr"]),
            "funding_rights_rows": len(sources["funding_rights"]),
            "quarantine_rows": len(sources["quarantine"]),
        },
        "ledger": summary,
        "coverage": coverage,
        "terminal": {
            "rows": len(terminal),
            "with_local_price": sum(1 for t in terminal if t["price_rows"] > 0),
            "without_local_price": sum(1 for t in terminal if t["price_rows"] == 0),
            "market_group": dict(Counter(t["market_group"] for t in terminal)),
            "flag_counts": dict(Counter(f for t in terminal for f in t["flags"].split(";") if f)),
            "settlement_status": dict(Counter(t["settlement_status"] for t in terminal)),
            "note": "结构化免费源无退市结算/换股比例/继受代码；全部 settlement_status=delist_settlement_missing。",
        },
        "regression": regression,
        "elapsed_s": round(time.time() - t0, 2),
    }

    if write:
        out.mkdir(parents=True, exist_ok=True)
        ledger_frame.to_parquet(out / "corporate_action_ledger.parquet", index=False)
        terminal_frame = pd.DataFrame(terminal)
        for col in ("listing_date", "first_price_date", "last_price_date"):
            if col in terminal_frame.columns:
                terminal_frame[col] = pd.to_datetime(terminal_frame[col], errors="coerce")
        terminal_frame.to_parquet(out / "terminal_flags.parquet", index=False)
        (out / "build_stats.json").write_text(
            json.dumps(stats, ensure_ascii=False, indent=1, default=str), encoding="utf-8"
        )
        for code in SAMPLE_CODES:
            sample = [e for e in events if e["stock_code"] == code]
            (out / f"sample_ledger_{code}.json").write_text(
                json.dumps(events_to_jsonable(sample), ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
        flag_detail = {
            "by_flag": dict(Counter(f for e in events for f in e["flags"])),
            "status_by_year": {},
        }
        year_status: dict[str, Counter[str]] = defaultdict(Counter)
        for e in events:
            year_status[str(e["event_date"].year)][e["status"]] += 1
        flag_detail["status_by_year"] = {y: dict(c) for y, c in sorted(year_status.items())}
        (out / "ledger_breakdown.json").write_text(
            json.dumps(flag_detail, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    stats["wrote"] = str(out) if write else None
    stats["events_serialized"] = len(events)
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build staged corporate-action ledger (read-only formal DB)"
    )
    parser.add_argument("--db", default=str(DEFAULT_DB), help="formal DuckDB path (opened read_only)")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="staging output directory")
    parser.add_argument("--no-write", action="store_true", help="compute stats only, do not write parquet")
    args = parser.parse_args(argv)
    db_path = Path(args.db)
    if not db_path.exists():
        print(f"DB not found: {db_path}", file=sys.stderr)
        return 2
    con = duckdb.connect(str(db_path), read_only=True)
    try:
        stats = build(con, args.out_dir, write=not args.no_write)
    finally:
        con.close()
    print(
        json.dumps(
            {
                "events": stats["ledger"]["events"],
                "status": stats["ledger"]["status"],
                "flags_top": dict(
                    sorted(stats["ledger"]["flags"].items(), key=lambda kv: -kv[1])[:8]
                ),
                "coverage": stats["coverage"],
                "terminal_rows": stats["terminal"]["rows"],
                "regression_all_pass": stats["regression"]["all_pass"],
                "wrote": stats["wrote"],
                "elapsed_s": stats["elapsed_s"],
            },
            ensure_ascii=False,
            indent=1,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
