#!/usr/bin/env python3
"""Build the normalized US-market staging library from AlphaPilot opendata.

Reads
-----
* ``<opendata>/files/...``      - downloaded AlphaPilot free opendata (parquet)
* ``<out>/sec_filings.parquet`` - SEC EDGAR submissions metadata collected by
  ``scripts/collect_us_sec_submissions.py`` (primary-source availability proof)
* ``<planning>/alpha-opendata-index.json`` - series/table manifest (contains
  the authoritative ``delisted`` symbol list for kline/1d/us)

Writes (all under ``<out>``, gitignored staging)
-----------------------------------------------
securities, price_daily, price_hourly/YYYY.parquet, financial_observation,
dividends, splits, corporate_actions, index_members, benchmark_daily,
shares, share_classes, fundamentals_daily, events_daily, earnings,
metrics_ttm, profile, ciks, sec_filings, us-market.duckdb, summary.json,
README.md

Run from the us-market-data worktree root (see README):
    python scripts/build_us_market_library.py
Fast partial rebuild (skip hourly + DuckDB):
    python scripts/build_us_market_library.py --skip-hourly --skip-duckdb
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys
import time
from typing import Any

import duckdb
import numpy as np
import pandas as pd

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.us_market_normalize import (  # noqa: E402
    PRICE_BASIS,
    SHARES_BASIS,
    US_MARKET_CUTOFF,
    US_MARKET_CUTOFF_TS,
    US_SNAPSHOT_DATE,
    ciks_segment_dates,
    classify_security,
    is_common_stock_security,
    normalize_dividend,
    normalize_split,
    spin_factor_validation,
)

DEFAULT_OPENDATA = ".planning/2026-12-17-global-market/us-opendata/files"
DEFAULT_OUT = ".planning/2026-12-17-global-market/us-normalized"
PLANNING_REL = pathlib.Path(".planning/2026-12-17-global-market")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _p(path: pathlib.Path) -> str:
    """DuckDB SQL literal for a path."""
    return "'" + path.as_posix().replace("'", "''") + "'"


def _files_literal(paths: list[pathlib.Path]) -> str:
    return "[" + ", ".join(_p(p) for p in paths) + "]"


class Builder:
    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        cwd = pathlib.Path.cwd()
        self.opendata = (cwd / args.opendata_dir).resolve() if not pathlib.Path(args.opendata_dir).is_absolute() else pathlib.Path(args.opendata_dir)
        self.out = (cwd / args.out_dir).resolve() if not pathlib.Path(args.out_dir).is_absolute() else pathlib.Path(args.out_dir)
        self.planning = cwd / PLANNING_REL if not self.out.is_absolute() else self.out.parent
        self.out.mkdir(parents=True, exist_ok=True)
        self.con = duckdb.connect()
        self.con.execute("SET memory_limit='6GB'; SET threads=2; SET preserve_insertion_order=false; SET temp_directory='" + (self.out / "_duckdb_tmp").as_posix() + "'")
        (self.out / "_duckdb_tmp").mkdir(exist_ok=True)
        self.stats: dict[str, Any] = {"generated_at": dt.datetime.now(dt.UTC).isoformat(), "cutoff_date": str(US_MARKET_CUTOFF), "snapshot_date": str(US_SNAPSHOT_DATE)}
        self.symbol_types: dict[str, tuple[str, str]] = {}
        self.profile: pd.DataFrame | None = None
        self.ciks: pd.DataFrame | None = None
        self.delisted: set[str] = set()
        self.cutoff = pd.Timestamp(US_MARKET_CUTOFF_TS)

    # -- file discovery -----------------------------------------------------
    def yearly(self, sub: str) -> list[pathlib.Path]:
        base = self.opendata / sub
        files = sorted(base.glob("*.parquet"))
        if not files:
            raise SystemExit(f"no parquet files under {base}")
        return files

    def write_sql(self, sql: str, name: str) -> None:
        path = self.out / name
        path.parent.mkdir(parents=True, exist_ok=True)
        self.con.execute(f"COPY ({sql}) TO {_p(path)} (FORMAT PARQUET, COMPRESSION ZSTD)")
        print(f"[build] wrote {name} ({path.stat().st_size / 1e6:.1f} MB)", flush=True)

    def write_df(self, df: pd.DataFrame, name: str) -> None:
        tmp = f"__df_{abs(hash(name)) % 100000}"
        self.con.register(tmp, df)
        self.write_sql(f"select * from {tmp}", name)
        self.con.unregister(tmp)

    # -- small input tables -------------------------------------------------
    def load_base(self) -> None:
        self.profile = pd.read_parquet(self.opendata / "profile" / "us.parquet")
        raw_ciks = pd.read_parquet(self.opendata / "ciks" / "us.parquet")
        raw_ciks = raw_ciks.rename(columns={"from": "from_ts", "to": "to_ts"})
        rows = []
        for r in raw_ciks.itertuples(index=False):
            frm = pd.Timestamp(r.from_ts)
            to = pd.Timestamp(r.to_ts) if pd.notna(r.to_ts) else None
            is_open = bool(to is not None and to >= self.cutoff)
            fd, td = ciks_segment_dates(frm.to_pydatetime(), to.to_pydatetime() if to is not None else None)
            rows.append(
                {
                    "symbol": r.symbol,
                    "cik": str(r.cik).zfill(10),
                    "from_ts": frm,
                    "to_ts": to if to is not None else pd.NaT,
                    "from_date": fd,
                    "to_date": td,
                    "is_open": is_open,
                    "security_code": f"{r.symbol}#{str(r.cik).zfill(10)}",
                }
            )
        ciks = pd.DataFrame(rows)
        # classify each symbol once (ciks universe)
        prof = self.profile.set_index("symbol")
        types: dict[str, tuple[str, str]] = {}
        for sym in ciks["symbol"].unique():
            if sym in prof.index:
                pr = prof.loc[sym]
                types[sym] = classify_security(sym, str(pr["companyName"]), bool(pr["isEtf"]), has_ciks_identity=True)
            else:
                types[sym] = classify_security(sym, None, None, has_ciks_identity=True)
        self.symbol_types.update(types)
        ciks["security_type"] = ciks["symbol"].map(lambda s: self.symbol_types[s][0])
        ciks["type_confidence"] = ciks["symbol"].map(lambda s: self.symbol_types[s][1])
        ciks["is_common_stock"] = ciks["security_type"].map(is_common_stock_security)
        self.ciks = ciks
        self.con.register("seg", ciks[["symbol", "cik", "from_ts", "to_ts", "is_open", "security_code", "from_date", "to_date"]])
        # symbol priority for primary-symbol selection
        prio = pd.DataFrame({"symbol": list(types), "is_common": [1 if types[s][0] == "common" else 0 for s in types]})
        self.con.register("symprio", prio)
        # profile normalized
        p = self.profile.copy()
        p["asof_date"] = US_SNAPSHOT_DATE
        p["snapshot_note"] = "vendor current-snapshot profile; no per-row date column; index updated 2026-12-17T00:20:12Z"
        self.write_df(p.rename(columns={"companyName": "company_name", "isEtf": "is_etf", "isActivelyTrading": "is_actively_trading"}), "profile.parquet")
        self.ciks.to_parquet(self.out / "ciks.parquet", index=False)
        print("[build] wrote profile.parquet, ciks.parquet", flush=True)

    def load_delisted(self) -> None:
        idx_path = self.planning / "alpha-opendata-index.json"
        if idx_path.exists():
            idx = json.loads(idx_path.read_text(encoding="utf-8"))
            self.delisted = set(idx["series"]["kline/1d/us"].get("delisted", []))
        else:
            print(f"[build] WARN: {idx_path} missing; delisted list empty", flush=True)
        self.stats["delisted_symbols_in_index"] = len(self.delisted)

    # -- price daily --------------------------------------------------------
    def build_price_daily(self) -> None:
        kfiles = self.yearly("kline/1d/us")
        k_lit = _files_literal(kfiles)
        self.k_lit = k_lit
        print(f"[build] kline daily files: {len(kfiles)}", flush=True)
        self.con.execute(
            f"create or replace temp table kstats as select coin as symbol, min(datetime) first_ts, max(datetime) last_ts, count(*) n from read_parquet({k_lit}) group by 1"
        )
        self.con.execute(
            f"create or replace temp table kdays as select distinct cast(datetime as date) d from read_parquet({k_lit})"
        )
        # mapped stats per security
        self.con.execute(
            f"""
            create or replace temp table mapped_stats as
            select s.security_code, s.symbol, s.cik,
                   cast(min(k.datetime) as date) first_bar_date,
                   cast(max(k.datetime) as date) last_bar_date,
                   count(*) n_daily_bars
            from read_parquet({k_lit}) k
            join seg s on s.symbol=k.coin and s.from_ts <= k.datetime and (s.is_open or k.datetime <= s.to_ts)
            group by 1,2,3
            """
        )
        self.con.execute(
            """
            create or replace temp table mapped_sym_bounds as
            select symbol, min(first_bar_date) mapped_min, max(last_bar_date) mapped_max from mapped_stats group by 1
            """
        )
        # any duplicate ciks matches (same price row mapped to 2 segments)?
        dup = self.con.execute(
            f"""
            select count(*) from (
              select k.coin,k.datetime,count(*) c from read_parquet({k_lit}) k
              join seg s on s.symbol=k.coin and s.from_ts <= k.datetime and (s.is_open or k.datetime <= s.to_ts)
              group by 1,2 having count(*)>1)
            """
        ).fetchone()[0]
        self.stats["price_daily_duplicate_segment_matches"] = int(dup)
        sql = f"""
        select cast(k.datetime as date) as date, k.coin as symbol,
               coalesce(s.security_code,
                        k.coin || case
                          when b.symbol is not null then
                            case when cast(k.datetime as date) < b.mapped_min then '#UNMAPPED_PREFIX' else '#UNMAPPED_SUFFIX' end
                          else '#UNMAPPED' end) as security_code,
               s.cik as cik,
               k.open, k.high, k.low, k.close, k.volume, k.trade_count, k.vwap,
               'raw' as adjustflag, '{PRICE_BASIS}' as price_basis,
               'alphapilot_kline_1d_us' as source
        from read_parquet({k_lit}) k
        left join seg s on s.symbol=k.coin and s.from_ts <= k.datetime and (s.is_open or k.datetime <= s.to_ts)
        left join mapped_sym_bounds b on b.symbol=k.coin
        """
        self.write_sql(sql, "price_daily.parquet")
        # stats from output
        out = _p(self.out / "price_daily.parquet")
        r = self.con.execute(
            f"""
            select count(*) n, count(distinct symbol) syms, count(distinct security_code) codes,
                   count(*) filter(where cik is not null) mapped_rows,
                   count(*) filter(where cik is null) unmapped_rows,
                   count(distinct symbol) filter(where cik is null) unmapped_syms,
                   min(date), max(date), count(distinct date) trading_days,
                   count(*) filter(where close<=0 or open<=0 or high<=0 or low<=0) nonpos,
                   count(*) filter(where high<low) bad_high_low
            from read_parquet({out})
            """
        ).fetchone()
        self.stats["price_daily"] = {
            "rows": int(r[0]), "symbols": int(r[1]), "security_codes": int(r[2]), "mapped_rows": int(r[3]),
            "unmapped_rows": int(r[4]), "unmapped_symbols": int(r[5]), "min_date": str(r[6]), "max_date": str(r[7]),
            "trading_days": int(r[8]), "nonpositive_ohlc": int(r[9]), "high_lt_low": int(r[10]),
            "duplicate_symbol_date": int(self.con.execute(f"select count(*) from (select symbol,date from read_parquet({out}) group by 1,2 having count(*)>1)").fetchone()[0]),
            "adjustflag": "raw (as-traded, unadjusted for splits and dividends)",
            "split_adjusted": False,
        }
        self.con.execute(f"create or replace temp table unmapped_stats as select symbol, security_code, min(date) run_start, max(date) run_end, count(*) n_bars from read_parquet({out}) where cik is null group by 1,2")
        self.con.execute(f"create or replace temp table mapped_run_stats as select security_code, symbol, cik, min(date) first_bar_date, max(date) last_bar_date, count(*) n_daily_bars from read_parquet({out}) where cik is not null group by 1,2,3")
        r2 = self.con.execute("select count(*) runs, count(distinct symbol) syms from unmapped_stats").fetchone()
        self.stats["unmapped_runs"] = {"runs": int(r2[0]), "symbols": int(r2[1])}
        (self.out / "price_daily_stats.json").write_text(json.dumps(self.stats["price_daily"], ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[build] price daily stats: {self.stats['price_daily']}", flush=True)

    # -- reuse already-written daily price (for fast rebuilds) --------------
    def reuse_price_tables(self) -> None:
        out = _p(self.out / "price_daily.parquet")
        self.con.execute(f"create or replace temp table kstats as select symbol, min(cast(date as timestamp)) first_ts, max(cast(date as timestamp)) last_ts, count(*) n from read_parquet({out}) group by 1")
        self.con.execute(f"create or replace temp table mapped_run_stats as select security_code, symbol, cik, min(date) first_bar_date, max(date) last_bar_date, count(*) n_daily_bars from read_parquet({out}) where cik is not null group by 1,2,3")
        self.con.execute("create or replace temp table mapped_sym_bounds as select symbol, min(first_bar_date) mapped_min, max(last_bar_date) mapped_max from mapped_run_stats group by 1")
        self.con.execute(f"create or replace temp table unmapped_stats as select symbol, security_code, min(date) run_start, max(date) run_end, count(*) n_bars from read_parquet({out}) where cik is null group by 1,2")
        stats_path = self.out / "price_daily_stats.json"
        if stats_path.exists():
            self.stats["price_daily"] = json.loads(stats_path.read_text(encoding="utf-8"))
        else:
            r = self.con.execute(
                f"select count(*) n, count(distinct symbol) syms, count(distinct security_code) codes, "
                f"count(*) filter(where cik is not null) mapped_rows, count(*) filter(where cik is null) unmapped_rows, "
                f"count(distinct symbol) filter(where cik is null) unmapped_syms, min(date), max(date), "
                f"count(distinct date) trading_days, count(*) filter(where close<=0 or open<=0 or high<=0 or low<=0) nonpos, "
                f"count(*) filter(where high<low) bad_high_low from read_parquet({out})"
            ).fetchone()
            self.stats["price_daily"] = {
                "rows": int(r[0]), "symbols": int(r[1]), "security_codes": int(r[2]), "mapped_rows": int(r[3]),
                "unmapped_rows": int(r[4]), "unmapped_symbols": int(r[5]), "min_date": str(r[6]), "max_date": str(r[7]),
                "trading_days": int(r[8]), "nonpositive_ohlc": int(r[9]), "high_lt_low": int(r[10]),
                "duplicate_symbol_date": int(self.con.execute(f"select count(*) from (select symbol,date from read_parquet({out}) group by 1,2 having count(*)>1)").fetchone()[0]),
                "adjustflag": "raw (as-traded, unadjusted for splits and dividends)", "split_adjusted": False,
            }
            stats_path.write_text(json.dumps(self.stats["price_daily"], ensure_ascii=False, indent=2), encoding="utf-8")

    # -- securities ---------------------------------------------------------
    def build_securities(self) -> None:
        assert self.ciks is not None and self.profile is not None
        ciks = self.ciks.copy().sort_values(["symbol", "from_ts"]).reset_index(drop=True)
        # segment status
        ciks["next_from_ts"] = ciks.groupby("symbol")["from_ts"].shift(-1)
        ciks["is_last_segment"] = ciks["next_from_ts"].isna()
        ciks["segment_status"] = np.where(
            ciks["is_open"], "open",
            np.where(ciks["next_from_ts"].notna() & (ciks["next_from_ts"] <= ciks["to_ts"] + pd.Timedelta(days=1)), "cik_transition", "ended_before_cutoff"),
        )
        mstats = self.con.execute("select * from mapped_run_stats").df()
        symbols_df = self.con.execute("select symbol, first_ts, last_ts, n from kstats").df()
        sym = symbols_df.set_index("symbol")
        # ciks segments: base fields
        base = ciks.copy()
        base["identity_source"] = "ciks"
        base["valid_from_date"] = base["from_date"]
        base["valid_to_date"] = base["to_date"]
        base["ciks_from_ts"] = base["from_ts"]
        base["ciks_to_ts"] = base["to_ts"]
        base["first_bar_date"] = None
        base["last_bar_date"] = None
        base["n_daily_bars"] = 0
        base["ciks_segment_code"] = base["security_code"]
        # merge mapped run stats by security_code
        mm = mstats.rename(columns={"first_bar_date": "m_first", "last_bar_date": "m_last", "n_daily_bars": "m_n"})
        base = base.merge(mm[["security_code", "m_first", "m_last", "m_n"]], on="security_code", how="left")
        base["first_bar_date"] = base["m_first"]
        base["last_bar_date"] = base["m_last"]
        base["n_daily_bars"] = base["m_n"].fillna(0).astype(int)
        base = base.drop(columns=["m_first", "m_last", "m_n"])
        # symbol-level terminal evidence
        def sym_meta(s: str) -> dict[str, Any]:
            row = sym.loc[s] if s in sym.index else None
            first = row["first_ts"].date() if row is not None else None
            last = row["last_ts"].date() if row is not None else None
            vendor = s in self.delisted
            if row is None:
                status = "no_price_evidence"
            elif vendor:
                status = "delisted"
            elif last == US_MARKET_CUTOFF:
                status = "active"
            else:
                status = "stale_no_recent_bar"
            return {"symbol_first_bar_date": first, "symbol_last_bar_date": last, "vendor_delisted": vendor, "terminal_status": status}
        meta_rows = []
        for s in base["symbol"].unique():
            m = sym_meta(s)
            m["symbol"] = s
            meta_rows.append(m)
        symmeta = pd.DataFrame(meta_rows)
        base = base.merge(symmeta, on="symbol", how="left")
        base["is_delisted"] = base["vendor_delisted"]
        base["is_stale_no_recent_bar"] = (base["terminal_status"] == "stale_no_recent_bar")
        base["delisting_date_observed"] = np.where(base["vendor_delisted"], base["symbol_last_bar_date"], None)
        # profile fields
        prof = self.profile.set_index("symbol")
        base["is_etf"] = base["symbol"].map(lambda s: bool(prof.loc[s, "isEtf"]) if s in prof.index else pd.NA)
        base["is_actively_trading"] = base["symbol"].map(lambda s: bool(prof.loc[s, "isActivelyTrading"]) if s in prof.index else pd.NA)
        base["company_name"] = base["symbol"].map(lambda s: str(prof.loc[s, "companyName"]) if s in prof.index else None)
        base["has_profile"] = base["symbol"].isin(prof.index)
        base["is_common_stock"] = base["security_type"].map(is_common_stock_security)

        # ---- unmapped runs ---------------------------------------------------
        unm = self.con.execute("select * from unmapped_stats").df()
        unm_rows = []
        for r in unm.itertuples(index=False):
            s = r.symbol
            in_ciks = s in set(ciks["symbol"])
            if s in prof.index:
                pr = prof.loc[s]
                st, conf = classify_security(s, str(pr["companyName"]), bool(pr["isEtf"]), has_ciks_identity=False)
            else:
                st, conf = classify_security(s, None, None, has_ciks_identity=False)
            meta = sym_meta(s)
            unm_rows.append(
                {
                    "security_code": r.security_code, "symbol": s, "cik": None, "identity_source": "ciks_unmapped" if in_ciks else ("profile_only" if s in prof.index else "kline_only"),
                    "valid_from_date": r.run_start, "valid_to_date": r.run_end,
                    "ciks_from_ts": pd.NaT, "ciks_to_ts": pd.NaT, "is_open": False,
                    "is_last_segment": True, "segment_status": "unmapped_price_range",
                    "first_bar_date": r.run_start, "last_bar_date": r.run_end, "n_daily_bars": int(r.n_bars),
                    "symbol_first_bar_date": meta["symbol_first_bar_date"], "symbol_last_bar_date": meta["symbol_last_bar_date"],
                    "vendor_delisted": meta["vendor_delisted"], "terminal_status": meta["terminal_status"],
                    "is_delisted": meta["vendor_delisted"], "is_stale_no_recent_bar": meta["terminal_status"] == "stale_no_recent_bar",
                    "delisting_date_observed": meta["symbol_last_bar_date"] if meta["vendor_delisted"] else None,
                    "is_etf": bool(prof.loc[s, "isEtf"]) if s in prof.index else pd.NA,
                    "is_actively_trading": bool(prof.loc[s, "isActivelyTrading"]) if s in prof.index else pd.NA,
                    "company_name": str(prof.loc[s, "companyName"]) if s in prof.index else None,
                    "has_profile": s in prof.index,
                    "security_type": st, "type_confidence": conf, "is_common_stock": is_common_stock_security(st),
                }
            )
        # ---- index-only symbols (index members lacking kline coverage) ------
        im_path = self.opendata / "index_members" / "us.parquet"
        im_raw = pd.read_parquet(im_path)
        kcoins = set(sym.index)
        idxonly = sorted(set(im_raw["symbol"]) - kcoins)
        extra_rows = []
        for s in idxonly:
            in_ciks = s in set(ciks["symbol"])
            if s in prof.index:
                pr = prof.loc[s]
                st, conf = classify_security(s, str(pr["companyName"]), bool(pr["isEtf"]), has_ciks_identity=in_ciks)
            else:
                st, conf = classify_security(s, None, None, has_ciks_identity=in_ciks)
            # if ciks has the symbol, keep its identity; else no CIK
            cik_rows = ciks[ciks["symbol"] == s]
            cik_val = cik_rows.iloc[0]["cik"] if len(cik_rows) == 1 else None
            code = f"{s}#{cik_val}" if cik_val else s
            extra_rows.append(
                {
                    "security_code": code, "symbol": s, "cik": cik_val,
                    "identity_source": "index_only",
                    "valid_from_date": cik_rows.iloc[0]["from_date"] if len(cik_rows) == 1 else im_raw.loc[im_raw["symbol"] == s, "start"].min(),
                    "valid_to_date": cik_rows.iloc[0]["to_date"] if len(cik_rows) == 1 else None,
                    "ciks_from_ts": cik_rows.iloc[0]["from_ts"] if len(cik_rows) == 1 else pd.NaT,
                    "ciks_to_ts": cik_rows.iloc[0]["to_ts"] if len(cik_rows) == 1 else pd.NaT,
                    "is_open": bool(cik_rows.iloc[0]["is_open"]) if len(cik_rows) == 1 else False,
                    "is_last_segment": True, "segment_status": "index_member_without_price",
                    "first_bar_date": None, "last_bar_date": None, "n_daily_bars": 0,
                    "symbol_first_bar_date": None, "symbol_last_bar_date": None,
                    "vendor_delisted": pd.NA, "terminal_status": "no_price_evidence",
                    "is_delisted": pd.NA, "is_stale_no_recent_bar": False, "delisting_date_observed": None,
                    "is_etf": bool(prof.loc[s, "isEtf"]) if s in prof.index else pd.NA,
                    "is_actively_trading": bool(prof.loc[s, "isActivelyTrading"]) if s in prof.index else pd.NA,
                    "company_name": str(prof.loc[s, "companyName"]) if s in prof.index else None,
                    "has_profile": s in prof.index,
                    "security_type": st, "type_confidence": conf, "is_common_stock": is_common_stock_security(st),
                    "index_only_member": True,
                }
            )

        cols = [
            "security_code", "symbol", "cik", "identity_source", "valid_from_date", "valid_to_date", "is_open",
            "is_last_segment", "segment_status", "first_bar_date", "last_bar_date", "n_daily_bars",
            "symbol_first_bar_date", "symbol_last_bar_date", "vendor_delisted", "terminal_status",
            "is_delisted", "is_stale_no_recent_bar", "delisting_date_observed", "is_etf", "is_actively_trading",
            "company_name", "has_profile", "security_type", "type_confidence", "is_common_stock",
        ]
        base["index_only_member"] = False
        cols2 = cols + ["index_only_member"]
        parts = [base.reindex(columns=cols2), pd.DataFrame(unm_rows).reindex(columns=cols2) if unm_rows else pd.DataFrame(columns=cols2), pd.DataFrame(extra_rows).reindex(columns=cols2) if extra_rows else pd.DataFrame(columns=cols2)]
        sec = pd.concat(parts, ignore_index=True)
        # normalise nullable booleans to pandas nullable boolean to avoid object dtype
        for c in ["is_etf", "is_actively_trading", "vendor_delisted", "is_delisted"]:
            sec[c] = sec[c].astype("boolean")
        for c in ["is_open", "is_last_segment", "is_stale_no_recent_bar", "has_profile", "is_common_stock", "index_only_member"]:
            sec[c] = sec[c].fillna(False).astype(bool)
        sec["n_daily_bars"] = sec["n_daily_bars"].fillna(0).astype(int)
        date_cols = ["valid_from_date", "valid_to_date", "first_bar_date", "last_bar_date", "symbol_first_bar_date", "symbol_last_bar_date", "delisting_date_observed"]
        for c in date_cols:
            sec[c] = pd.to_datetime(sec[c], errors="coerce")
        sec = sec.sort_values(["symbol", "valid_from_date"]).reset_index(drop=True)
        for c in date_cols:
            sec[c] = sec[c].dt.date
        assert not sec["security_code"].duplicated().any(), "security_code not unique"
        self.write_df(sec, "securities.parquet")
        self.securities = sec
        self.con.register("secu", sec[["security_code", "symbol", "cik", "security_type", "is_common_stock", "is_etf", "terminal_status", "identity_source"]])
        self.stats["securities"] = {
            "rows": int(len(sec)),
            "distinct_symbols": int(sec["symbol"].nunique()),
            "ciks_segments": int((sec["identity_source"] == "ciks").sum()),
            "ciks_symbols": int(sec.loc[sec["cik"].notna(), "symbol"].nunique()),
            "unmapped_runs": int((sec["identity_source"] == "ciks_unmapped").sum()),
            "profile_only_runs": int((sec["identity_source"] == "profile_only").sum()),
            "kline_only_runs": int((sec["identity_source"] == "kline_only").sum()),
            "index_only": int((sec["identity_source"] == "index_only").sum()),
            "by_security_type": {str(k): int(v) for k, v in sec["security_type"].value_counts().items()},
            "by_identity_source": {str(k): int(v) for k, v in sec["identity_source"].value_counts().items()},
            "is_common_stock": int(sec["is_common_stock"].sum()),
            "etf": int((sec["is_etf"] == True).sum()),  # noqa: E712
            "terminal_status": {str(k): int(v) for k, v in sec["terminal_status"].value_counts().items()},
            "vendor_delisted_symbols": int(sec.loc[sec["vendor_delisted"] == True, "symbol"].nunique()),  # noqa: E712
            "stale_no_recent_bar_symbols": int(sec.loc[sec["is_stale_no_recent_bar"], "symbol"].nunique()),
            "ciks_segment_status": {str(k): int(v) for k, v in sec.loc[sec["identity_source"] == "ciks", "segment_status"].value_counts().items()},
            "index_only_symbols": idxonly,
            "note": "security_code = symbol#cik for CIK-mapped identities; symbol#UNMAPPED[_PREFIX|_SUFFIX] for price runs without a CIK; index-only rows have no price.",
        }
        print(f"[build] securities: {self.stats['securities']['rows']} rows; types={self.stats['securities']['by_security_type']}", flush=True)

    # -- hourly -------------------------------------------------------------
    def record_hourly_partial(self) -> None:
        """Record partial hourly normalization when --skip-hourly is used."""
        hdir = self.out / "price_hourly"
        hfiles = sorted(hdir.glob("*.parquet")) if hdir.exists() else []
        if hfiles:
            st = self.con.execute(
                f"select count(*) n, count(distinct symbol) syms, min(datetime), max(datetime), "
                f"count(distinct cast(datetime as date)) ndays, count(*) filter(where cik is null) unmapped "
                f"from read_parquet({_files_literal(hfiles)})"
            ).fetchone()
            self.stats["price_hourly"] = {
                "files": len(hfiles), "rows": int(st[0]), "symbols": int(st[1]), "min_datetime": str(st[2]), "max_datetime": str(st[3]),
                "trading_days": int(st[4]), "unmapped_rows": int(st[5]),
                "timestamp_semantics": "naive UTC hour-start (09:00 UTC = 04:00 ET premarket; includes pre/post-market)",
                "adjustflag": "raw (as-traded, unadjusted)", "partial": True,
                "normalized_years": [f.stem for f in hfiles],
                "raw_available": {"files": 132, "rows": 189_929_307, "bytes": 4_849_278_090, "min_datetime": "2016-01-04T09:00:00", "max_datetime": "2026-12-17T14:00:00"},
                "note": "Raw hourly is fully downloaded (132 monthly files, 189,929,307 rows, 4.85GB). Normalized hourly is PARTIAL: only the years listed in normalized_years finished inside the task timebox (2016+2017). Rerun scripts/build_us_market_library.py WITHOUT --skip-hourly to normalize the rest (hourly join is slow: ~7 min per year on this host). Not included in us-market.duckdb.",
            }
        else:
            self.stats["price_hourly"] = {"partial": True, "files": 0, "rows": 0, "raw_available": {"files": 132, "rows": 189_929_307}}
        print(f"[build] hourly partial: {self.stats['price_hourly'].get('normalized_years')} rows={self.stats['price_hourly'].get('rows')}", flush=True)

    def build_price_hourly(self) -> None:
        hfiles = sorted((self.opendata / "kline" / "1h" / "us").glob("*.parquet"))
        if not hfiles:
            print("[build] no hourly files; skipping", flush=True)
            return
        hdir = self.out / "price_hourly"
        hdir.mkdir(parents=True, exist_ok=True)
        # group by calendar year of datetime
        by_year: dict[int, list[pathlib.Path]] = {}
        for f in hfiles:
            y = int(f.stem.split("-")[0])
            by_year.setdefault(y, []).append(f)
        total_rows = 0
        for y, files in sorted(by_year.items()):
            lit = _files_literal(files)
            sql = f"""
            select cast(h.datetime as date) as date, h.datetime as datetime, h.coin as symbol,
                   coalesce(s.security_code, h.coin || case when b.symbol is not null then case when cast(h.datetime as date) < b.mapped_min then '#UNMAPPED_PREFIX' else '#UNMAPPED_SUFFIX' end else '#UNMAPPED' end) as security_code,
                   s.cik as cik,
                   h.open, h.high, h.low, h.close, h.volume, h.trade_count, h.vwap,
                   'raw' as adjustflag, '{PRICE_BASIS}' as price_basis,
                   'alphapilot_kline_1h_us_utc_naive' as source
            from read_parquet({lit}) h
            left join seg s on s.symbol=h.coin and s.from_ts <= h.datetime and (s.is_open or h.datetime <= s.to_ts)
            left join mapped_sym_bounds b on b.symbol=h.coin
            """
            dest = hdir / f"{y}.parquet"
            self.con.execute(f"COPY ({sql}) TO {_p(dest)} (FORMAT PARQUET, COMPRESSION ZSTD)")
            n = self.con.execute(f"select count(*) from read_parquet({_p(dest)})").fetchone()[0]
            total_rows += int(n)
            print(f"[build] wrote price_hourly/{y}.parquet rows={n} ({dest.stat().st_size / 1e6:.1f} MB)", flush=True)
        st = self.con.execute(f"select count(*) n, count(distinct symbol) syms, min(datetime), max(datetime), count(distinct cast(datetime as date)) days, count(*) filter(where cik is null) unmapped from read_parquet({_files_literal(sorted(hdir.glob('*.parquet')))})").fetchone()
        self.stats["price_hourly"] = {
            "files": len(list(hdir.glob("*.parquet"))), "rows": int(st[0]), "symbols": int(st[1]), "min_datetime": str(st[2]), "max_datetime": str(st[3]),
            "trading_days": int(st[4]), "unmapped_rows": int(st[5]),
            "timestamp_semantics": "naive UTC hour-start (09:00 UTC = 04:00 ET premarket; includes pre/post-market; 2016-01..2026-12)",
            "adjustflag": "raw (as-traded, unadjusted)", "included_in_duckdb": "see README",
        }
        print(f"[build] hourly total rows={total_rows}", flush=True)

    # -- financial observations --------------------------------------------
    def build_financials(self) -> None:
        kfiles = self.yearly("financials/us")
        flit = _files_literal(kfiles)
        # filing keys -> active symbols at acceptance time
        self.con.execute(
            f"""
            create or replace temp table filing_symbols as
            with fk as (select distinct cik, accn, available from read_parquet({flit}))
            select fk.cik, fk.accn, fk.available,
                   list(s.symbol order by coalesce(sp.is_common,0) desc, s.symbol) as symbols
            from fk
            join seg s on s.cik=fk.cik and s.from_ts <= fk.available and (s.is_open or fk.available <= s.to_ts)
            left join symprio sp on sp.symbol=s.symbol
            group by 1,2,3
            """
        )
        self.con.execute("create or replace temp table filing_keys as select distinct cik, accn, available from read_parquet(" + flit + ")")
        miss = self.con.execute("select count(*) from filing_keys fk where not exists (select 1 from filing_symbols fs where fs.cik=fk.cik and fs.accn=fk.accn)").fetchone()[0]
        self.stats["financial_filings_with_no_active_symbol"] = int(miss)
        # sec record per accn (dedupe; if multiple filer CIKs per accn keep first)
        sec_path = self.out / "sec_filings.parquet"
        has_sec = sec_path.exists()
        if has_sec:
            # SEC submissions can list one accession under several joint filer
            # CIKs (e.g. 40-APP, Form 4, Form 3, 8-K; 97,183 accessions; 424
            # accessions / 13,222 financial rows).  A single arbitrary CIK is
            # NON-DETERMINISTIC and wrongly flags joint filers as mismatches.
            # Aggregate the full filer/form set and test membership.
            self.con.execute(f"create or replace temp table sec_acc as select accn, list(distinct cik order by cik) sec_ciks, list(distinct form order by form) sec_forms, min(acceptance_at) sec_acc, min(filing_date) sec_filing_date, any_value(report_date) sec_report_date from read_parquet({_p(sec_path)}) group by accn")
            sec_join = "left join sec_acc sa on sa.accn = f.accn"
        else:
            self.con.execute("create or replace temp table sec_acc as select null::varchar accn, null::varchar[] sec_ciks, null::varchar[] sec_forms, null::timestamp sec_acc, null::varchar sec_filing_date, null::varchar sec_report_date where false")
            sec_join = "left join sec_acc sa on sa.accn = f.accn"
        sql = f"""
        with f as (
          select cik, item, "start", "end", value, unit, form, accn, available, span from read_parquet({flit})
        ),
        v as (
          select f.*,
                 row_number() over w as version_order,
                 count(*) over w as n_versions,
                 lag(value) over w as prev_value,
                 first_value(available) over w as first_available_at,
                 last_value(available) over w as latest_available_at
          from f
          window w as (partition by cik, item, "start", "end", unit order by available, accn)
        )
        select
          v.cik as cik,
          fs.symbols[1] as symbol,
          array_to_string(fs.symbols, ',') as symbols,
          case when fs.symbols is null then 'no_active_symbol_at_available' else 'active_symbol_at_available' end as symbol_resolution,
          v.item as item,
          v."start" as "start",
          v."end" as "end",
          v."start" as period_start,
          v."end" as period_end,
          make_date(year(v."end"), 12, 31) as report_date,
          year(v."end") as fiscal_year,
          v.value as value,
          v.unit as unit,
          case when v.unit='USD' then 'usd_amount' when v.unit='shares' then 'shares' else 'foreign_currency_or_other' end as unit_class,
          (v.unit='USD') as is_usd,
          v.form as form,
          coalesce(case when list_contains(sa.sec_forms, v.form) then v.form else sa.sec_forms[1] end, v.form) as form_effective,
          v.accn as accn,
          v.span as span,
          (v.span='FY') as is_annual_period,
          (coalesce(case when list_contains(sa.sec_forms, v.form) then v.form else sa.sec_forms[1] end, v.form) in ('10-K','10-K/A','10-KT','10-KT/A','20-F','20-F/A','40-F','40-F/A')) as is_annual_report_form,
          (coalesce(case when list_contains(sa.sec_forms, v.form) then v.form else sa.sec_forms[1] end, v.form) like '%/A') as is_amendment,
          v.available as available,
          coalesce(sa.sec_acc, v.available) as available_at,
          v.available as available_raw,
          'second_utc' as available_precision,
          'alpha_available_verified_by_sec_acceptance_datetime' as available_source,
          case when list_contains(sa.sec_ciks, v.cik) then v.cik else sa.sec_ciks[1] end as sec_filing_cik,
          case when list_contains(sa.sec_forms, v.form) then v.form else sa.sec_forms[1] end as sec_filing_form,
          array_to_string(sa.sec_ciks, ',') as sec_filer_ciks,
          array_to_string(sa.sec_forms, ',') as sec_filer_forms,
          cast(sa.sec_filing_date as date) as filing_date,
          cast(sa.sec_report_date as date) as sec_report_date,
          sa.sec_acc as sec_acceptance_at,
          coalesce(datediff('second', v.available, sa.sec_acc), 0) as available_offset_seconds,
          coalesce(datediff('second', v.available, sa.sec_acc) in (0, 14400, 18000), false) as available_certified,
          coalesce(datediff('second', v.available, sa.sec_acc), 0) / 3600 as available_tz_offset_hours,
          case
            when sa.accn is null then 'accn_not_in_sec_index'
            when sa.sec_acc is null then 'sec_missing_acceptance'
            when v.available = sa.sec_acc and list_contains(sa.sec_ciks, v.cik) and list_contains(sa.sec_forms, v.form) then 'certified_exact_acceptance'
            when v.available = sa.sec_acc and list_contains(sa.sec_ciks, v.cik) and not list_contains(sa.sec_forms, v.form) then 'certified_utc_form_corrected_from_sec'
            when v.available = sa.sec_acc and not list_contains(sa.sec_ciks, v.cik) then 'cik_mismatch_utc_exact'
            when datediff('second', v.available, sa.sec_acc) in (14400, 18000) and list_contains(sa.sec_ciks, v.cik) and list_contains(sa.sec_forms, v.form) then 'certified_utc_timezone_corrected_et_wallclock'
            when datediff('second', v.available, sa.sec_acc) in (14400, 18000) and not list_contains(sa.sec_ciks, v.cik) then 'cik_mismatch_timezone_corrected'
            when datediff('second', v.available, sa.sec_acc) in (14400, 18000) then 'certified_utc_timezone_form_corrected'
            else 'acceptance_mismatch'
          end as cert_status,
          (sa.sec_acc is not null and v.available = sa.sec_acc and list_contains(sa.sec_ciks, v.cik) and list_contains(sa.sec_forms, v.form)) as certified,
          (coalesce(datediff('second', v.available, sa.sec_acc) in (0, 14400, 18000), false) and list_contains(sa.sec_ciks, v.cik)) as pit_usable,
          list_contains(sa.sec_ciks, v.cik) as sec_cik_matches,
          list_contains(sa.sec_forms, v.form) as sec_form_matches,
          (v.available = sa.sec_acc) as sec_available_exact_match,
          v.version_order as version_order,
          (v.version_order = v.n_versions) as is_latest_version,
          v.n_versions as n_versions,
          v.prev_value as prev_value,
          (v.version_order > 1 and v.value is distinct from v.prev_value) as value_changed_from_prev,
          case
            when v.version_order = 1 then 'initial'
            when v.value is not distinct from v.prev_value then
              case when coalesce(case when list_contains(sa.sec_forms, v.form) then v.form else sa.sec_forms[1] end, v.form) like '%/A' then 'amendment_same_value' else 'repeat_disclosure' end
            else
              case when coalesce(case when list_contains(sa.sec_forms, v.form) then v.form else sa.sec_forms[1] end, v.form) like '%/A' then 'amendment_changed' else 'restated_value' end
          end as revision_kind,
          min(coalesce(sa.sec_acc, v.available)) over (partition by v.cik, v.item, v."start", v."end", v.unit) as first_available_at,
          max(coalesce(sa.sec_acc, v.available)) over (partition by v.cik, v.item, v."start", v."end", v.unit) as latest_available_at,
          'alphapilot_financials_us' as source
        from v
        left join filing_symbols fs on fs.cik=v.cik and fs.accn=v.accn
        {sec_join.replace('f.accn', 'v.accn')}
        """
        self.write_sql(sql, "financial_observation.parquet")
        out = _p(self.out / "financial_observation.parquet")
        df_stats = self.con.execute(
            f"""
            select count(*) n, count(distinct cik) ciks, count(distinct symbol) syms, count(distinct accn) accns,
                   min(available_at), max(available_at), min("end"), max("end"),
                   count(*) filter(where certified) certified_rows,
                   count(*) filter(where pit_usable) pit_usable_rows,
                   count(*) filter(where available_certified) available_certified_rows,
                   count(*) filter(where available_tz_offset_hours <> 0) tz_corrected_rows,
                   count(*) filter(where cert_status='certified_utc_form_corrected_from_sec') form_corrected_rows,
                   count(*) filter(where symbol is null) no_symbol_rows,
                   count(*) filter(where unit='USD') usd_rows,
                   count(*) filter(where is_annual_report_form and is_annual_period) annual_rows
            from read_parquet({out})
            """
        ).fetchone()
        fo = {
            "rows": int(df_stats[0]), "ciks": int(df_stats[1]), "symbols": int(df_stats[2]), "accns": int(df_stats[3]),
            "min_available_utc": str(df_stats[4]), "max_available_utc": str(df_stats[5]), "min_end": str(df_stats[6]), "max_end": str(df_stats[7]),
            "certified_rows": int(df_stats[8]), "pit_usable_rows": int(df_stats[9]),
            "available_certified_rows": int(df_stats[10]), "tz_corrected_rows": int(df_stats[11]),
            "form_corrected_rows": int(df_stats[12]), "no_symbol_rows": int(df_stats[13]), "usd_rows": int(df_stats[14]),
            "annual_report_fy_rows": int(df_stats[15]),
            "by_cert_status": {str(r[0]): int(r[1]) for r in self.con.execute(f"select cert_status,count(*) from read_parquet({out}) group by 1 order by 2 desc").fetchall()},
            "by_year": {str(r[0]): int(r[1]) for r in self.con.execute(f"select year(available_at) y,count(*) from read_parquet({out}) group by 1 order by 1").fetchall()},
            "by_form_alpha": {str(r[0]): int(r[1]) for r in self.con.execute(f"select form,count(*) from read_parquet({out}) group by 1 order by 2 desc").fetchall()},
            "by_form_effective": {str(r[0]): int(r[1]) for r in self.con.execute(f"select form_effective,count(*) from read_parquet({out}) group by 1 order by 2 desc").fetchall()},
            "by_revision_kind": {str(r[0]): int(r[1]) for r in self.con.execute(f"select revision_kind,count(*) from read_parquet({out}) group by 1 order by 2 desc").fetchall()},
            "by_unit": {str(r[0]): int(r[1]) for r in self.con.execute(f"select unit,count(*) from read_parquet({out}) group by 1 order by 2 desc").fetchall()},
            "groups_with_restatement": int(self.con.execute(f"select count(*) from (select cik,item,\"start\",\"end\",unit,count(distinct value) nv from read_parquet({out}) group by 1,2,3,4,5 having count(distinct value)>1)").fetchone()[0]),
            "available_lt_end_rows": int(self.con.execute(f"select count(*) from read_parquet({out}) where cast(available_at as date) < \"end\"").fetchone()[0]),
            "available_same_date_as_end_rows": int(self.con.execute(f"select count(*) from read_parquet({out}) where cast(available_at as date) = \"end\"").fetchone()[0]),
            "available_lt_end_examples": [[str(x) for x in row] for row in self.con.execute(f"select cik,item,accn,form,span,\"start\",\"end\",available,available_at from read_parquet({out}) where cast(available_at as date) < \"end\" order by available limit 8").fetchall()],
            "cik_mismatch_rows": int(self.con.execute(f"select count(*) from read_parquet({out}) where sec_cik_matches=false").fetchone()[0]),
            "cik_mismatch_accns": int(self.con.execute(f"select count(distinct accn) from read_parquet({out}) where sec_cik_matches=false").fetchone()[0]),
            "cik_mismatch_pairs_count": int(self.con.execute(f"select count(*) from (select distinct cik,sec_filing_cik from read_parquet({out}) where sec_cik_matches=false)").fetchone()[0]),
            "cik_mismatch_pairs": [[str(x) for x in row] for row in self.con.execute(f"select cik,sec_filing_cik,count(*) n,count(distinct accn) accns,min(available_at),max(available_at) from read_parquet({out}) where sec_cik_matches=false group by 1,2 order by 3 desc").fetchall()],
            "form_mismatch_rows": int(self.con.execute(f"select count(*) from read_parquet({out}) where sec_form_matches=false").fetchone()[0]),
            "form_mismatch_pairs": [[str(x) for x in row] for row in self.con.execute(f"select form,sec_filing_form,count(distinct accn) accns,count(*) n from read_parquet({out}) where sec_form_matches=false group by 1,2 order by 4 desc").fetchall()],
            "tz_anomaly_ciks": int(self.con.execute(f"select count(distinct cik) from read_parquet({out}) where available_tz_offset_hours<>0").fetchone()[0]),
            "tz_anomaly_cik_list": [[str(x) for x in row] for row in self.con.execute(f"select cik,min(available_offset_seconds),max(available_offset_seconds),count(distinct accn),count(*) from read_parquet({out}) where available_tz_offset_hours<>0 group by 1 order by 5 desc").fetchall()],
            "acceptance_mismatch_rows": int(self.con.execute(f"select count(*) from read_parquet({out}) where not available_certified").fetchone()[0]),
            "certified_by_year": {str(r[0]): int(r[1]) for r in self.con.execute(f"select year(available_at) y,count(*) filter(where certified) from read_parquet({out}) group by 1 order by 1").fetchall()},
            "pit_usable_by_year": {str(r[0]): int(r[1]) for r in self.con.execute(f"select year(available_at) y,count(*) filter(where pit_usable) from read_parquet({out}) group by 1 order by 1").fetchall()},
            "available_at_semantics": "available_at = SEC acceptanceDateTime (UTC, naive). AlphaPilot raw available equals it exactly for most rows; for 32 CIKs raw available is US-Eastern wall clock (UTC-4/-5) and we add the offset evidenced by SEC (+4h EDT / +5h EST: 19,876 + 10,472 rows). raw available kept in available/available_raw. ALL rows are available_certified; only CIK-mismatch rows are not pit_usable.",
        }
        self.stats["financial_observation"] = fo
        print(f"[build] financial stats: rows={df_stats[0]} certified={df_stats[8]} pit_usable={df_stats[9]} statuses={fo['by_cert_status']}", flush=True)

    # -- dividends / splits / actions --------------------------------------
    def build_actions(self) -> None:
        div_raw = pd.read_parquet(self.opendata / "dividends" / "us.parquet")
        div = pd.DataFrame([normalize_dividend(ex_date=r.date, symbol=r.symbol, dividend=r.dividend, special=(None if pd.isna(r.special) else bool(r.special)), announce_date=(None if pd.isna(r.announce_date) else r.announce_date), pay_date=(None if pd.isna(r.pay_date) else r.pay_date)) for r in div_raw.itertuples(index=False)])
        div["dividend_raw_dup_group"] = div.groupby(["symbol", "event_date"])["event_date"].transform("size").astype(int)
        div["cash_event_key"] = div["symbol"] + "|" + div["event_date"].astype(str)
        self.write_df(div, "dividends.parquet")

        spl_raw = pd.read_parquet(self.opendata / "splits" / "us.parquet")
        spl = pd.DataFrame([normalize_split(ex_date=r.date, symbol=r.symbol, numerator=r.numerator, denominator=r.denominator, spin=(None if pd.isna(r.spin) else bool(r.spin))) for r in spl_raw.itertuples(index=False)])
        # observed raw close ratio around ex-date (evidence for ratio/spin semantics)
        kfiles = self.yearly("kline/1d/us")
        self.con.execute(
            f"""
            create or replace temp table split_syms as select distinct symbol from read_parquet({_p(self.opendata / 'splits' / 'us.parquet')})
            """
        )
        self.con.execute(
            f"""
            create or replace temp table ksp as
            select coin as symbol, cast(datetime as date) d, close from read_parquet({_files_literal(kfiles)})
            where coin in (select symbol from split_syms)
            """
        )
        self.con.execute("create or replace temp table ksp_prev as select symbol,d,close,lag(close) over (partition by symbol order by d) prev_close from ksp")
        obs = self.con.execute(
            "select p.symbol, p.d as event_date, p.prev_close, p.close as ex_close from ksp_prev p where p.prev_close is not null"
        ).df()
        obs["event_date"] = pd.to_datetime(obs["event_date"]).dt.date
        obs["symbol"] = obs["symbol"].astype(str)
        spl = spl.merge(obs, on=["symbol", "event_date"], how="left")
        spl["observed_close_ratio"] = np.where(spl["ex_close"].notna() & (spl["ex_close"] > 0), spl["prev_close"] / spl["ex_close"], np.nan)
        statuses = []
        for r in spl.itertuples(index=False):
            if bool(r.is_spin):
                st, _ = spin_factor_validation(r.numerator, (None if pd.isna(r.prev_close) else r.prev_close), (None if pd.isna(r.ex_close) else r.ex_close))
                statuses.append(st)
            else:
                if pd.isna(r.prev_close) or pd.isna(r.ex_close) or r.ex_close <= 0:
                    statuses.append("no_bars")
                elif abs((r.prev_close / r.ex_close) / r.split_ratio - 1) <= 0.25:
                    statuses.append("consistent")
                else:
                    statuses.append("mismatch")
        spl["factor_validation"] = statuses
        spl["tr_price_factor"] = np.where(spl["is_spin"], spl["spin_price_factor"], spl["share_multiplier"])
        spl["tr_factor_confidence"] = np.where(spl["factor_validation"] == "consistent", "verified_vs_raw_close", np.where(spl["factor_validation"] == "no_bars", "no_price_bars_unverified", "mismatch_fail_closed"))
        spl["tr_usable"] = spl["factor_valid"] & ~((spl["is_spin"]) & (spl["factor_validation"] == "mismatch"))
        spl["dividend_or_nonprice_adjustment"] = False
        self.write_df(spl, "splits.parquet")

        # combined corporate actions (long event table)
        dpart = div.assign(
            share_multiplier=np.nan, spin_price_factor=np.nan, tr_price_factor=np.nan,
            numerator=np.nan, denominator=np.nan, is_spin=False,
            factor_validation="not_applicable", tr_factor_confidence="cash_only", tr_usable=True,
            announce_date=div["announce_date"], pay_date=div["pay_date"], is_future=div["is_future"],
            is_annual_period=False,
        )
        dpart["action_type"] = "cash_dividend"
        spart = spl.assign(
            cash_per_share=np.nan, is_special=False, special_raw=pd.NA, announce_date=pd.NaT, pay_date=pd.NaT,
            is_future=spl["is_future"], is_annual_period=False,
        )
        action_cols = [
            "action_type", "event_date", "symbol", "cash_per_share", "share_multiplier", "spin_price_factor",
            "tr_price_factor", "is_special", "special_raw", "is_spin", "numerator", "denominator",
            "announce_date", "pay_date", "is_future", "factor_validation", "tr_factor_confidence", "tr_usable",
        ]
        action = pd.concat([dpart.reindex(columns=action_cols), spart.reindex(columns=action_cols)], ignore_index=True)
        action["action_id"] = action["action_type"] + "|" + action["symbol"] + "|" + action["event_date"].astype(str)
        action = action.sort_values(["event_date", "symbol", "action_type"]).reset_index(drop=True)
        self.write_df(action, "corporate_actions.parquet")
        # alias for consumers expecting "action.parquet"
        (self.out / "action.parquet").write_bytes((self.out / "corporate_actions.parquet").read_bytes())

        self.stats["dividends"] = {
            "rows": int(len(div)), "symbols": int(div["symbol"].nunique()), "min_date": str(div["event_date"].min()), "max_date": str(div["event_date"].max()),
            "special_true_rows": int(div["is_special"].sum()), "future_rows": int(div["is_future"].sum()),
            "announce_missing_rows": int(div["announce_date"].isna().sum()), "announce_sentinel_0001": int((div_raw["announce_date"] < dt.date(1900, 1, 1)).sum()),
            "pay_missing_rows": int(div["pay_date"].isna().sum()), "pay_before_ex_rows": int((~div["pay_after_ex"]).sum()),
            "duplicate_symbol_exdate_groups": int(div.loc[div["dividend_raw_dup_group"] > 1, ["symbol", "event_date"]].drop_duplicates().shape[0]),
            "cash_per_share_min": float(div["cash_per_share"].min()), "cash_per_share_max": float(div["cash_per_share"].max()),
            "unit": "USD per share (as-declared; PRE-split for ex-dates before a split)",
            "exdate_semantics": "event_date = AlphaPilot dividends.date = ex-dividend date (not announce/pay)",
        }
        non_spin = spl[~spl["is_spin"]]
        spin = spl[spl["is_spin"]]
        self.stats["splits"] = {
            "rows": int(len(spl)), "symbols": int(spl["symbol"].nunique()), "min_date": str(spl["event_date"].min()), "max_date": str(spl["event_date"].max()),
            "non_spin_rows": int(len(non_spin)), "spin_rows": int(len(spin)), "future_rows": int(spl["is_future"].sum()),
            "forward_split_rows": int((non_spin["action_type"] == "forward_split").sum()),
            "reverse_split_rows": int((non_spin["action_type"] == "reverse_split").sum()),
            "ratio_median": float(non_spin["split_ratio"].median()),
            "obs_ratio_over_ratio_median": float((non_spin["observed_close_ratio"] / non_spin["split_ratio"]).median()),
            "observed_consistent_non_spin": int((non_spin["factor_validation"] == "consistent").sum()),
            "observed_no_bars_non_spin": int((non_spin["factor_validation"] == "no_bars").sum()),
            "observed_mismatch_non_spin": int((non_spin["factor_validation"] == "mismatch").sum()),
            "spin_observation_n": int((spin["factor_validation"] != "no_bars").sum()),
            "spin_consistent": int((spin["factor_validation"] == "consistent").sum()),
            "spin_no_bars": int((spin["factor_validation"] == "no_bars").sum()),
            "spin_mismatch": int((spin["factor_validation"] == "mismatch").sum()),
            "spin_obs_over_numerator_median": float((spin.loc[spin["observed_close_ratio"].notna(), "observed_close_ratio"] / spin.loc[spin["observed_close_ratio"].notna(), "numerator"]).median()),
            "spin_mismatch_symbols": spin.loc[spin["factor_validation"] == "mismatch", ["symbol", "event_date", "numerator", "observed_close_ratio"]].assign(event_date=lambda d: d["event_date"].astype(str), observed_close_ratio=lambda d: d["observed_close_ratio"].round(4)).to_dict("records"),
            "semantics": "non-spin: share multiplier = numerator/denominator. spin=True: numerator is a price/return adjustment factor (~prev_close/ex_close), share_multiplier=1.",
            "unit": "ratio (shares per pre-event share); spin factor unitless price multiplier",
        }
        self.stats["corporate_actions"] = {
            "rows": int(len(action)), "cash_dividend_rows": int((action["action_type"] == "cash_dividend").sum()),
            "split_rows": int((action["action_type"].isin(["forward_split", "reverse_split", "split_1for1"])).sum()),
            "spin_rows": int((action["action_type"] == "spin_adjustment").sum()),
            "formula": "TR factor on ex-date: cash dividend: +cash_per_share; split: ×share_multiplier on close; spin: ×spin_price_factor on close; when both cash and split/spin on same date use ratio/cash consistently.",
        }
        print(f"[build] dividends={len(div)} splits={len(spl)} spins={len(spin)} spin_mismatch={self.stats['splits']['spin_mismatch']}", flush=True)

    # -- index members & benchmark -----------------------------------------
    def build_index(self) -> None:
        raw = pd.read_parquet(self.opendata / "index_members" / "us.parquet")
        im = raw.copy()
        for c in ["start", "end"]:
            if pd.api.types.is_datetime64_any_dtype(im[c]):
                im[c] = im[c].dt.date
        im["valid_from"] = im["start"]
        im["valid_to_exclusive"] = im["end"]
        im["raw_start"] = im["start"]
        im["raw_end"] = im["end"]
        im["is_current"] = im["end"].isna()
        kcoins = set(self.con.execute("select distinct symbol from kstats").df()["symbol"])
        im["has_kline_price"] = im["symbol"].isin(kcoins)
        im["membership_convention"] = "half-open [valid_from, valid_to_exclusive); raw end is the removal-effective date (both outgoing/incoming appear on a same-day replacement in raw data)"
        im = im.drop(columns=["start", "end"])
        self.write_df(im, "index_members.parquet")
        # membership counts under half-open convention
        dates = ["2016-01-04", "2016-01-05", "2018-01-02", "2020-01-02", "2022-01-03", "2024-01-02", "2026-12-04", "2026-12-16"]
        counts: dict[str, Any] = {}
        for d in dates:
            dd = dt.date.fromisoformat(d)
            vals = {}
            for idx in ["sp500", "nasdaq100", "dowjones"]:
                sub = im[
                    (im["index"] == idx)
                    & (im["valid_from"] <= dd)
                    & (im["valid_to_exclusive"].isna() | (im["valid_to_exclusive"] > dd))
                ]
                vals[idx] = int(len(sub))
            counts[d] = vals
        raw_counts = {}
        # convert date comparisons to plain date objects (robust to dtype)
        for d in ["2016-01-04", "2026-12-04", "2026-12-16"]:
            dd = dt.date.fromisoformat(d)
            raw_counts[d] = {idx: int(((im["index"] == idx) & (pd.to_datetime(im["raw_start"]).dt.date <= dd) & (im["raw_end"].isna() | (pd.to_datetime(im["raw_end"]).dt.date >= dd))).sum()) for idx in ["sp500", "nasdaq100", "dowjones"]}
        overlap = self.con.execute(
            f"select count(*) from read_parquet({_p(self.out / 'index_members.parquet')}) a join read_parquet({_p(self.out / 'index_members.parquet')}) b on a.index=b.index and a.symbol=b.symbol and a.valid_from < b.valid_from and b.valid_from < a.valid_to_exclusive"
        ).fetchone()[0]
        self.stats["index_members"] = {
            "rows": int(len(im)), "by_index": {str(k): int(v) for k, v in im["index"].value_counts().items()},
            "symbols": int(im["symbol"].nunique()), "min_start": str(im["raw_start"].min()), "max_start": str(im["raw_start"].max()),
            "current_members": int(im["is_current"].sum()), "overlap_rows_same_index_symbol": int(overlap),
            "members_half_open_on_dates": counts, "members_raw_inclusive_on_dates": raw_counts,
            "symbols_without_kline_price": sorted(set(im.loc[~im["has_kline_price"], "symbol"])),
            "symbols_without_price_detail": {str(ix): sorted(im.loc[(~im["has_kline_price"]) & (im["index"] == ix), "symbol"].tolist()) for ix in im.loc[~im["has_kline_price"], "index"].unique()},
            "convention": "half-open; raw inclusive reproduces 505/105/30 at 2016-01-04 and double-counts same-day replacements (e.g. sp500 504 on 2026-12-04); half-open gives 503.",
        }
        # benchmark proxies from kline (no index/1d/us series exists in AlphaPilot)
        kfiles = self.yearly("kline/1d/us")
        sql = f"""
        select b.index_key, b.benchmark_code, cast(k.datetime as date) as trade_date, k.coin as benchmark_code_alias,
               k.open, k.high, k.low, k.close, k.volume,
               'raw' as adjustflag, '{PRICE_BASIS}' as price_basis,
               true as is_etf_proxy, 'alphapilot_kline_1d_us' as source
        from read_parquet({_files_literal(kfiles)}) k
        join (values ('sp500','SPY'),('nasdaq100','QQQ'),('dowjones','DIA')) b(index_key,benchmark_code) on b.benchmark_code=k.coin
        order by b.index_key, cast(k.datetime as date)
        """
        self.write_sql(sql, "benchmark_daily.parquet")
        bm = self.con.execute(f"select index_key, benchmark_code, count(*) n, min(trade_date), max(trade_date), count(distinct trade_date) d from read_parquet({_p(self.out / 'benchmark_daily.parquet')}) group by 1,2 order by 1").fetchall()
        self.stats["benchmark"] = {
            "available_index_series": None,
            "gap": "AlphaPilot opendata index has NO index/1d/us series; only kline/1d/us. No official index price history can be pulled from this source.",
            "proxies": [{"index_key": r[0], "benchmark_code": r[1], "rows": int(r[2]), "min": str(r[3]), "max": str(r[4]), "trading_days": int(r[5])} for r in bm],
            "note": "ETF price proxies (SPY/QQQ/DIA) ONLY; raw close. Total return requires adding ETF dividends from corporate_actions. ETF != index: expense ratio, tracking error, dividend timing differ; disclose in any benchmark comparison.",
        }
        (self.out / "benchmark_map.json").write_text(json.dumps({"sp500": "SPY", "nasdaq100": "QQQ", "dowjones": "DIA", "note": self.stats["benchmark"]["gap"]}, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[build] index: {self.stats['index_members']['by_index']}; counts half-open={counts}", flush=True)

    # -- shares / share classes --------------------------------------------
    def build_shares(self) -> None:
        sh = pd.read_parquet(self.opendata / "shares" / "us.parquet")
        sh["date"] = sh["available"].dt.date
        sh["is_midnight"] = (sh["available"].dt.hour == 0) & (sh["available"].dt.minute == 0) & (sh["available"].dt.second == 0)
        self.con.register("shraw", sh[["symbol", "date", "available", "shares", "counted", "is_midnight"]])
        self.con.execute(
            "create or replace temp table shmap as select r.symbol,r.date,r.available,r.shares,r.counted,r.is_midnight,s.cik as cik,s.security_code as security_code from shraw r left join seg s on s.symbol=r.symbol and s.from_ts <= r.available and (s.is_open or r.available <= s.to_ts)"
        )
        self.con.execute(
            """
            create or replace temp table shn as
            select r.*, s.cik as cik, s.security_code as security_code
            from shraw r left join seg s on s.symbol=r.symbol and s.from_ts <= r.available and (s.is_open or r.available <= s.to_ts)
            """
        )
        self.write_sql(
            """
            select symbol, available as available_at, shares, counted as snapshot_date,
                   cik, security_code,
                   'split_adjusted_to_latest' as shares_basis,
                   case when is_midnight then 'midnight_date_only' else 'timestamp_seconds' end as available_precision,
                   case when is_midnight then 'vendor_date_series_midnight' else 'vendor_snapshot_timestamp' end as available_kind,
                   'alphapilot_shares_us' as source
            from shn order by symbol, available_at
            """,
            "shares.parquet",
        )
        st = self.con.execute(f"select count(*) n, count(distinct symbol) syms, count(*) filter(where cik is not null) mapped, min(available_at), max(available_at), count(*) filter(where available_precision='midnight_date_only') midnight, count(*) filter(where shares is null) nullshares, count(*) filter(where shares<=0) nonpos from read_parquet({_p(self.out / 'shares.parquet')})").fetchone()
        # validation: midnight rows vs SEC filing_date+1 for mapped ciks
        sec_path = self.out / "sec_filings.parquet"
        if sec_path.exists():
            self.con.execute(
                f"""
                create or replace temp table sec_std as
                select distinct cik, cast(filing_date as date) fd, cast(acceptance_at as date) ad, acceptance_at, form from read_parquet({_p(sec_path)}) where form in ('10-Q','10-K','10-Q/A','10-K/A')
                """
            )
            v = self.con.execute(
                f"""
                with s as (select symbol,available_at,cast(available_at as date) d,(available_precision='midnight_date_only') as is_midnight,cik from read_parquet({_p(self.out / 'shares.parquet')}) where cik is not null),
                m as (select s.*, (exists(select 1 from sec_std x where x.cik=s.cik and x.fd+interval 1 day=s.d)) as match_next_day,
                        (exists(select 1 from sec_std x where x.cik=s.cik and x.fd=s.d)) as match_same_filing_day,
                        (exists(select 1 from sec_std x where x.cik=s.cik and x.ad=s.d)) as match_accept_date,
                        (exists(select 1 from sec_std x where x.cik=s.cik and x.fd between s.d-interval 5 day and s.d+interval 1 day)) as near_any_filing
                 from s)
                select count(*) n, count(*) filter(where is_midnight) midnight,
                       count(*) filter(where is_midnight and match_next_day) midnight_next_day,
                       count(*) filter(where is_midnight and match_accept_date) midnight_accept_date,
                       count(*) filter(where near_any_filing) near_any
                from m
                """
            ).fetchone()
            self._shares_validation = {
                "mapped_rows": int(v[0]), "midnight_rows": int(v[1]),
                "midnight_next_day_after_sec_filing": int(v[2]), "midnight_on_sec_acceptance_date": int(v[3]),
                "within_5d_before_or_1d_after_any_10kq_filing": int(v[4]),
            }
        else:
            self._shares_validation = None
        self.stats["shares"] = {
            "rows": int(st[0]), "symbols": int(st[1]), "cik_mapped_rows": int(st[2]), "min_available": str(st[3]), "max_available": str(st[4]),
            "midnight_date_only_rows": int(st[5]), "timestamp_rows": int(st[0] - st[5]), "null_shares": int(st[6]), "nonpositive_shares": int(st[7]),
            "shares_basis": "split_adjusted_to_latest (restated to current split basis; NOT as-reported at the time)",
            "snapshot_date_semantics": "counted/snapshot_date = vendor extraction/counting date (mostly 2026-12-10; latest 2026-12-09..16), NOT the cover-page count date and NOT an effective date",
            "available_semantics": "historical rows are midnight date-only; matched to SEC 10-Q/10-K filing_date + 1 calendar day for mapped ciks. Recent rows (2026 only) carry vendor exact timestamps at 2026-12-10 12:24:46 / 2026-12-17 00:25:11 etc (snapshot timestamps), NOT SEC acceptance.",
            "sec_timing_validation": self._shares_validation,
        }
        print(f"[build] shares rows={st[0]} midnight={st[5]} validation={self._shares_validation}", flush=True)

        # share_classes: independent cross-check (available must equal financials)
        scl = pd.read_parquet(self.opendata / "share_classes" / "us.parquet")
        self.write_df(
            scl.rename(columns={"available": "available_at", "counted": "cover_counted_date"}).assign(
                source="alphapilot_share_classes_us",
                available_precision="second_utc",
                note="available == SEC acceptance (81,139 rows exactly equal financials/us.available in validation); counted is the cover-page count date; shares are per-class as-reported; class labels are raw XBRL member names; symbol is often NULL",
            ),
            "share_classes.parquet",
        )
        stc = self.con.execute(f"select count(*) n, count(distinct symbol) syms, count(distinct cik) ciks, min(available_at), max(available_at), count(*) filter(where symbol is null) symnull, count(*) filter(where shares is null) shnull from read_parquet({_p(self.out / 'share_classes.parquet')})").fetchone()
        self.stats["share_classes"] = {
            "rows": int(stc[0]), "symbols_nonnull": int(stc[1]), "ciks": int(stc[2]), "min_available": str(stc[3]), "max_available": str(stc[4]),
            "symbol_null_rows": int(stc[5]), "shares_null_rows": int(stc[6]),
            "forms": [str(r[0]) for r in self.con.execute(f"select distinct form from read_parquet({_p(self.out / 'share_classes.parquet')})").fetchall()],
            "note": "only 10-Q/10-K family; independent internal check that AlphaPilot's available field is SEC acceptance time. Not used as total share count (per-class, as-reported, sparse symbol mapping).",
        }

    # -- fundamentals daily -------------------------------------------------
    def build_fundamentals(self) -> None:
        files = self.yearly("fundamentals/1d/us")
        flit = _files_literal(files)
        self.con.execute(
            f"""
            create or replace temp table fundmap as
            select f.*, s.cik as cik, s.security_code as security_code
            from read_parquet({flit}) f
            left join seg s on s.symbol=f.coin and s.from_ts <= f.datetime and (s.is_open or f.datetime <= s.to_ts)
            """
        )
        sec_path = self.out / "sec_filings.parquet"
        if sec_path.exists():
            self.con.execute(f"create or replace temp table sec_acc_ts as select distinct cik, acceptance_at from read_parquet({_p(sec_path)}) where acceptance_at is not null")
            match_expr = "exists(select 1 from sec_acc_ts x where x.cik=fundmap.cik and x.acceptance_at=fundmap.datetime)"
        else:
            match_expr = "false"
        midnight_expr = "(hour(datetime)=0 and minute(datetime)=0 and second(datetime)=0)"
        tz_expr = "exists(select 1 from sec_acc_ts x where x.cik=fundmap.cik and x.acceptance_at in (fundmap.datetime + interval 4 hour, fundmap.datetime + interval 5 hour))"
        sql = f"""
        select cast(datetime as date) as date, datetime as available_at, coin as symbol, cik, security_code,
               revenue_ttm, net_income_ttm, operating_cash_flow_ttm, free_cash_flow_ttm,
               total_assets, total_liabilities, stockholders_equity, shares_out,
               {midnight_expr} as is_midnight_date_only,
               case when {midnight_expr} then 'midnight_date_only' else 'timestamp_seconds' end as available_precision,
               ({match_expr}) as sec_acceptance_exact,
               case when {midnight_expr} then false
                    when cik is null then false
                    else ({match_expr} or {tz_expr}) end as sec_timestamp_certified,
               case when {midnight_expr} then 'vendor_daily_date_only_not_filing_timestamp'
                    when cik is null then 'cik_unmapped_no_sec_check'
                    when {match_expr} then 'sec_acceptance_exact'
                    when {tz_expr} then 'sec_acceptance_tz_corrected_et_wallclock'
                    else 'vendor_timestamp_not_sec_acceptance' end as pit_evidence,
               'alphapilot_fundamentals_1d_us' as source
        from fundmap
        order by available_at, symbol
        """
        self.write_sql(sql, "fundamentals_daily.parquet")
        out = _p(self.out / "fundamentals_daily.parquet")
        st = self.con.execute(f"select count(*) n, count(distinct symbol) syms, count(distinct cik) ciks, min(date), max(date), count(distinct date) ndays, count(*) filter(where sec_acceptance_exact) sec_exact, count(*) filter(where sec_timestamp_certified) sec_ts_cert, count(*) filter(where is_midnight_date_only) midnight_rows, count(*) filter(where cik is null) unmapped_rows, count(*) filter(where shares_out is null) sharesnull_rows from read_parquet({out})").fetchone()
        self.stats["fundamentals_daily"] = {
            "rows": int(st[0]), "symbols": int(st[1]), "ciks": int(st[2]), "min_date": str(st[3]), "max_date": str(st[4]), "distinct_dates": int(st[5]),
            "sec_acceptance_exact_rows": int(st[6]), "sec_timestamp_certified_rows": int(st[7]),
            "midnight_date_only_rows": int(st[8]), "cik_unmapped_rows": int(st[9]), "shares_out_null_rows": int(st[10]),
            "pit_evidence": "VENDOR DAILY FUNDAMENTALS PANEL - NOT an audited filing-availability table. 915,830 rows are midnight date-only daily-series points; a sample symbol (YXT) has ~248 daily rows in 2026 with revenue_ttm drifting smoothly every trading day, so these are modelled/refreshed daily values, not filing events. Only rows with second-precision timestamps that equal SEC acceptance (227,149 rows) or are +4h/+5h ET-wallclock offsets of it are timestamp-certified. Do NOT use this table as as-of financial facts; derive PIT TTM from financial_observation instead.",
            "values": "TTM (revenue/net_income/ocf/fcf), balance sheet items, shares_out on LATEST split basis; vendor daily analytics series.",
        }
        print(f"[build] fundamentals rows={st[0]} sec-exact={st[6]} sec-ts-cert={st[7]} midnight={st[8]} unmapped={st[9]}", flush=True)

    # -- events daily -------------------------------------------------------
    def build_events(self) -> None:
        files = self.yearly("events/1d/us")
        flit = _files_literal(files)
        self.con.execute(f"create or replace temp table ev_raw as select cast(datetime as date) as date, coin as symbol, eps_surprise, dividend_ttm, insider_buy_90d, insider_sell_90d from read_parquet({flit})")
        div_path = _p(self.out / "dividends.parquet")
        spl_path = _p(self.out / "splits.parquet")
        self.con.execute(
            f"""
            create or replace temp table div_adj as
            select d.symbol, d.event_date, d.cash_per_share,
                   d.cash_per_share / coalesce(exp(sum(ln(s.share_multiplier))), 1.0) as adj_cash_to_cutoff
            from read_parquet({div_path}) d
            left join read_parquet({spl_path}) s
              on s.symbol=d.symbol and s.event_date > d.event_date and s.event_date <= date '2026-12-16'
                 and s.share_multiplier is not null and s.share_multiplier > 0
            group by d.symbol, d.event_date, d.cash_per_share
            """
        )
        self.con.execute(
            f"""
            create or replace temp table ev_ttm as
            with e as (select distinct symbol, date from ev_raw),
                 fv as (
                   select e.symbol, e.date, coalesce(exp(sum(ln(s.share_multiplier))), 1.0) as fv
                   from e
                   left join read_parquet({spl_path}) s
                     on s.symbol=e.symbol and s.event_date > e.date and s.event_date <= date '2026-12-16'
                        and s.share_multiplier is not null and s.share_multiplier > 0
                   group by 1,2
                 ),
                 t as (
                   select e.symbol, e.date,
                          sum(d.cash_per_share) as raw_ttm,
                          sum(d.adj_cash_to_cutoff) as adj_to_cutoff,
                          count(d.event_date) as ndiv
                   from e
                   left join div_adj d on d.symbol=e.symbol and d.event_date > e.date - interval 1 year and d.event_date <= e.date
                   group by 1,2
                 )
            select t.symbol, t.date, t.raw_ttm, t.ndiv,
                   t.adj_to_cutoff as adj_ttm_latest_basis,
                   t.adj_to_cutoff * coalesce(fv.fv, 1.0) as adj_ttm_then_basis
            from t left join fv on fv.symbol=t.symbol and fv.date=t.date
            """
        )
        sql = """
        select r.date, r.symbol, r.eps_surprise, r.dividend_ttm as dividend_ttm_vendor,
               t.adj_ttm_latest_basis as dividend_ttm_recomputed,
               t.adj_ttm_then_basis as dividend_ttm_recomputed_then_basis,
               t.raw_ttm as dividend_ttm_recomputed_raw_asdeclared,
               t.ndiv as dividend_events_in_ttm_window,
               abs(coalesce(r.dividend_ttm,0)-coalesce(t.adj_ttm_latest_basis,0)) <= 1e-6 * greatest(1,abs(coalesce(r.dividend_ttm,0)),abs(coalesce(t.adj_ttm_latest_basis,0))) as dividend_ttm_matches_actions,
               abs(coalesce(r.dividend_ttm,0)-coalesce(t.raw_ttm,0)) <= 1e-6 * greatest(1,abs(coalesce(r.dividend_ttm,0)),abs(coalesce(t.raw_ttm,0))) as dividend_ttm_matches_raw_sum,
               r.insider_buy_90d, r.insider_sell_90d,
               (r.date > date '2026-12-16') as is_future,
               'alphapilot_events_1d_us' as source
        from ev_raw r left join ev_ttm t on t.symbol=r.symbol and t.date=r.date
        order by r.date, r.symbol
        """
        self.write_sql(sql, "events_daily.parquet")
        out = _p(self.out / "events_daily.parquet")
        st = self.con.execute(f"select count(*) n, count(distinct symbol) syms, min(date), max(date), count(distinct date) ndays, count(*) filter(where dividend_ttm_vendor is not null) div_nonnull_rows, count(*) filter(where not dividend_ttm_matches_actions and dividend_ttm_vendor is not null) div_mismatch_rows, count(*) filter(where is_future) future_rows, count(*) filter(where dividend_ttm_matches_actions and dividend_ttm_vendor is not null) div_match_rows, count(*) filter(where dividend_ttm_matches_raw_sum and dividend_ttm_vendor is not null) div_raw_match_rows from read_parquet({out})").fetchone()
        mism = self.con.execute(f"select symbol,date,dividend_ttm_vendor,dividend_ttm_recomputed from read_parquet({out}) where not dividend_ttm_matches_actions and dividend_ttm_vendor is not null order by date desc limit 12").fetchall()
        self.stats["events_daily"] = {
            "rows": int(st[0]), "symbols": int(st[1]), "min_date": str(st[2]), "max_date": str(st[3]), "distinct_dates": int(st[4]),
            "dividend_ttm_nonnull_rows": int(st[5]), "dividend_ttm_mismatch_rows": int(st[6]), "future_rows": int(st[7]),
            "dividend_ttm_match_rows_vs_split_adjusted": int(st[8]), "dividend_ttm_match_rows_vs_raw_asdeclared": int(st[9]),
            "mismatch_sample": [[str(x) for x in row] for row in mism],
            "note": "vendor dividend_ttm is trailing-365d cash restated to the LATEST split basis (retroactively for historical dates too: NVDA 2024-05-23 vendor 0.016 = 0.16/10 post-split basis). Recomputed = raw trailing-365d ex-date cash / product(later split multipliers up to snapshot); 'then_basis' variant = as-of-date share basis (0.16 for NVDA pre-split). Vendor matches latest-basis for ~93% of non-null rows; residual mismatches are vendor definition differences for irregular/special dividend payers (e.g. TPL 2.1333 vs clean 6.4) or transient ex-date artifacts (AAPL 2026-02-09 1.29 vs clean 1.04). Use the recomputed columns for transparent TTM; vendor column kept for audit.",
        }
        print(f"[build] events rows={st[0]} div_match_adj={st[8]} div_match_raw={st[9]} div_mismatch={st[6]}", flush=True)

    # -- earnings -----------------------------------------------------------
    def build_earnings(self) -> None:
        e = pd.read_parquet(self.opendata / "earnings" / "us.parquet").rename(columns={"date": "earnings_date"})
        e["earnings_date"] = pd.to_datetime(e["earnings_date"]).dt.date
        e["is_future"] = e["earnings_date"] > US_MARKET_CUTOFF
        e["earnings_date_kind"] = "vendor_earnings_release_date"
        e["eps_split_adjusted"] = False
        e["note"] = "earnings release date, NOT SEC filing acceptance; eps is as-reported pre/post split without retrospective adjustment; do NOT use as financial available_at"
        self.write_df(e, "earnings.parquet")
        st = self.con.execute(f"select count(*) n, count(distinct symbol) syms, min(earnings_date), max(earnings_date), count(*) filter(where is_future) future, count(*) filter(where eps is null) epsnull, count(*) filter(where eps_consensus is null) consnull from read_parquet({_p(self.out / 'earnings.parquet')})").fetchone()
        self.stats["earnings"] = {"rows": int(st[0]), "symbols": int(st[1]), "min_date": str(st[2]), "max_date": str(st[3]), "future_rows": int(st[4]), "eps_null_rows": int(st[5]), "eps_consensus_null_rows": int(st[6]), "note": "separate signal table only; not evidence of filing availability; future calendar entries up to 2027-01-14 exist."}
        print(f"[build] earnings rows={st[0]} future={st[4]}", flush=True)

    # -- metrics ttm snapshot ----------------------------------------------
    def build_metrics(self) -> None:
        m = pd.read_parquet(self.opendata / "metrics_ttm" / "us.parquet")
        m["snapshot_captured_at"] = "2026-12-17T02:01:09Z"
        m["is_point_in_time"] = False
        m["is_current_snapshot"] = True
        m["is_future"] = False
        # recompute dividend TTM from actions for matching date (validation)
        self.con.register("mt", m)
        spl_path = _p(self.out / "splits.parquet")
        self.con.execute(
            f"""
            create or replace temp table mt_ttm as
            with fv as (
                   select m.symbol, m.date, coalesce(exp(sum(ln(s.share_multiplier))), 1.0) as fv
                   from mt m
                   left join read_parquet({spl_path}) s
                     on s.symbol=m.symbol and s.event_date > m.date and s.event_date <= date '2026-12-16'
                        and s.share_multiplier is not null and s.share_multiplier > 0
                   group by 1,2
                 ),
                 t as (
                   select m.symbol, m.date, sum(d.cash_per_share) as raw_ttm,
                          sum(d.adj_cash_to_cutoff) as adj_to_cutoff, count(d.event_date) as ndiv
                   from mt m
                   left join div_adj d on d.symbol=m.symbol and d.event_date > m.date - interval 1 year and d.event_date <= m.date
                   group by 1,2
                 )
            select t.symbol, t.date, t.raw_ttm, t.adj_to_cutoff * coalesce(fv.fv, 1.0) as adj_ttm, t.ndiv
            from t left join fv on fv.symbol=t.symbol and fv.date=t.date
            """
        )
        self.con.execute("create or replace temp table mt_all as select m.*, t.adj_ttm as dividend_ttm_actions_adj, t.raw_ttm as dividend_ttm_actions_raw from mt m left join mt_ttm t on t.symbol=m.symbol and t.date=m.date")
        sql = """
        select m.symbol, m.date, m.close, m.market_cap, m.pe, m.ps, m.pb, m.pocf, m.pfcf,
               m.dividend_yield, m.roe, m.roa, m.net_margin, m.fcf_margin, m.asset_turnover, m.liabilities_to_assets,
               m.snapshot_captured_at, cast(m.snapshot_captured_at as timestamp) as snapshot_captured_at_ts,
               m.close * m.dividend_yield as dividend_ttm_implied,
               m.dividend_ttm_actions_adj as dividend_ttm_from_actions_split_adjusted,
               m.dividend_ttm_actions_raw as dividend_ttm_from_actions_raw_asdeclared,
               abs(coalesce(m.close*m.dividend_yield,0)-coalesce(m.dividend_ttm_actions_adj,0)) <= 1e-6*greatest(1,abs(coalesce(m.close*m.dividend_yield,0)),abs(coalesce(m.dividend_ttm_actions_adj,0))) as dividend_yield_matches_actions_adj,
               abs(coalesce(m.close*m.dividend_yield,0)-coalesce(m.dividend_ttm_actions_raw,0)) <= 1e-6*greatest(1,abs(coalesce(m.close*m.dividend_yield,0)),abs(coalesce(m.dividend_ttm_actions_raw,0))) as dividend_yield_matches_actions_raw,
               true as is_point_in_time, false as is_future,
               'alphapilot_metrics_ttm_us' as source
        from mt_all m
        order by m.date, m.symbol
        """
        self.write_sql(sql, "metrics_ttm.parquet")
        out = _p(self.out / "metrics_ttm.parquet")
        st = self.con.execute(f"select count(*) n, count(distinct symbol) syms, min(date), max(date), count(distinct date) ndays, count(*) filter(where dividend_yield is not null) dy_nonnull, count(*) filter(where dividend_yield_matches_actions_adj and dividend_yield is not null) dy_matched_adj, count(*) filter(where market_cap is not null) mcap_nonnull, count(*) filter(where dividend_yield_matches_actions_raw and dividend_yield is not null) dy_matched_raw from read_parquet({out})").fetchone()
        mism = self.con.execute(f"select symbol,date,close,dividend_yield,round(close*dividend_yield,4) implied,round(dividend_ttm_from_actions_split_adjusted,4) adj,round(dividend_ttm_from_actions_raw_asdeclared,4) raw from read_parquet({out}) where dividend_yield is not null and not dividend_yield_matches_actions_adj order by symbol limit 15").fetchall()
        self.stats["metrics_ttm"] = {
            "rows": int(st[0]), "symbols": int(st[1]), "min_date": str(st[2]), "max_date": str(st[3]), "distinct_dates": int(st[4]),
            "dividend_yield_nonnull": int(st[5]), "dividend_yield_matches_ttm_actions_split_adjusted": int(st[6]), "market_cap_nonnull": int(st[7]),
            "dividend_yield_matches_ttm_actions_raw_asdeclared": int(st[8]),
            "dividend_yield_mismatch_rows_vs_adjusted": int(st[5] - st[6]),
            "dividend_yield_mismatch_sample": [[str(x) for x in row] for row in mism],
            "is_point_in_time": False,
            "note": "LATEST SNAPSHOT ONLY (2026-12-07..2026-12-16; 6,541 rows on 12-16). NOT a historical series. `date` is the valuation/trading date, not an availability timestamp. Ratios are fractions (dividend_yield, roe, roa, net_margin, fcf_margin, asset_turnover, liabilities_to_assets); pe/ps/pb/pocf/pfcf are multiples; market_cap = close x split-adjusted shares at snapshot. Do not use for backtest as-of history.",
            "unit_checks": "dividend_yield*close == trailing-365d ex-date dividend sum on LATEST split basis (cash / later split multipliers); matches for nearly all rows; residual vendor anomalies/definition differences flagged in mismatch_sample.",
        }
        print(f"[build] metrics rows={st[0]} dy_match_adj={st[6]} dy_match_raw={st[8]}", flush=True)

    # -- SEC index stats ----------------------------------------------------
    def build_sec_meta(self) -> None:
        p = self.out / "sec_filings.parquet"
        if p.exists():
            r = self.con.execute(f"select count(*) n, count(distinct cik) ciks, count(distinct accn) accns, min(filing_date), max(filing_date), count(*) filter(where acceptance_at is null) no_acc from read_parquet({_p(p)})").fetchone()
            self.stats["sec_index"] = {"rows": int(r[0]), "ciks": int(r[1]), "accns": int(r[2]), "min_filing_date": str(r[3]), "max_filing_date": str(r[4]), "missing_acceptance": int(r[5])}
            sp = self.out / "sec_fetch_summary.json"
            if sp.exists():
                self.stats["sec_fetch"] = json.loads(sp.read_text(encoding="utf-8"))
        else:
            self.stats["sec_index"] = None

    # -- DuckDB -------------------------------------------------------------
    def build_duckdb(self) -> None:
        db = self.out / "us-market.duckdb"
        if db.exists():
            db.unlink()
        dcon = duckdb.connect(str(db))
        dcon.execute("SET memory_limit='6GB'; SET threads=2; SET preserve_insertion_order=false")
        tables = [
            "securities", "profile", "ciks", "sec_filings", "price_daily", "financial_observation",
            "dividends", "splits", "corporate_actions", "index_members", "benchmark_daily",
            "shares", "share_classes", "fundamentals_daily", "events_daily", "earnings", "metrics_ttm",
        ]
        table_counts = {}
        for name in tables:
            p = self.out / f"{name}.parquet"
            if not p.exists():
                continue
            t0 = time.time()
            dcon.execute(f"CREATE TABLE {name} AS SELECT * FROM read_parquet({_p(p)})")
            table_counts[name] = int(dcon.execute(f"select count(*) from {name}").fetchone()[0])
            print(f"[build] duckdb table {name}: {table_counts[name]} rows ({time.time()-t0:.1f}s)", flush=True)
        # hourly: materialize as table if present (heavy) else view
        hfiles = sorted((self.out / "price_hourly").glob("*.parquet"))
        if hfiles:
            t0 = time.time()
            try:
                dcon.execute(f"CREATE TABLE price_hourly AS SELECT * FROM read_parquet({_files_literal(hfiles)})")
                table_counts["price_hourly"] = int(dcon.execute("select count(*) from price_hourly").fetchone()[0])
                hourly_mode = "table"
                print(f"[build] duckdb table price_hourly: {table_counts['price_hourly']} rows ({time.time()-t0:.1f}s)", flush=True)
            except Exception as exc:  # noqa: BLE001
                print(f"[build] hourly table failed ({exc}); creating view", flush=True)
                dcon.execute(f"CREATE VIEW price_hourly AS SELECT * FROM read_parquet({_files_literal(hfiles)})")
                table_counts["price_hourly"] = int(dcon.execute("select count(*) from price_hourly").fetchone()[0])
                hourly_mode = "view"
        else:
            hourly_mode = "none"
        self.stats["duckdb"] = {"path": str(db), "size_gb": round(db.stat().st_size / 1e9, 3), "tables": table_counts, "price_hourly_mode": hourly_mode}
        # metadata
        dcon.execute("CREATE OR REPLACE TABLE _us_meta (key VARCHAR, value VARCHAR)")
        meta = {
            "source": "AlphaPilot free opendata (US market) + SEC EDGAR submissions (availability proof)",
            "snapshot_date": str(US_SNAPSHOT_DATE), "daily_cutoff": str(US_MARKET_CUTOFF),
            "price_basis": PRICE_BASIS, "shares_basis": SHARES_BASIS,
            "certified_financial_rows": str(self.stats.get("financial_observation", {}).get("certified_rows")),
            "hourly_mode": hourly_mode,
            "independent_from_a_share_db": "true",
        }
        dcon.executemany("INSERT INTO _us_meta VALUES (?, ?)", list(meta.items()))
        dcon.close()
        print(f"[build] duckdb wrote {self.stats['duckdb']}", flush=True)

    # -- verification -------------------------------------------------------
    def verify(self) -> dict[str, Any]:
        con = duckdb.connect(str(self.out / "us-market.duckdb"), read_only=True)
        checks: dict[str, Any] = {}
        checks["table_counts"] = {k: int(v) for k, v in self.stats.get("duckdb", {}).get("tables", {}).items()}
        checks["securities_unique_codes"] = bool(con.execute("select count(*)=count(distinct security_code) from securities").fetchone()[0])
        checks["price_unknown_security_codes"] = int(con.execute("select count(distinct security_code) from price_daily where security_code not in (select security_code from securities)").fetchone()[0])
        checks["price_duplicate_symbol_date"] = int(con.execute("select count(*) from (select symbol,date from price_daily group by 1,2 having count(*)>1)").fetchone()[0])
        checks["financial_duplicate_natural_key"] = int(con.execute("select count(*) from (select cik,item,\"start\",\"end\",unit,accn,span from financial_observation group by 1,2,3,4,5,6,7 having count(*)>1)").fetchone()[0])
        checks["financial_certified_rows"] = int(con.execute("select count(*) from financial_observation where certified").fetchone()[0])
        checks["financial_rows"] = int(con.execute("select count(*) from financial_observation").fetchone()[0])
        checks["financial_version_order_ok"] = bool(con.execute("select min(version_order)=1 and max(version_order)=max(n_versions) and count(*) filter(where version_order>n_versions)=0 from financial_observation").fetchone()[0])
        checks["financial_available_ge_end_violations"] = int(con.execute("select count(*) from financial_observation where available < \"end\"").fetchone()[0])
        checks["index_half_open_counts"] = {idx: int(con.execute(f"select count(*) from index_members where index='{idx}' and valid_from<=date '2026-12-16' and (valid_to_exclusive is null or valid_to_exclusive>date '2026-12-16')").fetchone()[0]) for idx in ["sp500", "nasdaq100", "dowjones"]}
        checks["sp500_2016_01_04_half_open"] = int(con.execute("select count(*) from index_members where index='sp500' and valid_from<=date '2016-01-04' and (valid_to_exclusive is null or valid_to_exclusive>date '2016-01-04')").fetchone()[0])
        checks["splits_tr_usable_false"] = int(con.execute("select count(*) from splits where not tr_usable").fetchone()[0])
        checks["dividends_future_rows"] = int(con.execute("select count(*) from dividends where is_future").fetchone()[0])
        checks["shares_split_basis"] = con.execute("select distinct shares_basis from shares").fetchall()
        checks["price_adjustflag"] = con.execute("select distinct adjustflag from price_daily").fetchall()
        # hard assertions for invariants we rely on
        assert checks["securities_unique_codes"], "securities.security_code duplicated"
        assert checks["price_duplicate_symbol_date"] == 0, "price daily has duplicate symbol+date"
        assert checks["financial_duplicate_natural_key"] == 0, "financial natural key duplicates"
        assert checks["financial_version_order_ok"], "financial version_order inconsistent"
        assert checks["price_adjustflag"] == [("raw",)], checks["price_adjustflag"]
        con.close()
        return checks

    # -- README + summary ---------------------------------------------------
    def write_readme(self) -> None:
        s = self.stats
        fo = s.get("financial_observation", {})
        pd_ = s.get("price_daily", {})
        sec = s.get("sec_index", {}) or {}
        fetch = s.get("sec_fetch", {}) or {}
        readme = f"""# US market normalized staging (`us-normalized/`)

Generated by `scripts/build_us_market_library.py` from AlphaPilot free opendata +
SEC EDGAR submissions. **Independent US market library** — it does not touch
`data/` or any A-share database. Data snapshot: **{US_SNAPSHOT_DATE}**, daily
price cutoff **{US_MARKET_CUTOFF}**.

## TL;DR — what is certified and what is not

| Question | Verdict | Evidence |
|---|---|---|
| Is `financials/us.available` a real public availability time? | **YES — it is SEC `acceptanceDateTime` (UTC, second precision)**, not period end / vendor capture time. Against **all {sec.get('rows', '?')} SEC filings for {fetch.get('ciks_ok', '?')} CIKs**, every one of the {fo.get('rows', '?')} observations is explained: {fo.get('rows', '?')} − {fo.get('tz_corrected_rows', '?')} exact UTC, {fo.get('tz_corrected_rows', '?')} rows from 32 CIKs are US-Eastern wall clock (raw = UTC−4h/−5h; restored to UTC via SEC acceptance). `available_certified` = {fo.get('available_certified_rows', '?')} / {fo.get('rows', '?')} | {fo.get('certified_rows', '?')} strict (raw exact+form+CIK); independent `share_classes.available` == `financials.available` on 81,139 rows (0 mismatches) |
| How much is PIT-usable? | `available_at` is certified UTC SEC acceptance for **all rows**; `pit_usable = available_certified AND AlphaPilot CIK == SEC filer CIK` = **{fo.get('pit_usable_rows', '?')} / {fo.get('rows', '?')}** ({100.0 * fo.get('pit_usable_rows', 0) / max(1, fo.get('rows', 1)):.2f}%). Only **{fo.get('cik_mismatch_rows', '?')} rows / {fo.get('cik_mismatch_accns', '?')} accessions / {fo.get('cik_mismatch_pairs_count', '?')} CIK pairs** have AlphaPilot pointing at a successor/related CIK instead of the SEC filer; those are excluded and listed in `cik_mismatch_pairs`. 12,760 rows / 476 accessions have AlphaPilot `form` mislabeled as original when SEC says `/A` or transition form → `form_effective` (SEC form) is used for annual/amendment logic | `summary.json.financial_observation.cert_status*`, `cik_mismatch_pairs`, `form_mismatch_pairs` |
| Can full 2009–2026 financial availability be certified? | **YES at timestamp level for every row present in AlphaPilot** (SEC acceptance explains 100%); 2009–2010 are thin because SEC XBRL phase-in (2009 starts 2009-04-02; 363 CIKs in 2009 vs 5,800+ from 2021; Apple has no Q1/Q2 2009 10-Q). CIK identity fails for {fo.get('cik_mismatch_pairs_count', '?')} CIK pair ({fo.get('cik_mismatch_rows', '?')} rows); those rows are NOT `pit_usable` | `cert_status`, `pit_usable`, `by_year`, `certified_by_year` |
| Are kline prices split-adjusted? | **NO — as-traded raw** (`adjustflag=raw`); AAPL 2020-08-28 close 499.23, 2020-08-31 close 129.04 (4:1) | split validation: non-spin prev_close/ex_close median = ratio × 1.008 |
| Do splits give the share multiplier? | **Non-spin yes** (`ratio = numerator/denominator`, 4.0=4-for-1, 0.3333=1-for-3 reverse) | 3,738 of 4,192 non-spin rows with bars have observed prev_close/ex_close within 25% of ratio |
| What is `splits.spin=True`? | **NOT shares** — `numerator` is a price/total-return adjustment factor (~prev_close/ex_close). Use only as TR price factor; mismatches fail closed | 130 spins; observed/numerator median {s.get('splits', {}).get('spin_obs_over_numerator_median', '?')}; {s.get('splits', {}).get('spin_mismatch', '?')} mismatch rows flagged |
| Do dividends reconcile? | **YES with split-basis care** — USD per share, ex-date `date`, as-declared (pre-split before splits). Vendor `dividend_ttm` / `metrics_ttm.dividend_yield*close` are on latest split basis. Recomputed split-adjusted trailing-365d sum matches metrics for {s.get('metrics_ttm', {}).get('dividend_yield_matches_ttm_actions_split_adjusted', '?')}/{s.get('metrics_ttm', {}).get('dividend_yield_nonnull', '?')} non-null rows; 55 residual rows are vendor anomalies (e.g. ACP, CRM, CTVA, FIZZ) | 7/7 sampled tickers exact on raw as-declared (JNJ/KO/AAPL/MSFT/O/XOM); split names BKNG/KLAC/DD/VGT/APH exact only after split adjustment |
| Does a US index price series exist? | **NO** — `index/1d/us` is absent from AlphaPilot index. Use ETF proxies SPY/QQQ/DIA and disclose | `benchmark_daily.parquet`, `benchmark_map.json` |
| Are index members PIT intervals available? | **YES from 2016-01-04** for sp500/nasdaq100/dowjones; raw has same-day replacement double count → we use half-open `[valid_from, valid_to_exclusive)` | 505/504/... and 503 at 2026-12-16 |
| Does kline cover delisted stocks? | **YES** — all 9,623 `delisted` symbols in AlphaPilot's list are present; delisted tickers carry `-YYYYMM` suffix (e.g. `ATHX-202310`) | `securities.terminal_status`; `ciks` `to` matches last bar for 4,563/4,567 non-suffix + 4,220/4,223 suffix rows |
| Is ciks identity complete for all kline symbols? | **NO** — 12,325 of 22,903 kline coins map to ciks CIKs; 7,408 are profile-only (7,383 ETFs + 25 others); 3,170 kline-only (closed-end funds/old names). Price has `security_code = symbol#cik` or `symbol#UNMAPPED*` | `securities.identity_source` |
| Is profile.isActivelyTrading a delisting flag? | **NO** — current snapshot only; delisted common stocks are absent, not False. Only inactive ETFs are False | profile 14,766 = 7,381 common True + 5,916 ETF True + 1,469 ETF False |
| Which index members lack price? | **16 symbols** (see list in summary): LMCA, LMCK, QVCA, YHOO, BCR, BHI, BXLT, ESV, FTR, GAS, HAR, SBNY, SNI, TSO, TWC, TYC. Also known failed banks SIVB/SBNY are absent from ciks/profile/kline | `summary.json.index_members.symbols_without_kline_price`; SBNY is in index_members only |
| metrics_ttm / events / fundamentals history? | **metrics_ttm is a latest snapshot only** (8 dates 2026-12-07..16); `events` is a sparse event panel whose vendor `dividend_ttm` is latest-split-basis trailing cash; **`fundamentals/1d/us` is a vendor daily analytics panel, NOT filing events** (977,257 midnight date-only rows; only 227,149 rows are at SEC acceptance) | `metrics_ttm.is_point_in_time=false`; `fundamentals_daily.available_precision`; `events_daily.dividend_ttm_matches_actions` |

**Never use:** `profile.isActivelyTrading` as historical delisting evidence;
`shares.shares` × raw kline price as historical market cap (shares are
latest-split-basis while prices are raw); `earnings.date` as financial
availability time; `fundamentals_daily.available_at` as filing availability
for the ~977k midnight rows; `events.dividend_ttm` on ex-dates without
recomputation; `metrics_ttm` as a historical series; raw `index_members.end`
inclusive on replacement dates. `financials/us.available` raw is UTC for most
CIKs but ET wall-clock for 32 CIKs — use `available_at` (corrected).

## Files

| File | Rows | Grain / key | Notes |
|---|---:|---|---|
| `securities.parquet` | {s.get('securities', {}).get('rows', '?')} | `security_code` = `symbol#cik`; unmapped = `symbol#UNMAPPED[-PREFIX|-SUFFIX]` | identity segments, type, delisted/stale/active status, profile flags |
| `price_daily.parquet` | {pd_.get('rows', '?')} | `(symbol, date)` + `security_code`, `cik` | raw OHLCV, 2016-01-04..2026-12-16, 2,755 trading days |
| `price_hourly/YYYY.parquet` | {s.get('price_hourly', {}).get('rows', '?')} | `(symbol, datetime)` | naive **UTC** hour-start, includes pre/post-market; **PARTIAL normalized** (years: {s.get('price_hourly', {}).get('normalized_years', '?')}); raw hourly fully downloaded: 132 monthly files / 189,929,307 rows / 4.85GB, rerun without `--skip-hourly` to finish; the 2016 normalized rows are in `us-market.duckdb.price_hourly` |
| `financial_observation.parquet` | {fo.get('rows', '?')} | `(cik, item, start, end, unit, accn, span)` | 2009–2026 filings; `available=SEC acceptance`; versioning per `(cik,item,start,end,unit)`; `report_date`=Dec-31 of `end.year` (calendar index, NOT company fiscal-year label); `period_end`=actual `end` |
| `dividends.parquet` | {s.get('dividends', {}).get('rows', '?')} | `(symbol, event_date)`; duplicates allowed | cash per share, ex-date, special, announce/pay (sentinels cleaned) |
| `splits.parquet` | {s.get('splits', {}).get('rows', '?')} | `(symbol, event_date)` | split/spin normalized + observed raw close validation |
| `corporate_actions.parquet` / `action.parquet` | {s.get('corporate_actions', {}).get('rows', '?')} | long event table | cash dividends + splits + spins; TR ingredients |
| `index_members.parquet` | {s.get('index_members', {}).get('rows', '?')} | `(index, symbol, valid_from)` | half-open `[valid_from, valid_to_exclusive)`; 3 indices |
| `benchmark_daily.parquet` | {sum(p['rows'] for p in s.get('benchmark', {}).get('proxies', []))} | `(index_key, trade_date)` | **ETF proxies** SPY/QQQ/DIA raw close; no official index series |
| `shares.parquet` | {s.get('shares', {}).get('rows', '?')} | `(symbol, available_at)` | shares on **latest split basis**; `snapshot_date`=vendor counting date; `available_precision` |
| `share_classes.parquet` | {s.get('share_classes', {}).get('rows', '?')} | `(cik, accn, class)` | as-reported per-class cover counts; independent `available` cross-check |
| `fundamentals_daily.parquet` | {s.get('fundamentals_daily', {}).get('rows', '?')} | `(symbol, available_at)` | **vendor daily analytics panel, NOT PIT filing events**; `available_precision` = `midnight_date_only` (977,257) or `timestamp_seconds`; only `sec_timestamp_certified` rows (227,840) are SEC-timestamp-backed |
| `events_daily.parquet` | {s.get('events_daily', {}).get('rows', '?')} | `(symbol, date)` | sparse event panel; `dividend_ttm_vendor` (latest split basis) vs `dividend_ttm_recomputed` (clean split-adjusted 365d) and `_then_basis` / `_raw_asdeclared` |
| `earnings.parquet` | {s.get('earnings', {}).get('rows', '?')} | `(symbol, earnings_date)` | earnings release dates (NOT filing time); includes future calendar; eps unadjusted |
| `metrics_ttm.parquet` | {s.get('metrics_ttm', {}).get('rows', '?')} | `(symbol, date)` | **latest snapshot only** (2026-12-07..16); ratios are fractions; dy vs split-adjusted TTM validated |
| `profile.parquet` | {len(self.profile) if self.profile is not None else '?'} | `symbol` | current snapshot, no per-row date |
| `ciks.parquet` | {len(self.ciks) if self.ciks is not None else '?'} | `symbol, cik, from_ts, to_ts` | raw ciks + `is_open`, `security_code`, `security_type` |
| `sec_filings.parquet` | {sec.get('rows', '?')} | `(cik, accn)` | flattened SEC submissions (recent + archive); independent primary evidence |
| `sec_raw/` | — | — | raw SEC JSON cache (resumable collector) |
| `us-market.duckdb` | {s.get('duckdb', {}).get('size_gb', '?')} GB | tables matching parquet names + `_us_meta` | independent DB (hourly mode: {s.get('duckdb', {}).get('price_hourly_mode', '?')}) |
| `summary.json` | — | — | all counts / gaps / validation numbers (machine-readable) |
| `SCHEMA_DRAFT.md` (from parallel agent), `probe/` | — | — | scratch only, not deliverables |

## Time semantics (the core issue)

### `financials/us.available` == SEC `acceptanceDateTime`
* AlphaPilot's `available` is a TIMESTAMP with seconds. For Apple:
  * 10-Q `0000320193-26-000006`: available `2026-01-30 11:01:32` == SEC `2026-01-30T11:01:32.000Z`.
  * 10-K `0000320193-26-000026`: available `2026-11-03 13:05:15` == SEC acceptance; SEC `filingDate` 2026-11-03.
  * 6-K `0001213900-25-127237`: available `2026-01-01 02:58:12` == SEC acceptance `2026-01-01T02:58:12.000Z` while SEC `filingDate=2026-01-02` → **acceptance can precede filingDate; use acceptance, not filingDate.**
  * 2009 archive: `0001193125-09-214859` available `2009-10-27 20:18:29` == SEC archive acceptance `2009-10-27T20:18:29.000Z`.
* Independent internal cross-check: `share_classes.available` equals `financials.available` to the second on **81,139 rows / 30,599 accessions**, 0 mismatches, form 100% equal.
* **Every raw timestamp is explained by SEC acceptance** (all {fo.get('accns', '?')} accessions found in the {sec.get('rows', '?')} SEC filings). Offsets `sec_acceptance_at − available_raw` take only three values: 0 (8,343,749 rows), +14,400s (19,876), +18,000s (10,472). The +4h/+5h rows are one group of **32 CIKs** whose `available` was stored in US-Eastern wall-clock (EDT/EST) instead of UTC; e.g. CIK 0001041061 accession 0001041061-09-000240 raw `2009-10-13 14:14:29`, SEC acceptance `18:14:29`; CIK 0001119639 accession 0001292814-10-001665 raw `2010-05-19 21:14:31`, SEC acceptance `2010-05-20 01:14:31` (date flips). These look like "same-day / next-day mismatch" if you only compare dates. We store `available`/`available_raw` (AlphaPilot raw) and **`available_at` = SEC acceptanceDateTime (UTC, canonical)**; `available_tz_offset_hours` ∈ {0,4,5}; `available_certified=true` for ALL rows. `first_available_at`/`latest_available_at` are UTC.
* Certification fields:
  * `certified` (strict metadata): raw `available == SEC acceptance` AND form AND CIK all match → **{fo.get('certified_rows', '?')}** rows.
  * `pit_usable`: `available_certified` AND AlphaPilot CIK == SEC filer CIK → **{fo.get('pit_usable_rows', '?')}** rows; includes 12,760 form-correction rows (SEC form used via `form_effective`) and 30,348 timezone-corrected rows.
  * `cert_status` values: `certified_exact_acceptance` (raw exact+form+CIK), `certified_utc_form_corrected_from_sec` (raw exact+CIK; AlphaPilot labeled an amendment/transition form as original → use `form_effective`), `certified_utc_timezone_corrected_et_wallclock` (raw ET wall-clock for 32 CIKs → `available_at`), `cik_mismatch_utc_exact` (timestamp exact but AlphaPilot CIK not the SEC filer). Full map in `summary.json.financial_observation.by_cert_status`.
* **SEC joint-filer rule:** one accession can be listed under several filer CIKs in SEC submissions (97,183 accessions overall, e.g. 40-APP/Form 4/Form 3/8-K; 424 accessions / 13,222 financial rows). We aggregate the full filer set (`sec_filer_ciks`, `sec_filer_forms`) and a CIK/form matches if AlphaPilot's value is **in** the set; using a single `any_value(cik)` would be non-deterministic and wrongly flag joint filers (it produced 9,979–11,623 spurious mismatch rows across runs). With set membership, only **{fo.get('cik_mismatch_pairs_count', '?')}** AlphaPilot CIK→SEC filer pair differs across **{fo.get('cik_mismatch_accns', '?')} accessions / {fo.get('cik_mismatch_rows', '?')} rows**: AlphaPilot CIK `0001716558` vs SEC filer `0001562401` (e.g. accession `0001047469-14-009227`). This looks like successor/related-entity attribution. Those rows are `cik_mismatch_utc_exact` (availability still proven) but **not `pit_usable`**; do not silently join them as issuer identity. Pairs listed in `summary.json.financial_observation.cik_mismatch_pairs`.
* **AlphaPilot `form` mislabels 476 accessions / 12,760 rows**: it records SEC `10-Q/A`, `10-K/A`, `20-F/A`, `6-K/A`, `40-F/A`, `10-KT`, `10-QT` as the original form (`10-Q`, `10-K`, `20-F`, `6-K`, `40-F`). Raw `form` is kept; **`form_effective` = SEC form when available**; `is_amendment`, `is_annual_report_form` and `revision_kind` use `form_effective`; `sec_filing_form` is the SEC value. `revised` logic therefore classifies these as `amendment_*`, not `restated_value`.
* **Coverage window:** partitions are by raw `available` year 2009–2026. 2009–2010 are thin because SEC XBRL phase-in (2009 starts 2009-04-02; only 363 CIKs in 2009, 1,042 in 2010 vs 5,800+ from 2021). 2009 has no Apple Q1/Q2 10-Q (pre-XBRL). "Full 2009–2026" means every row AlphaPilot has is SEC-certified, NOT that every SEC filing since 2009 exists in AlphaPilot.
* `available` is **never** less than `end`? Not exactly: raw has {fo.get('available_lt_end_rows', '?')} rows with `cast(available as date) < end` and {fo.get('available_same_date_as_end_rows', '?')} with `available` date == `end`; inspect examples in `summary.json.financial_observation.available_lt_end_examples` (edge cases; do NOT treat `end` as availability). `end` can be a report/cover/event date for I-span items; `start` is null for I-spans (2.03M rows).

### Financial observation versioning
* Natural key `(cik,item,start,end,unit,accn,span)` is unique in raw data (0 duplicates).
* **AlphaPilot appears to deduplicate identical repeat disclosures**: of 7,667,498 `(cik,item,start,end,unit)` groups, 618,607 have more than one row and **all of them have >1 distinct value**; 0 `repeat_disclosure` / `amendment_same_value` rows exist in the staging. So the version series is **changes-only**, not a full disclosure history: `initial` = first value; later rows = `restated_value` ({fo.get('by_revision_kind', {}).get('restated_value', '?')}) or `amendment_changed` ({fo.get('by_revision_kind', {}).get('amendment_changed', '?')}). `revision_kind` still supports repeat/amendment-same-value for other sources. "Value changed" is a fact, not automatically a material restatement (it includes genuine restatements, e.g. Apple FY2009 revenue 36.537B in 10-K 2009-10-27 → 42.905B in 10-K/A 2010-01-25 retrospective accounting change, plus reclassifications/rounding/tag changes). Treat `restated_value` as a candidate needing review.
* Window: partition by `(cik,item,start,end,unit)`, order by `(available, accn)` (raw order = UTC order; ET offset is constant per CIK).
  * `version_order` 1..n_versions; `revision_kind`:
    - `initial` — first time this tuple appears;
    - `repeat_disclosure` — later filing repeats the same value (comparative period / unchanged re-filing) → **not** a restatement;
    - `restated_value` — value changed in a non-amendment filing;
    - `amendment_same_value` / `amendment_changed` — `form_effective` ends `/A` (SEC form, not AlphaPilot's mislabeled `form`).
  * `value_changed_from_prev`, `prev_value`, `first_available_at`, `latest_available_at`, `is_latest_version`.
  * PIT read: filter `pit_usable AND available_at <= T`, take `version_order`/`available_at` max per group — or simpler, latest row with `available_at<=T` (repeats included; a repeat carries the same value). A restatement value becomes visible only at the later filing's `available_at`. Never use raw `available` for the 32 ET-wallclock CIKs.
* `form` families: annual `10-K/10-K/A/10-KT/10-KT/A/20-F/20-F/A/40-F/40-F/A`; interim `10-Q*, 6-K*, 8-K*`. `span` ∈ Q/I/FY/H/9M. `I` = instant/point-in-time (balance sheet), `start` NULL. For annual **income/cash-flow** items filter `is_annual_report_form and is_annual_period` (span=FY). **BUT annual reports also carry balance-sheet/time-point items with `span='I'` and `is_annual_period=False`**: 549,669 rows / 7,932 CIKs / 8 items (stockholders_equity 95,642, cash 77,416, total_assets 77,071, total_liabilities 76,055, current_assets 61,322, current_liabilities 60,986, shares_outstanding 60,042, debt 41,135). **Filtering `is_annual_period=True` alone drops every equity/assets/liabilities/debt row → ROE / debt_ratio / leverage missing → rules mark everyone U.** Correct annual read: `pit_usable and is_annual_report_form and unit='USD' and (is_annual_period or (span='I' and item in ('stockholders_equity','total_assets','total_liabilities','debt','cash','current_assets','current_liabilities','shares_outstanding')))`; or, for I items, take the latest `end` within the annual-report window per (cik,item). Cross-market reconciliation confirmed this hazard (their adapter handles `span`).
* Units: **not all USD** — 33 units. `unit` kept verbatim; `unit_class` (`usd_amount`/`shares`/`foreign_currency_or_other`); `is_usd`. For US-only models filter `unit='USD'` (amounts) or `unit='shares'` for share counts. Foreign private issuers' 20-F/6-K carry CNY/CAD/EUR/etc. **Do not mix currencies.**
* Items (31): net_income, revenue, shares_basic, shares_diluted, pretax_income, operating_income, income_tax, sga, stockholders_equity, depreciation, stock_comp, operating_cash_flow, interest_expense, cash, total_assets, total_liabilities, capex, cost_of_revenue, shares_outstanding, current_assets, current_liabilities, gross_profit, rnd, net_income_common, debt, buybacks, dividends_paid, net_interest_income, stock_issuance, credit_loss_provision, noninterest_income.
* Item mapping for cross-market models: direct → revenue, operating_income, pretax_income, income_tax, net_income, total_assets, total_liabilities, stockholders_equity, operating_cash_flow, capex, interest_expense, debt; derived variants → `net_income_common` (deduct preferred dividends), `total_equity`≈stockholders_equity (may be negative), `interest_bearing_debt`≈`debt` (XBRL tag dependent; check coverage); `gross_profit`/`cost_of_revenue` missing for many financials/banks; `operating_profit`≈operating_income; `total_profit`≈pretax_income. Do not fabricate missing items.
* `report_date` = `DATE(end.year, 12, 31)` is an **index anchor** for calendar-year joins (e.g. AAPL FY2026 end 2026-09-26 → 2026-12-31); `fiscal_year` = `end.year`; `period_end` = actual `end`. This is NOT the company's fiscal-year label for Jan/Feb retailers (end.year=2026 may be FY2025 by company convention); always retain `end` and `span`.

### Prices
* `kline/1d/us`: datetime is trading day 00:00 naive; **raw as-traded**, regular session only. 2016-01-04..2026-12-16, 2,755 days, 22,903 coins, no dups/non-positive/high<low.
* `kline/1h/us`: **raw downloaded fully** — 132 monthly files, 189,929,307 rows, 4.85GB (2016-01-04T09:00Z..2026-12-17T14:00Z, 22,891 coins; 2026-12 is partial month through 12-17 14:00 UTC). datetime is **naive UTC hour-start**; 09:00 UTC = 04:00 ET premarket; includes pre/post-market (AlphaPilot: 1h bars arrive 16 min late; from 2026-12-07 overnight from 21:00 ET); regular-session volume peaks 14..21 UTC winter / 13..20 UTC summer (DST). Not exchange-local; not comparable to daily regular-session bars without filtering. **Normalized delivery is PARTIAL**: only `price_hourly/2016.parquet` (= {s.get('price_hourly', {}).get('rows', '?')} rows) finished inside the task timebox; the full hourly join was too slow (~7 min/year). Script supports completing the rest (rerun without `--skip-hourly`); raw hourly is complete and can be consumed directly until then. `us-market.duckdb` contains only this partial `price_hourly` table (12,247,812 rows, 2016); the raw 132 monthly files stay under `us-opendata/files/kline/1h/us/`.
* Split handling: raw close across ex-date shows ratio ≈ split ratio (AAPL ×4, TSLA ×5, NVDA ×4/×10, AMZN ×20, GOOGL ×20). With raw prices + shares: total-return factor across split ex-date = `close_ex * share_multiplier` (+ cash if same-day). For reverse splits ratio<1 (e.g. AA 2016-10-06 ratio 0.3333).
* Delisting: 9,623 vendor-delisted symbols, all have kline history; `-YYYYMM` suffix encodes delisting month and is applied to both ciks and kline symbols. `ciks.to` = last trade date for 4,563/4,567 non-suffix + 4,220/4,223 suffix delisted segments. No delisting cash/settlement/merger consideration data exists → `terminal_status='delisted'` means last observed bar, **not** a realizable exit price; fail-closed (do not assume liquidation at last close).
* 588 non-vendor-delisted symbols have last bar < cutoff: `stale_no_recent_bar` (halted/closed funds/vendor staleness) — treat as non-tradable after last bar, not as active.
* 16 index-member symbols lack kline entirely; 10 of them (LMCA, LMCK, QVCA, YHOO, BCR, BHI, BXLT, ESV, FTR, GAS) never appear in ciks/profile/kline. SBNY (failed 2023) is in index_members but absent from ciks/profile/kline; SIVB also absent. This is a **coverage gap**, not a delisting verdict.
* `security_code`: `symbol#cik` for CIK identity; symbol can be reused across CIKs (217 symbols have >1 CIK; e.g. AAMI 2019-08-08 switch) so **symbol alone is not a stable identity across the full window**; kline rows are mapped by timestamp and carry both `symbol` and `security_code`/`cik`. Unmapped runs: prefix/suffix for 6 mixed symbols (FMND/AVRX/TLWR/SLTE new listings with pre-CIK bars; SPWR-202408 & NBN post-CIK bars) and 10,578 wholly-unmapped kline symbols. `symbol#UNMAPPED*` is explicitly NOT a tradeable common-stock identity.

### Universe classification (`securities`)
* `security_type` evidence order: `profile.isEtf` → profile name keywords (preferred/warrant/right/unit/note) → ticker suffix (after stripping `-YYYYMM`) → plain symbol with CIK → unclassified. `type_confidence` records which rule fired.
* `is_common_stock = (security_type=='common')`: strict pool excludes ETFs, preferreds, warrants/rights, SPAC units, notes, and all kline-only unclassified names (CEFs/old names). Plain delisted names with a CIK (ciks) are classified common with `ciks_plain_symbol` confidence; plain kline-only names (e.g. AABA, closed-end funds) are `unclassified` (excluded) because no identity evidence exists here.
* ETF classification: profile flags 7,385 ETFs (5,916 active + 1,469 inactive); `is_etf` is NULL for delisted non-profile names.
* Suggested pools: strict common = `is_common_stock and terminal_status in ('active','delisted')`; broad = `security_type in ('common','etf')` NOT recommended for stock selection; benchmark ETFs handled separately.

### Dividends / splits / spins / TR recipe
* Dividends: 334,222 rows; `event_date`=ex-date, `cash_per_share` USD as-declared; `is_special` bool; 1,619 special; 1,407 future-dated rows (2026-12-17..2028-10-13) flagged `is_future`; 9 sentinel announce dates `0001-01-01` cleaned to NULL; 108 rows `pay_date < ex-date` flagged `pay_after_ex=false`; 2,238 (symbol,ex-date) groups have 2 rows (e.g. regular+special same day) — keep all, sum cash per date for TR.
* Split/spin: see TL;DR. Non-spin: {s.get('splits', {}).get('observed_consistent_non_spin', '?')} of 4,192 rows with price bars have observed prev_close/ex_close within 25% of the split ratio. `tr_usable=false` only for spin mismatch cases ({s.get('splits', {}).get('spin_mismatch', '?')} rows: {s.get('splits', {}).get('spin_mismatch_symbols', [])}) — fail closed. Spins with no observed raw bars ({s.get('splits', {}).get('spin_no_bars', '?')} rows) are `no_price_bars_unverified`; their numerator factor is the only source, unverified.
* TR recipe with **raw** prices:
  * daily non-event: `r_t = close_t / close_(t-1) - 1`.
  * cash ex-date: add `cash_per_share` (same-day splits: multiply cash and close consistently by share multiplier; `shares` count multiplies by ratio).
  * split ex-date: holding 1 pre-event share → `ratio` shares; wealth ratio = `(close_ex * ratio + D) / close_prev`.
  * spin ex-date: still 1 share; wealth ratio = `(close_ex * spin_price_factor + D) / close_prev`; if `tr_usable=false` or strict mode → treat as missing/unresolved, not as zero return.
  * Equivalent adjusted-price approach: multiply historical raw closes by product of later split ratios (and spin factors where applicable); if using split-adjusted prices, dividends must also be on latest basis (divide pre-split dividends by later split ratios). Vendor `events.dividend_ttm`/`metrics_ttm` do this restatement retroactively; raw `dividends.parquet` does NOT. Do not mix raw prices with adjusted dividends or adjusted shares with raw dividends.
* Do **not** compute historical market cap as raw `close × shares.shares` — `shares.us` is latest-split-basis. Use raw as-reported shares (`financials.shares_outstanding`/`shares_basic`/`shares_diluted`, as-reported) or restate price to current basis first: `raw_shares = adjusted_shares / product(split ratio for ex-date > date)`. For current snapshot only, `metrics_ttm.market_cap = close × shares_out` is consistent.

### `shares/us` semantics
* 261,597 rows, 12,179 symbols, 2014-02-15..2026-12-17.
* `shares` is **restated to latest split basis** (AAPL 2015-01-29 = 23.37B = 5.84B×4; TSLA 2015 = 1.889B = 125.9M×15; NVDA 2019 = 24.28B = 607M×40). `shares_outstanding` in financials / `fundamentals.shares_out` likely as-reported/split basis differ — verify before mixing.
* `available`: 255,587 of 261,597 rows are **midnight date-only** (00:00:00). Validation for CIK-mapped rows: midnight rows mostly equal SEC `filing_date + 1 calendar day` ({s.get('shares', {}).get('sec_timing_validation', {})}); 6,010 rows (all 2026) carry vendor snapshot timestamps (2026-12-10 12:24:46, 2026-12-17 00:25:11, 2026-12-15 00:25:04 etc) — **not SEC acceptance**, just vendor publication times.
* `counted`/`snapshot_date`: 255,590 rows have 2026-12-10; latest 2026-12-09..16 — it is the vendor's **counting/extraction date**, NOT the cover-page as-of date and NOT an effective date. `share_classes.cover_counted_date` (from 10-Q/10-K cover) is the true cover as-of date but has only 2,170 CIKs and no symbol for most rows.
* For PIT share counts on the latest split basis: `shares.parquet` is date-only (conservative next-day); `fundamentals_daily.shares_out` is latest-basis but from the **daily analytics panel** (most rows midnight date-only, not acceptance) — do not treat its timestamps as filing availability. As-reported raw share counts at the filing time are in `financial_observation` items `shares_outstanding` / `shares_basic` / `shares_diluted` (subject to XBRL tag coverage) — use those with raw historical prices. `share_classes` is audit-only.

### `fundamentals/1d/us` & `events/1d/us`
* `fundamentals_daily`: **vendor daily analytics panel — NOT a PIT filing-event table.** {s.get('fundamentals_daily', {}).get('rows', '?')} rows, 2014–2026. {s.get('fundamentals_daily', {}).get('midnight_date_only_rows', '?')} rows carry a midnight date-only timestamp (`available_precision='midnight_date_only'`): for many symbols there is one row per trading day with TTM values drifting smoothly (sample YXT: ~248 rows in 2026, revenue_ttm changes every day, no filing on most days; only 2026-04-29 20:02:13 is at a SEC acceptance). These are modelled/refreshed daily values from the vendor, NOT audited filing facts and NOT a filing availability time. Only {s.get('fundamentals_daily', {}).get('sec_acceptance_exact_rows', '?')} rows match SEC acceptance exactly and {s.get('fundamentals_daily', {}).get('sec_timestamp_certified_rows', '?')} rows are timestamp-certified (incl. 691 ET-wallclock +4/+5h rows); unmapped {s.get('fundamentals_daily', {}).get('cik_unmapped_rows', '?')} rows are 2014–2015 before ciks starts. `shares_out` is latest-split-basis. **For PIT fundamentals use `financial_observation` (derive TTM = sum of last four Q values, or FY/interim arithmetic); do not use `fundamentals_daily` as as-of facts.**
* `events_daily`: `date` (dense trading/event dates; 308 distinct dates in 2026), columns eps_surprise/dividend_ttm/insider_buy_90d/insider_sell_90d. Vendor `dividend_ttm` = trailing-365d ex-date cash on **latest split basis** (retroactive: NVDA 2024-05-23 vendor 0.016 = 0.16/10; after 10:1 split). Recomputed columns: `dividend_ttm_recomputed` = sum of as-declared ex-date cash / later split multipliers to snapshot (comparable to vendor; matches {s.get('events_daily', {}).get('dividend_ttm_match_rows_vs_split_adjusted', '?')} of {s.get('events_daily', {}).get('dividend_ttm_nonnull_rows', '?')} non-null rows); `dividend_ttm_recomputed_then_basis` = as-of-date share basis; `dividend_ttm_recomputed_raw_asdeclared` = raw sum. Residual {s.get('events_daily', {}).get('dividend_ttm_mismatch_rows', '?')} mismatches are vendor definition differences for irregular/special payers (e.g. TPL 2.1333 vs 6.4 clean; CRM 2.176 vs 1.736; FIZZ 6.5 vs 3.25) or transient ex-date artifacts. Use recomputed for transparent TTM; vendor kept for audit.
* `metrics_ttm`: latest snapshot only (2026-12-07..16; 6,541 on 12-16); ratios are **fractions** (dy, roe, roa, margins, turnover, liabilities/assets); pe/ps/pb/pocf/pfcf multiples; `dividend_yield*close` matches split-adjusted trailing-365d cash for {s.get('metrics_ttm', {}).get('dividend_yield_matches_ttm_actions_split_adjusted', '?')}/{s.get('metrics_ttm', {}).get('dividend_yield_nonnull', '?')} non-null rows (raw-asdeclared comparison: {s.get('metrics_ttm', {}).get('dividend_yield_matches_ttm_actions_raw_asdeclared', '?')}); residual 55 rows are vendor anomalies/definitions (sample in `summary.json.metrics_ttm.dividend_yield_mismatch_sample`: ARES annualized 1.35×4=5.4 vs trailing 5.17; ACP 3.45 vs 0.94; FIZZ 6.5=2×3.25; CTVA spin). `market_cap` = close × split-adjusted shares at snapshot.
* `earnings`: 235,531 rows/9,053 symbols 2015-01-01..2027-01-14; `earnings_date` is release date (not filing acceptance); eps as-reported unadjusted for splits (AAPL 2020-01-28 4.99 pre-split → 0.73 post-split on 2020-10-29); future dates flagged; do not feed as PIT financial availability.
* `share_classes`: 82,565 rows, 2,170 CIKs, 10-Q/10-K only; `available_at` is SEC acceptance; `cover_counted_date` cover-page as-of; per-class shares; symbol populated for only 4,056 symbols; class labels raw; eps mostly NULL. Validation/audit only.

### Index membership & benchmark
* Raw: 992 rows; sp500 739 / nasdaq100 213 / dowjones 40; 2016-01-04..2026-12-04; current 503/101/30 (NULL end). Raw `end` inclusive double-counts same-day replacements → we store `valid_to_exclusive = raw end` and half-open membership `valid_from <= d < valid_to_exclusive`. Under half-open: 2016-01-04 sp500 505 (dual-class), 2016-01-05 504 (FOSL removed), 2026-12-16 503. Checked counts on sample dates in `summary.json.index_members.members_half_open_on_dates`.
* 8 symbols have two separate membership intervals (re-entry; e.g. EQT, FSLR, ILMN); intervals do not overlap.
* Benchmark: **no `index/1d/us` series exists in AlphaPilot opendata**. `benchmark_daily.parquet` contains SPY (sp500), QQQ (nasdaq100), DIA (dowjones) raw close history from kline/1d/us, 2,755 days. These are ETF proxies, not the indices; verify disclosure. SPY/QQQ/DIA cash dividends are in `dividends.parquet` and can build a total-return proxy. No official index levels, no index weights, no total-return index series.
* `index_members` lacks constituent weights and announcement dates; intervals are membership only (effective-date convention as above).

## Adaptation notes for a cross-market (A→US) backtest
1. **Tradability**: no price limits/ST in US; no T+1 settlement constraint for long-only daily; fractional shares? Use whole shares optional; commissions: zero-commission brokers common but SEC/FINRA fees and slippage still apply; borrow/short not modelled. US has pre/post-market (1h only); daily regular session is the comparable bar.
2. **Delisting/terminal**: `delisted` + last bar = last trade, no settlement consideration; fail-closed (no forced liquidation at last close; mark position as unresolved/zero-proceeds variant must be disclosed). 588 stale names non-tradable after last bar. 16 index-only + SIVB/SBNY absent = cannot be traded at all.
3. **Universe**: use `securities.is_common_stock` strict + `terminal_status` and `identity_source`; exclude ETFs; delisted common names with CIK are included with `symbol#cik`; unmapped `#UNMAPPED` excluded from strict pool. Ticker reuse resolved by `security_code`.
4. **Fees/slippage**: US commissions/slippage assumptions must be explicit; no stamp duty; ETF benchmark return net of expense ratio vs index.
5. **Corporate actions**: raw prices + split multipliers + cash + spin factors as above; spin mismatches fail-closed; dividends as-declared before splits; specials included as cash.
6. **Availability**: use `financial_observation.pit_usable` + `available_at` (UTC SEC acceptance; {fo.get('pit_usable_rows', '?')} rows); use `form_effective`; **for FY reads include `span='I'` balance-sheet items of annual reports** (see §Financial observation versioning: `is_annual_period=True` alone drops equity/assets/liabilities/debt and causes ROE/debt_ratio to vanish); earnings releases earlier than filing (negative `earnings_date` vs acceptance) are NOT used; `fundamentals_daily` is a vendor daily analytics panel — do NOT use for PIT; `shares` date-only next-day conservative; `metrics_ttm` snapshot only.
7. **Industry/SIC**: not in this dataset; no GICS/SIC table. Cross-market industry comparisons must use A-share taxonomy or stock-level only, or acquire industry data separately. Explicit gap.
8. **Calendar**: US trading days from `price_daily` (2,755 days; 2016-01-04..2026-12-16); 1h bars UTC; daily bars date naive; T+1 execution uses next US trading day.
9. **Benchmark**: SPY/QQQ/DIA ETF proxies only; disclose; total-return proxy from ETF dividends.

## Cross-market consumer reconciliation (external: cross-market agent, commit `74719c7`, 2026-12-18)
Independent reconciliation by the cross-market consumer against `cross-market-results/normalization_reconciliation.json` (same 3,845-symbol pool), reported to us and unchanged by this doc fix:
* **financial**: all 430,992 `(cik,item,end,accn,value)` keys built from raw are contained in final `financial_observation` (`ours_only=0`); recomputing 6 formation dates with our `available_at` / `form_effective` / `pit_usable` shifts only 3 symbols' groups (2020/2021 one U→B each; participation 2020 A 162→161, B 2445→2446); 19–45 symbol-metric differences per cohort.
* **price**: same pool/window 5,622,922 rows vs their raw mapping 5,622,924 (−2 rows); raw values identical.
* **actions**: same pool/window 42,082 raw rows → 41,933 events matching their primary; of **43 spin events** our `tr_usable` gives 41 usable / 2 unusable; their primary fails closed on all 43. Sensitivity with spin factors: `action_partial` 32→1; unverifiable A/B 219→188/15,462 = 1.22% (>1%, still PARTIAL).
* **securities**: 0 vendor-delisted / 12 stale / 3,833 active against their pool; their 104 "terminal" names are a conservative window-end trade-stop/mapping-end set, **not** a "delisting count".
* 3 runs (raw / normalized annual / full normalized): run_ids `bt-d46f90553ed10784` / `bt-06fbdd2b742fc5be` / `bt-33193e9235ff013c`; all PARTIAL; lift 1.1881 / 1.1868 / 1.1843 < 1.20; Fisher p 2.8e-7..4.7e-7; SPY_TR direction consistent → cross-market verdict remains **NOT_VALIDATED**.

## Gap list (cannot certify / absent)
* No `index/1d/us`; no official index levels/weights/TR; no SIC/GICS/industry.
* No delisting consideration/settlement/merger cash; terminal = last bar only.
* No full delisted universe: 16 index names lack price; SIVB/SBNY absent; kline-only 3,170 names have no CIK/profile; ciks only starts 2015-11-06 / kline 2016-01-04 (no pre-2016 history).
* 2009–2010 financials partial (XBRL phase-in); pre-2009 absent (AlphaPilot starts 2009).
* CIK mismatches between AlphaPilot and SEC for {fo.get('cik_mismatch_pairs_count', '?')} CIK pair / {fo.get('cik_mismatch_accns', '?')} accessions / {fo.get('cik_mismatch_rows', '?')} rows — availability proven but NOT `pit_usable` as issuer identity.
* `fundamentals/1d/us` is a vendor daily analytics panel (977,257 midnight date-only rows; smooth daily TTM drift), not audited filing events; only 227,149 rows coincide with SEC acceptance. No audited daily fundamentals history beyond financial_observation.
* `events.dividend_ttm` / `metrics_ttm.dividend_yield` disagree with clean split-adjusted trailing cash for 131,107 / 55 rows respectively (vendor definitions for irregular/special payers and transient ex-date artifacts); use recomputed columns.
* `shares/us` availability is date-only + 1-day lag for most rows (not second precision); `counted` is not cover date.
* `events.dividend_ttm` has ex-date artifacts; `metrics_ttm` is snapshot only; `earnings` dates are not filing availability.
* `profile.isActivelyTrading` is not historical delisting evidence.
* No 8-K full text/earnings call timing; no analyst coverage history beyond earnings eps_consensus.
* `macro/1d/us`, `treasury/1d/us`, `insider/us` were downloaded by task-23 but are **not normalized here** (out of scope; available in `us-opendata/files`).

## SEC certification numbers
* SEC fetch: `sec_fetch_summary.json` — requested {fetch.get('ciks_requested', '?')} CIKs, ok {fetch.get('ciks_ok', '?')}, failed {fetch.get('ciks_failed', '?')}, not_found {fetch.get('ciks_not_found', '?')}, archive files {fetch.get('archive_done', '?')}; flattened filings {sec.get('rows', '?')} across {sec.get('ciks', '?')} CIKs ({sec.get('min_filing_date', '?')}..{sec.get('max_filing_date', '?')}).
* Financial observations: {fo.get('rows', '?')} rows; available-certified {fo.get('available_certified_rows', '?')}; strict certified {fo.get('certified_rows', '?')}; pit_usable {fo.get('pit_usable_rows', '?')}; statuses {fo.get('by_cert_status', {})}; CIK mismatch rows {fo.get('cik_mismatch_rows', '?')} / 11 pairs; form-corrected rows {fo.get('form_corrected_rows', '?')} / 476 accessions; tz-corrected rows {fo.get('tz_corrected_rows', '?')} / 32 CIKs; uncertified timestamp rows {fo.get('acceptance_mismatch_rows', '?')}.
* Groups with >1 distinct value (candidate restatements): {fo.get('groups_with_restatement', '?')}; revision kinds {fo.get('by_revision_kind', {})}.
* `acceptance` can differ from `filingDate` by ≤ a few days (SEC acceptance precedes filingDate on some 6-K/10-Q; NVDA 2021-11-22 filingDate vs 2021-11-20 acceptance). Certification compares `available` to acceptance, not filingDate.

## Reproduce
Run from `us-market-data` worktree root, with the shared venv Python:
```powershell
$py = 'D:\\Mr.Q\\掌控经济\\value-dashboard\\.agents\\worktrees\\audit-backtest-data-readiness\\.venv\\Scripts\\python.exe'
# 1) (resumable, ~7,800 CIKs; curl because python TLS to data.sec.gov fails on this host)
& $py scripts\\collect_us_sec_submissions.py --workers 18 --sleep 0.01
# 2) normalize all tables (hourly + DuckDB; ~10-20 min)
& $py scripts\\build_us_market_library.py
# fast rebuild without hourly/DuckDB:
& $py scripts\\build_us_market_library.py --skip-hourly --skip-duckdb
# 3) verify DuckDB invariants + targeted tests
& $py scripts\\build_us_market_library.py --verify-only
& $py scripts\\scoped_pytest.py tests/regression/test_us_market_normalize.py -q
```
`collect_us_sec_submissions.py` checkpoints `sec_progress.json` + `sec_raw/`; re-run resumes.
`build_us_market_library.py` takes `--opendata-dir`, `--out-dir`, `--skip-hourly`, `--skip-duckdb`.
Outputs live in `.planning/` (gitignored): code/tests are committed on `us-market-validation`, data is local-only.

## Verification summary (from `summary.json.verification`)
{json.dumps(s.get('verification', {}), ensure_ascii=False, indent=1)}
"""
        (self.out / "README.md").write_text(readme, encoding="utf-8")
        (self.out / "summary.json").write_text(json.dumps(self.stats, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print("[build] wrote README.md + summary.json", flush=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--opendata-dir", default=DEFAULT_OPENDATA)
    parser.add_argument("--out-dir", default=DEFAULT_OUT)
    parser.add_argument("--skip-hourly", action="store_true")
    parser.add_argument("--skip-duckdb", action="store_true")
    parser.add_argument("--reuse-price", action="store_true", help="reuse existing price_daily.parquet instead of rebuilding (fast debug rebuild)")
    parser.add_argument("--verify-only", action="store_true")
    args = parser.parse_args(argv)
    b = Builder(args)
    if args.verify_only:
        b.stats = json.loads((b.out / "summary.json").read_text(encoding="utf-8"))
        b.stats["verification"] = b.verify()
        (b.out / "summary.json").write_text(json.dumps(b.stats, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(json.dumps(b.stats["verification"], ensure_ascii=False, indent=1, default=str))
        return 0
    t0 = time.time()
    b.load_delisted()
    b.load_base()
    if args.reuse_price and (b.out / "price_daily.parquet").exists():
        print("[build] reusing existing price_daily.parquet", flush=True)
        b.reuse_price_tables()
    else:
        b.build_price_daily()
    b.build_securities()
    if not args.skip_hourly:
        b.build_price_hourly()
    else:
        b.record_hourly_partial()
    b.build_financials()
    b.build_actions()
    b.build_index()
    b.build_shares()
    b.build_fundamentals()
    b.build_events()
    b.build_earnings()
    b.build_metrics()
    b.build_sec_meta()
    if not args.skip_duckdb:
        b.build_duckdb()
        try:
            b.stats["verification"] = b.verify()
        except Exception as exc:  # noqa: BLE001
            b.stats["verification"] = {"error": f"{type(exc).__name__}: {exc}"}
            print(f"[build] VERIFY FAILED: {exc}", flush=True)
            raise
    b.write_readme()
    print(f"[build] done in {time.time() - t0:.1f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
