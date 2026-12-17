"""把官方交易所生命周期（369 匹配）转成可导入 `security_lifecycle` /
`security_terminal_status` 更新 staging（只读 DB / 写 staging，不改正式库）。

输入
----
* `status-exchange-delist-matches.json`：`ak.stock_info_sh_delist`（163）+ `sz_delist`（214）
  对 706 非上市证券匹配出的 369 条官方记录 + 337 未匹配；
* 正式 DB 现有 `security_terminal_status`（706 行）用于保留 settlement_status/price_rows/flags；
* 正式 DB `stock_meta` 用于保留 `name`。

输出（默认 `.planning/2026-12-17-backtest-completion/status-lifecycle-import/`）
-----------------------------------------------------------------------------
* `security_lifecycle_369.parquet/jsonl`：列名严格按现有 schema（含 `source` PK 之一）：
  `stock_code,exchange,bs_code,name,ipo_date,out_date,bs_type,bs_status,name_match,
  history_rows,first_date,last_date,is_st_days,suspended_days,fetched_at,
  basic_response_hash,history_response_hash,source`
  - `ipo_date` = 交易所官方上市日；`out_date` = 交易所官方终止日；`source` = `sh_delist`/`sz_delist`；
  - `bs_code` 仅 A 股（0/3/6 开头）填 `sh.`/`sz.`；B 股置 NULL（Baostock 无 B 股覆盖）；
  - 与 Baostock 无关的字段（history_rows/日期计数/哈希）置 NULL，不伪造；
  - `bs_type="1"`, `bs_status="0"`（交易所已终止）。
* `security_terminal_status_706.parquet/jsonl`：706 行完整 overlay（列名按现有 schema）；
  369 匹配行的 `listing_date` 更新为官方上市日；`flags` 去掉 `listing_date_missing` 并加
  `official_lifecycle_from_exchange`；**`settlement_status` 保留原值
  `delist_settlement_missing`（不伪造结算）**；其余字段原样保留；337 未匹配行原样。
* `security_terminal_status_update_369.parquet/jsonl`：仅 369 更新行（供 upsert）。
* `unmatched_337.json`：337 未匹配明细（BSE 246 / B 股 85 / 6 异常），不猜日期。
* `anomalies_6.json`：6 只代码迁移/从未上市异常，仅标 `successor_candidate` + 证据，
  `verified=false`、`do_not_guess=true`，不写入官方日期表。
* `manifest.json`：输入哈希、输出行数/哈希、schema 说明。

注意：现有 `security_terminal_status` **没有 termination_date/out_date 列**；官方终止日只能
落 `security_lifecycle.out_date`。不新增/修改 schema，不猜列。

用法
----
    uv run --locked python scripts/prepare_exchange_lifecycle_staging.py \
      --db-path "D:\\Mr.Q\\掌控经济\\value-dashboard\\data\\valuedashboard.duckdb"
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections import Counter
from datetime import date, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.financial_period import CN_TZ  # noqa: E402

PLANNING_ROOT = PROJECT_ROOT / ".planning" / "2026-12-17-backtest-completion"
DEFAULT_MATCHES_JSON = PLANNING_ROOT / "status-exchange-delist-matches.json"
DEFAULT_OUT_DIR = PLANNING_ROOT / "status-lifecycle-import"

LIFECYCLE_COLUMNS: tuple[str, ...] = (
    "stock_code",
    "exchange",
    "bs_code",
    "name",
    "ipo_date",
    "out_date",
    "bs_type",
    "bs_status",
    "name_match",
    "history_rows",
    "first_date",
    "last_date",
    "is_st_days",
    "suspended_days",
    "fetched_at",
    "basic_response_hash",
    "history_response_hash",
    "source",
)
TERMINAL_COLUMNS: tuple[str, ...] = (
    "stock_code",
    "name",
    "listing_date",
    "is_listed",
    "market_group",
    "price_rows",
    "first_price_date",
    "last_price_date",
    "xdxr_rows",
    "dividend_rows",
    "settlement_status",
    "flags",
)
SETTLEMENT_MISSING = "delist_settlement_missing"

#: 6 个异常代码的 successor 候选（只标记、不猜；verified=false）。
ANOMALY_CANDIDATES: dict[str, dict[str, Any]] = {
    "600849": {
        "code_name": "上海医药",
        "reason": "code_change_or_merger_not_in_exchange_delist_list",
        "successor_candidate": "601607",
        "basis": "DB same name 上海医药; 601607 listed; Baostock 600849 ipo=1994-03-24/out=2010-03-05 matches 601607 listing 1994-03-24",
    },
    "601313": {
        "code_name": "江南嘉捷",
        "reason": "code_change_not_in_exchange_delist_list",
        "successor_candidate": "601360",
        "basis": "CNINFO topSearch same orgId 9900021962 (601313 delisted=true, 601360 三六零 active); 601360 listing 2012-01-16; Sina 601360 starts 2012-01-16",
    },
    "000022": {
        "code_name": "深赤湾A",
        "reason": "code_change_or_merger_not_in_exchange_delist_list",
        "successor_candidate": "001872",
        "basis": "Baostock ipo=1993-05-05/out=2018-12-26; listed 001872 招商港口 listing 1993-05-05",
    },
    "000043": {
        "code_name": "中航善达",
        "reason": "code_change_or_merger_not_in_exchange_delist_list",
        "successor_candidate": "001914",
        "basis": "Baostock ipo=1994-09-28/out=2019-12-16; listed 001914 招商积余 listing 1994-09-28",
    },
    "300114": {
        "code_name": "中航电测",
        "reason": "code_change_or_merger_not_in_exchange_delist_list",
        "successor_candidate": "302132",
        "basis": "Baostock ipo=2010-08-27/out=2025-02-17; listed 302132 中航成飞 listing 2010-08-27",
    },
    "300646": {
        "code_name": "侨源气体",
        "reason": "ipo_suspended_never_listed",
        "successor_candidate": "301286",
        "basis": "CNINFO 2017-04-15 暂缓首次公开发行; 301286 侨源股份 same legal entity 四川侨源气体股份有限公司 listed 2022-06-14; 300646 has no trading history",
    },
}


def _norm(name: str | None) -> str:
    return (
        (name or "")
        .replace(" ", "")
        .replace("\u3000", "")
        .replace("Ａ", "A")
        .replace("Ｂ", "B")
        .strip()
    )


def _sql_str(path: Path) -> str:
    return "'" + path.as_posix().replace("'", "''") + "'"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json_atomic(path: Path, payload: Any) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _write_parquet_atomic(path: Path, rows: list[dict[str, Any]], columns: tuple[str, ...]) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    fields: list[Any] = []
    arrays: list[Any] = []
    date_cols = {"ipo_date", "out_date", "first_date", "last_date", "listing_date", "first_price_date", "last_price_date"}
    ts_cols = {"fetched_at"}
    bool_cols = {"name_match", "is_listed"}
    int_cols = {"history_rows", "is_st_days", "suspended_days", "price_rows", "xdxr_rows", "dividend_rows"}
    for name in columns:
        if name in date_cols:
            typ = pa.date32()
            values = [date.fromisoformat(r[name]) if r.get(name) else None for r in rows]
        elif name in ts_cols:
            typ = pa.timestamp("us")
            values = [
                datetime.fromisoformat(r[name]).replace(tzinfo=None) if r.get(name) else None
                for r in rows
            ]
        elif name in bool_cols:
            typ = pa.bool_()
            values = [r.get(name) for r in rows]
        elif name in int_cols:
            typ = pa.int64()
            values = [r.get(name) for r in rows]
        else:
            typ = pa.string()
            values = [r.get(name) for r in rows]
        fields.append(pa.field(name, typ))
        arrays.append(pa.array(values, type=typ))
    table = pa.Table.from_arrays(arrays, schema=pa.schema(fields))
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        pq.write_table(table, tmp)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _write_jsonl_atomic(path: Path, rows: list[dict[str, Any]]) -> None:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    os.replace(tmp, path)


def prepare_lifecycle_staging(
    matches_json: str | Path = DEFAULT_MATCHES_JSON,
    db_path: str | Path = "",
    out_dir: str | Path = DEFAULT_OUT_DIR,
) -> dict[str, Any]:
    """生成可导入 staging；返回 manifest。只读 DB / 写 out_dir。"""
    import duckdb

    matches_path = Path(matches_json)
    db = Path(db_path)
    if not matches_path.exists():
        raise FileNotFoundError(f"matches json not found: {matches_path}")
    if not db.exists():
        raise FileNotFoundError(f"formal duckdb not found: {db}")
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    data = json.loads(matches_path.read_text(encoding="utf-8"))
    matched: list[dict[str, Any]] = list(data.get("matched") or [])
    unmatched: list[dict[str, Any]] = list(data.get("unmatched") or [])
    conn = duckdb.connect(str(db), read_only=True)
    try:
        terminal_rows = [
            dict(zip(TERMINAL_COLUMNS, r, strict=True))
            for r in conn.execute(
                "SELECT " + ",".join(TERMINAL_COLUMNS) + " FROM security_terminal_status ORDER BY stock_code"
            ).fetchall()
        ]
        listed_meta = {
            str(r[0]): {"name": r[1], "listing_date": str(r[2]) if r[2] else None, "is_listed": bool(r[3])}
            for r in conn.execute(
                "SELECT stock_code, name, listing_date, is_listed FROM stock_meta"
            ).fetchall()
        }
    finally:
        conn.close()
    if not terminal_rows:
        raise ValueError("security_terminal_status is empty; cannot build overlay")
    now_dt = datetime.now(CN_TZ).replace(tzinfo=None)
    fetched_at = now_dt.isoformat(sep=" ", timespec="seconds")
    flags_listing_date_missing_before = sum(
        1 for r in terminal_rows if "listing_date_missing" in str(r.get("flags") or "")
    )
    lifecycle_rows: list[dict[str, Any]] = []
    matched_codes: set[str] = set()
    for m in matched:
        code = str(m["code"])
        matched_codes.add(code)
        list_source = str(m.get("source") or "exchange_delist")
        exchange = "SSE" if list_source == "sh_delist" else "SZSE"
        is_a_share = code.startswith(("0", "3", "6"))
        bs_code = (("sh." if exchange == "SSE" else "sz.") + code) if is_a_share else None
        lifecycle_rows.append(
            {
                "stock_code": code,
                "exchange": exchange,
                "bs_code": bs_code,
                "name": m.get("name") or m.get("list_name"),
                "ipo_date": m.get("list_listing"),
                "out_date": m.get("list_term"),
                "bs_type": "1",
                "bs_status": "0",
                "name_match": _norm(m.get("name")) == _norm(m.get("list_name")),
                "history_rows": None,
                "first_date": None,
                "last_date": None,
                "is_st_days": None,
                "suspended_days": None,
                "fetched_at": fetched_at,
                "basic_response_hash": None,
                "history_response_hash": None,
                "source": list_source,
            }
        )
    # ---- terminal status overlay: full 706 + matched-only 369 ----
    update_rows: list[dict[str, Any]] = []
    for row in terminal_rows:
        code = str(row["stock_code"])
        if code in matched_codes:
            m = next(x for x in matched if str(x["code"]) == code)
            old_flags = [f for f in str(row.get("flags") or "").split(";") if f]
            new_flags = [f for f in old_flags if f != "listing_date_missing"]
            if "official_lifecycle_from_exchange" not in new_flags:
                new_flags.append("official_lifecycle_from_exchange")
            settlement = row.get("settlement_status") or SETTLEMENT_MISSING
            new_row = {
                **row,
                "listing_date": m.get("list_listing"),
                "settlement_status": settlement,
                "flags": ";".join(new_flags),
            }
            update_rows.append(new_row)
        else:
            new_row = dict(row)
        # normalize date values for JSONL
        for col in ("listing_date", "first_price_date", "last_price_date"):
            val = new_row.get(col)
            if isinstance(val, (date, datetime)):
                new_row[col] = val.isoformat()[:10]
            elif val is not None:
                new_row[col] = str(val)[:10]
        row.clear()
        row.update(new_row)
    update_by_code = {str(r["stock_code"]): r for r in update_rows}
    full_rows = [update_by_code.get(str(r["stock_code"]), r) for r in terminal_rows]
    # ---- unmatched 337 categorization ----
    unmatched_out = []
    anomalies = []
    for u in unmatched:
        code = str(u["code"])
        exchange = str(u.get("exchange") or "")
        if exchange == "BSE":
            category = "bse_old_or_successor_not_in_exchange_delist"
        elif exchange == "UNKNOWN":
            category = "b_share_not_in_exchange_delist_or_active"
        else:
            category = "sh_sz_a_code_change_or_never_listed_anomaly"
        rec = {**u, "category": category, "do_not_guess": True}
        unmatched_out.append(rec)
        if exchange in ("SSE", "SZSE"):
            hint = ANOMALY_CANDIDATES.get(code, {})
            cand = hint.get("successor_candidate")
            meta = listed_meta.get(cand) if cand else None
            anomalies.append(
                {
                    "stock_code": code,
                    "name": u.get("name"),
                    "exchange": exchange,
                    "db_listing_date": u.get("db_listing"),
                    "reason": hint.get("reason") or "sh_sz_a_not_in_exchange_delist",
                    "successor_candidate": cand,
                    "successor_meta": meta,
                    "basis": hint.get("basis"),
                    "verified": False,
                    "do_not_guess": True,
                    "note": "交易所退市清单未列；仅标记候选 successor/证据，不写入官方日期表、不猜上市/退市日",
                }
            )
    # ---- write files ----
    outputs: dict[str, dict[str, Any]] = {}
    for table_name, rows, columns in (
        ("security_lifecycle_369", lifecycle_rows, LIFECYCLE_COLUMNS),
        ("security_terminal_status_706", full_rows, TERMINAL_COLUMNS),
        ("security_terminal_status_update_369", update_rows, TERMINAL_COLUMNS),
    ):
        pq_path = out / f"{table_name}.parquet"
        jl_path = out / f"{table_name}.jsonl"
        _write_parquet_atomic(pq_path, rows, columns)
        _write_jsonl_atomic(jl_path, rows)
        outputs[table_name] = {
            "rows": len(rows),
            "columns": list(columns),
            "parquet": pq_path.name,
            "parquet_bytes": pq_path.stat().st_size,
            "parquet_sha256": _sha256_file(pq_path),
            "jsonl": jl_path.name,
            "jsonl_sha256": _sha256_file(jl_path),
        }
    _write_json_atomic(out / "unmatched_337.json", {"count": len(unmatched_out), "rows": unmatched_out})
    _write_json_atomic(
        out / "anomalies_6.json",
        {
            "count": len(anomalies),
            "rows": anomalies,
            "note": "只标记、不猜；这些 6 只不在官方退市清单，官方日期表不含它们",
        },
    )
    manifest = {
        "schema_version": 1,
        "generated_at": fetched_at,
        "inputs": {
            "matches_json": str(matches_path),
            "matches_json_sha256": _sha256_file(matches_path),
            "db_path": str(db),
            "terminal_source_rows": len(terminal_rows),
        },
        "counts": {
            "matched": len(lifecycle_rows),
            "unmatched": len(unmatched_out),
            "anomalies": len(anomalies),
            "terminal_overlay_rows": len(full_rows),
            "terminal_update_rows": len(update_rows),
            "settlement_preserved": dict(Counter(str(r.get("settlement_status")) for r in full_rows)),
            "flags_listing_date_missing_before": flags_listing_date_missing_before,
            "flags_listing_date_missing_after": sum(
                1 for r in full_rows if "listing_date_missing" in str(r.get("flags") or "")
            ),
        },
        "outputs": outputs,
        "schema_notes": {
            "security_lifecycle": {
                "official_listing_date_column": "ipo_date",
                "official_termination_date_column": "out_date",
                "source_values": ["sh_delist", "sz_delist"],
                "unavailable_bs_fields": "history_rows/first_date/last_date/is_st_days/suspended_days/hashes=NULL",
            },
            "security_terminal_status": {
                "listing_date": "official exchange listing date (matched 369); unmatched unchanged",
                "termination_date": "NO termination column in existing schema; official termination date staged in security_lifecycle.out_date only",
                "settlement_status": "preserved existing value; not fabricated; expected delist_settlement_missing",
                "flags": "matched rows remove listing_date_missing + append official_lifecycle_from_exchange",
            },
            "no_schema_change": True,
            "no_db_write": True,
        },
    }
    _write_json_atomic(out / "manifest.json", manifest)
    return manifest


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="官方交易所生命周期 369 → 可导入 staging")
    parser.add_argument("--matches-json", default=str(DEFAULT_MATCHES_JSON))
    parser.add_argument("--db-path", required=True, help="正式 DuckDB 路径（只读）")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        manifest = prepare_lifecycle_staging(args.matches_json, args.db_path, args.out_dir)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
