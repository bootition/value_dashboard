"""Baostock 最小字段历史 ST/停牌采集器（2015–2026）+ Alpha 价表对齐 staging。

背景（task-36 实测 → task-40 实现）
----------------------------------
`security_price_history`（AlphaPilot OpenData）11,703,551 行、5,481 只 SH/SZ、
2015-01-05~2026-12-17，但 `is_st` 全 NULL、`tradestatus` 全 1，状态门禁不可用。
全字段 Baostock 逐只历史太慢；实测 `query_history_k_data_plus` 只取
`date,code,tradestatus,isST` 可行且与全字段计数逐只一致，2015–2026 蓝筹均 0.1–9s/只。

本脚本 = **单 worker** 逐只 Baostock 最小字段状态采集：

* 目标：Alpha `security_price_history` distinct codes（实测 5,481 只 SH/SZ）；
* 查询：`query_history_k_data_plus(code, "date,code,tradestatus,isST",
  start_date="2015-01-01", end_date="2026-12-31", frequency="d", adjustflag="3")`；
* 每 35 只重登、请求前 0.28s、失败重登重试（含 `10001001 用户未登录` 自愈）；
* 逐只原子写 `codes/<sh|sz>.<code>.parquet` + `checkpoint.json`/`summary.json`；
* `--resume` 默认跳过已完成且文件存在的代码，不覆盖；error/empty 会重试；
* 可选 `--align`（默认在结束时）/ `--align-only`：与 Alpha 11.7M 行左连接，产出
  `status_only_daily.parquet`：
  `stock_code, date, tradestatus, is_st, status_known, source`。
  未覆盖行 `status_known=false`、`tradestatus/is_st=NULL`、`source=NULL`，绝不填假状态。
* 不写正式库、不改 shared schema；**不要多 worker**（实测 Baostock 多会话互踢 10001001）。

用法
----
    # dry-run 看目标
    uv run --locked python scripts/collect_security_status_only.py --dry-run \
      --db-path "D:\\Mr.Q\\掌控经济\\value-dashboard\\data\\valuedashboard.duckdb"

    # 小批灰测（3 只，不物化全量对齐）
    uv run --locked python scripts/collect_security_status_only.py \
      --codes 600519,000001,000002 --no-align \
      --db-path "D:\\Mr.Q\\掌控经济\\value-dashboard\\data\\valuedashboard.duckdb"

    # 全量后台（root 跑；默认结束对齐；可 --limit 200 分批）
    uv run --locked python scripts/collect_security_status_only.py \
      --db-path "D:\\Mr.Q\\掌控经济\\value-dashboard\\data\\valuedashboard.duckdb"

    # 随时看进度 / 只重建对齐表（不联网）
    uv run --locked python scripts/collect_security_status_only.py --status
    uv run --locked python scripts/collect_security_status_only.py --align-only \
      --db-path "D:\\Mr.Q\\掌控经济\\value-dashboard\\data\\valuedashboard.duckdb"
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import sys
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.financial_period import cn_now  # noqa: E402
from app.core.security_history import (  # noqa: E402
    BaostockClient,
    QueryResponse,
    hash_query_response,
)

STATUS_FIELDS: tuple[str, ...] = ("date", "code", "tradestatus", "isST")
STATUS_SOURCE = "baostock_status_only"
DEFAULT_START_DATE = "2015-01-01"
DEFAULT_END_DATE = "2026-12-31"
DEFAULT_RELOGIN_EVERY = 35
DEFAULT_REQUEST_INTERVAL = 0.28
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_REQUEST_TIMEOUT = 120.0
DEFAULT_STAGING_DIR = (
    PROJECT_ROOT / ".planning" / "2026-12-17-backtest-completion" / "status-only"
)
ALIGN_COLUMNS: tuple[str, ...] = (
    "stock_code",
    "date",
    "tradestatus",
    "is_st",
    "status_known",
    "source",
)


@dataclass(frozen=True)
class StatusTarget:
    stock_code: str
    exchange: str
    name: str
    is_listed: bool | None = None

    @property
    def bs_code(self) -> str:
        if self.exchange == "SSE":
            return f"sh.{self.stock_code}"
        if self.exchange == "SZSE":
            return f"sz.{self.stock_code}"
        raise ValueError(f"unsupported exchange for baostock: {self.exchange}")


@dataclass(frozen=True)
class StatusRow:
    date: str
    stock_code: str
    tradestatus: int
    is_st: int


def _paths(root: str | Path) -> dict[str, Path]:
    base = Path(root)
    return {
        "root": base,
        "codes": base / "codes",
        "checkpoint": base / "checkpoint.json",
        "summary": base / "summary.json",
        "log": base / "backfill.log",
        "aligned": base / "status_only_daily.parquet",
        "alignment": base / "alignment.json",
    }


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_json(path: Path, payload: Any, *, indent: int | None = 1) -> None:
    text = json.dumps(
        payload,
        ensure_ascii=False,
        indent=indent,
        separators=None if indent else (",", ":"),
    )
    _atomic_write_text(path, text)


def _now() -> str:
    return cn_now().isoformat(timespec="seconds")


def code_for_bs(bs_code: str) -> str:
    return bs_code.split(".", 1)[1] if "." in bs_code else bs_code


def load_alpha_targets(db_path: str | Path) -> list[StatusTarget]:
    """只读 formal DB：Alpha `security_price_history` distinct codes + stock_meta 基础信息。"""
    import duckdb

    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"formal duckdb not found: {path}")
    conn = duckdb.connect(str(path), read_only=True)
    try:
        rows = conn.execute(
            "SELECT DISTINCT p.stock_code, m.exchange, m.name, m.is_listed "
            "FROM security_price_history p JOIN stock_meta m ON p.stock_code = m.stock_code "
            "WHERE m.exchange IN ('SSE','SZSE') ORDER BY m.exchange, p.stock_code"
        ).fetchall()
    finally:
        conn.close()
    return [
        StatusTarget(
            stock_code=str(code),
            exchange=str(exchange),
            name=str(name or ""),
            is_listed=bool(is_listed) if is_listed is not None else None,
        )
        for code, exchange, name, is_listed in rows
    ]


def load_meta_targets(db_path: str | Path) -> list[StatusTarget]:
    """Read all SSE/SZSE A-share securities from stock_meta, including delisted.

    Used for pre-2015 status backfill: Alpha's price history only covers its
    current target universe, so old delisted codes (e.g. 600001) are absent
    there.  stock_meta still carries their SSE/SZSE identity.  This only
    selects public Baostock targets; it does not invent any status.
    """
    import duckdb

    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"formal duckdb not found: {path}")
    conn = duckdb.connect(str(path), read_only=True)
    try:
        rows = conn.execute(
            "SELECT stock_code, exchange, name, is_listed "
            "FROM stock_meta WHERE exchange IN ('SSE','SZSE') "
            "ORDER BY exchange, stock_code"
        ).fetchall()
    finally:
        conn.close()
    return [
        StatusTarget(
            stock_code=str(code),
            exchange=str(exchange),
            name=str(name or ""),
            is_listed=bool(is_listed) if is_listed is not None else None,
        )
        for code, exchange, name, is_listed in rows
    ]


def normalize_status_rows(
    response: QueryResponse,
    expected_bs_code: str,
    start_date: str = DEFAULT_START_DATE,
    end_date: str = DEFAULT_END_DATE,
) -> list[StatusRow]:
    """校验 4 字段原始返回；任何非法值/乱序/空字段 → ValueError（不写假状态）。"""
    if not response.ok:
        raise ValueError(f"download error: {response.error_code} {response.error_msg}")
    fields = list(response.fields)
    missing = [name for name in STATUS_FIELDS if name not in fields]
    if missing:
        raise ValueError(f"response missing fields {missing}; got {fields}")
    idx = {name: i for i, name in enumerate(fields)}
    start = date.fromisoformat(start_date)
    end = date.fromisoformat(end_date)
    expected_code6 = code_for_bs(expected_bs_code)
    parsed: list[StatusRow] = []
    prev: str | None = None
    for lineno, raw in enumerate(response.rows, start=1):
        if len(raw) < len(fields):
            raise ValueError(f"row {lineno}: width {len(raw)} < fields {len(fields)}")
        try:
            day = date.fromisoformat(raw[idx["date"]].strip())
            code = raw[idx["code"]].strip()
            tradestatus = raw[idx["tradestatus"]].strip()
            is_st = raw[idx["isST"]].strip()
        except Exception as exc:
            raise ValueError(f"row {lineno}: parse error: {exc}") from exc
        if code != expected_bs_code:
            raise ValueError(f"row {lineno}: code {code!r} != {expected_bs_code!r}")
        if day < start or day > end:
            raise ValueError(f"row {lineno}: date {day} outside {start_date}..{end_date}")
        if tradestatus not in ("0", "1"):
            raise ValueError(f"row {lineno}: invalid tradestatus {tradestatus!r}")
        if is_st not in ("0", "1"):
            raise ValueError(f"row {lineno}: invalid isST {is_st!r}")
        if prev is not None and day.isoformat() <= prev:
            raise ValueError(f"row {lineno}: date not strictly increasing: {day} after {prev}")
        prev = day.isoformat()
        parsed.append(
            StatusRow(
                date=prev,
                stock_code=expected_code6,
                tradestatus=int(tradestatus),
                is_st=int(is_st),
            )
        )
    return parsed


def load_checkpoint(root: str | Path) -> dict[str, Any]:
    path = _paths(root)["checkpoint"]
    if not path.exists():
        return {
            "schema_version": 1,
            "source": STATUS_SOURCE,
            "target_count": 0,
            "symbols": {},
            "last_run": None,
        }
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict):
        raise ValueError(f"checkpoint is not an object: {path}")
    loaded.setdefault("symbols", {})
    return loaded


def build_summary(root: str | Path) -> dict[str, Any]:
    """从 checkpoint 汇总；可在采集中/中断后调用。"""
    checkpoint = load_checkpoint(root)
    entries: dict[str, dict[str, Any]] = checkpoint.get("symbols") or {}
    counts = Counter(str(e.get("status", "unknown")) for e in entries.values())
    completed = [e for e in entries.values() if e.get("status") == "completed"]
    failures = []
    for bs_code, e in sorted(entries.items()):
        if e.get("status") == "completed":
            continue
        failures.append(
            {
                "stock_code": e.get("stock_code"),
                "exchange": e.get("exchange"),
                "bs_code": bs_code,
                "status": e.get("status"),
                "error": e.get("error"),
            }
        )
    target_count = int(checkpoint.get("target_count") or 0)
    completed_count = counts.get("completed", 0)
    stats = {
        "total_targets": target_count,
        "completed": completed_count,
        "empty": counts.get("empty", 0),
        "errors": counts.get("error", 0),
        "failed": len(failures),
        "remaining": max(target_count - completed_count, 0),
        "rows": sum(int(e.get("rows") or 0) for e in completed),
        "st_days": sum(int(e.get("st_days") or 0) for e in completed),
        "halt_days": sum(int(e.get("halt_days") or 0) for e in completed),
        "first_date": min((e["first_date"] for e in completed if e.get("first_date")), default=None),
        "last_date": max((e["last_date"] for e in completed if e.get("last_date")), default=None),
    }
    return {
        "schema_version": 1,
        "source": STATUS_SOURCE,
        "generated_at": _now(),
        "status": "complete" if stats["remaining"] == 0 and stats["failed"] == 0 else "running_or_incomplete",
        "stats": stats,
        "failures": failures,
        "last_run": checkpoint.get("last_run"),
        "alignment": _load_json(_paths(root)["alignment"]),
    }


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    return loaded if isinstance(loaded, dict) else None


def _write_parquet_atomic(path: Path, rows: Sequence[StatusRow]) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        {
            "stock_code": r.stock_code,
            "date": date.fromisoformat(r.date),
            "tradestatus": r.tradestatus,
            "is_st": r.is_st,
            "source": STATUS_SOURCE,
        }
        for r in rows
    ]
    schema = pa.schema(
        [
            ("stock_code", pa.string()),
            ("date", pa.date32()),
            ("tradestatus", pa.int64()),
            ("is_st", pa.int64()),
            ("source", pa.string()),
        ]
    )
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        pq.write_table(pa.Table.from_pylist(records, schema=schema), tmp)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _write_summary_and_checkpoint(
    root: Path, checkpoint: dict[str, Any], extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    paths = _paths(root)
    _atomic_write_json(paths["checkpoint"], checkpoint, indent=1)
    summary = build_summary(root)
    if extra:
        summary.update(extra)
    _atomic_write_json(paths["summary"], summary, indent=1)
    return summary


def run_collect(
    targets: Sequence[StatusTarget],
    staging_root: str | Path,
    *,
    client: Any | None = None,
    start_date: str = DEFAULT_START_DATE,
    end_date: str = DEFAULT_END_DATE,
    relogin_every: int = DEFAULT_RELOGIN_EVERY,
    request_interval: float = DEFAULT_REQUEST_INTERVAL,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    limit: int | None = None,
    resume: bool = True,
    align: bool = True,
    alpha_db_path: str | Path | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """单 worker 采集；返回 summary（含 last_run；如 align 则含 alignment）。

    ``resume=True`` 跳过 completed 且 per-code parquet 存在的代码；error/empty 会重试。
    """
    root = Path(staging_root)
    paths = _paths(root)
    paths["codes"].mkdir(parents=True, exist_ok=True)
    source = client if client is not None else BaostockClient(request_timeout=DEFAULT_REQUEST_TIMEOUT)
    log = log_fn or (lambda _message: None)
    checkpoint = load_checkpoint(root)
    entries: dict[str, dict[str, Any]] = checkpoint.setdefault("symbols", {})
    checkpoint["target_count"] = len(targets)
    checkpoint["source"] = STATUS_SOURCE
    checkpoint["params"] = {
        "start_date": start_date,
        "end_date": end_date,
        "relogin_every": relogin_every,
        "request_interval": request_interval,
        "max_attempts": max_attempts,
        "limit": limit,
        "resume": resume,
        "single_worker": True,
    }
    started_at = _now()
    t_run = time.perf_counter()
    processed = skipped = newly_completed = 0
    aborted: str | None = None
    stopped_by_limit = False
    since_login = 0

    def _login_or_raise() -> None:
        code, msg = source.login()
        if str(code) != "0":
            raise RuntimeError(f"baostock login failed: error_code={code} error_msg={msg}")

    def _relogin() -> None:
        with contextlib.suppress(Exception):
            source.logout()
        _login_or_raise()

    def _call_with_retry(code: str) -> QueryResponse | None:
        nonlocal since_login
        last_error = "unknown error"
        for attempt in range(1, max_attempts + 1):
            if request_interval > 0:
                sleep_fn(request_interval)
            response: QueryResponse | None = None
            try:
                response = source.query_history(code, STATUS_FIELDS, start_date, end_date)
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                if response.error_code == "0":
                    return response
                last_error = f"error_code={response.error_code} error_msg={response.error_msg}"
            log(f"RETRY {code} attempt={attempt}/{max_attempts} {last_error}")
            if attempt >= max_attempts:
                break
            _relogin()
            since_login = 0
        return None

    try:
        _login_or_raise()
        for target in targets:
            if processed >= (limit if limit is not None else len(targets)):
                stopped_by_limit = True
                break
            bs_code = target.bs_code
            code_file = paths["codes"] / f"{bs_code}.parquet"
            prior = entries.get(bs_code) or {}
            if resume and prior.get("status") == "completed" and code_file.exists():
                skipped += 1
                continue
            if since_login >= max(1, relogin_every):
                _relogin()
                since_login = 0
            since_login += 1
            t_symbol = time.perf_counter()
            fetched_at = _now()
            status = "error"
            error: str | None = None
            rows: list[StatusRow] = []
            raw_hash: str | None = None
            response = _call_with_retry(bs_code)
            if response is None:
                error = "history query failed after retries"
            elif not response.rows:
                # error_code=0 且 0 行：如实记 empty（不是 completed；不写假状态；续跑会重试）
                status = "empty"
            else:
                try:
                    rows = normalize_status_rows(response, bs_code, start_date, end_date)
                except ValueError as exc:
                    error = f"validation: {exc}"
                else:
                    raw_hash = hash_query_response(response)
            elapsed_s = round(time.perf_counter() - t_symbol, 3)
            entry: dict[str, Any] = {
                "stock_code": target.stock_code,
                "exchange": target.exchange,
                "name": target.name,
                "bs_code": bs_code,
                "status": status,
                "rows": len(rows),
                "st_days": sum(1 for r in rows if r.is_st == 1),
                "halt_days": sum(1 for r in rows if r.tradestatus == 0),
                "first_date": rows[0].date if rows else None,
                "last_date": rows[-1].date if rows else None,
                "raw_hash": raw_hash,
                "error": error,
                "elapsed_s": elapsed_s,
                "fetched_at": fetched_at,
                "file": code_file.name if rows else None,
            }
            if rows:
                _write_parquet_atomic(code_file, rows)
                status = "completed"
                entry["status"] = "completed"
                newly_completed += 1
            entries[bs_code] = entry
            processed += 1
            checkpoint["generated_at"] = _now()
            _write_summary_and_checkpoint(root, checkpoint)
            if status == "completed":
                log(
                    f"OK {bs_code} rows={entry['rows']} ST={entry['st_days']} halt={entry['halt_days']} "
                    f"{entry['first_date']}..{entry['last_date']} {elapsed_s:.2f}s"
                )
            else:
                log(f"{status.upper()} {bs_code} error={error} {elapsed_s:.2f}s")
    except Exception as exc:  # noqa: BLE001 - 顶层记录 aborted，保留已完成 checkpoint
        aborted = f"{type(exc).__name__}: {exc}"
        log(f"ABORTED {aborted}")

    last_run = {
        "started_at": started_at,
        "finished_at": _now(),
        "elapsed_s": round(time.perf_counter() - t_run, 2),
        "processed": processed,
        "skipped_completed": skipped,
        "newly_completed": newly_completed,
        "aborted": aborted,
        "stopped_by_limit": stopped_by_limit,
    }
    checkpoint["last_run"] = last_run
    checkpoint["generated_at"] = _now()
    _write_summary_and_checkpoint(root, checkpoint)
    extra: dict[str, Any] | None = None
    if align and alpha_db_path is not None:
        aligned = align_status_with_alpha(alpha_db_path, root)
        extra = {"alignment": aligned}
    return _write_summary_and_checkpoint(root, checkpoint, extra)


def _sql_str(path: Path) -> str:
    return "'" + path.as_posix().replace("'", "''") + "'"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def align_status_with_alpha(
    alpha_db_path: str | Path,
    staging_root: str | Path,
    out_path: str | Path | None = None,
) -> dict[str, Any]:
    """Alpha `security_price_history` 左连接已采状态 → `status_only_daily.parquet`。

    每个 Alpha 行保留：`stock_code, date, tradestatus, is_st, status_known, source`。
    未覆盖行 status_known=false、tradestatus/is_st=NULL、source=NULL（不编造）。
    """
    import duckdb

    root = Path(staging_root)
    paths = _paths(root)
    out = Path(out_path) if out_path is not None else paths["aligned"]
    out.parent.mkdir(parents=True, exist_ok=True)
    checkpoint = load_checkpoint(root)
    entries: dict[str, dict[str, Any]] = checkpoint.get("symbols") or {}
    completed_files = sorted(
        paths["codes"] / f"{bs}.parquet"
        for bs, e in entries.items()
        if e.get("status") == "completed" and (paths["codes"] / f"{bs}.parquet").exists()
    )
    alpha_path = Path(alpha_db_path)
    if not alpha_path.exists():
        raise FileNotFoundError(f"alpha duckdb not found: {alpha_path}")
    con = duckdb.connect()
    tmp = out.with_name(f"{out.name}.{os.getpid()}.tmp")
    try:
        con.execute(f"ATTACH {_sql_str(alpha_path)} AS alpha_db (READ_ONLY)")
        if completed_files:
            file_list = "[" + ",".join(_sql_str(p) for p in completed_files) + "]"
            con.execute(
                "CREATE TEMP TABLE status_raw AS "
                "SELECT CAST(stock_code AS VARCHAR) AS stock_code, "
                "CAST(date AS DATE) AS status_date, "
                "CAST(tradestatus AS INTEGER) AS tradestatus, "
                "CAST(is_st AS INTEGER) AS is_st "
                f"FROM read_parquet({file_list})"
            )
            sql = (
                "SELECT p.stock_code, p.trade_date AS date, "
                "CASE WHEN s.stock_code IS NOT NULL THEN s.tradestatus ELSE NULL END AS tradestatus, "
                "CASE WHEN s.stock_code IS NOT NULL THEN s.is_st ELSE NULL END AS is_st, "
                "(s.stock_code IS NOT NULL) AS status_known, "
                "CASE WHEN s.stock_code IS NOT NULL THEN 'baostock_status_only' ELSE NULL END AS source "
                "FROM alpha_db.security_price_history p "
                "LEFT JOIN status_raw s ON p.stock_code = s.stock_code AND p.trade_date = s.status_date"
            )
        else:
            sql = (
                "SELECT p.stock_code, p.trade_date AS date, "
                "CAST(NULL AS INTEGER) AS tradestatus, CAST(NULL AS INTEGER) AS is_st, "
                "FALSE AS status_known, CAST(NULL AS VARCHAR) AS source "
                "FROM alpha_db.security_price_history p"
            )
        con.execute(f"COPY ({sql}) TO {_sql_str(tmp)} (FORMAT PARQUET, COMPRESSION ZSTD)")
        os.replace(tmp, out)
        stats_row = con.execute(
            "SELECT count(*) AS alpha_rows, "
            "count(*) FILTER (WHERE status_known) AS known_rows, "
            "count(*) FILTER (WHERE NOT status_known) AS unknown_rows, "
            "count(DISTINCT stock_code) AS total_codes, "
            "count(DISTINCT stock_code) FILTER (WHERE status_known) AS known_codes, "
            "coalesce(sum(CASE WHEN status_known AND is_st = 1 THEN 1 ELSE 0 END),0) AS st_rows, "
            "coalesce(sum(CASE WHEN status_known AND tradestatus = 0 THEN 1 ELSE 0 END),0) AS halt_rows "
            f"FROM read_parquet({_sql_str(out)})"
        ).fetchone()
    finally:
        con.close()
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    alpha_rows, known_rows, unknown_rows, total_codes, known_codes, st_rows, halt_rows = stats_row
    result = {
        "generated_at": _now(),
        "source": STATUS_SOURCE,
        "alpha_db_path": str(alpha_path),
        "output_path": str(out),
        "status_files": len(completed_files),
        "columns": list(ALIGN_COLUMNS),
        "alpha_rows": int(alpha_rows),
        "known_rows": int(known_rows),
        "unknown_rows": int(unknown_rows),
        "known_pct": round(100.0 * int(known_rows) / int(alpha_rows), 4) if alpha_rows else 0.0,
        "total_codes": int(total_codes),
        "known_codes": int(known_codes),
        "st_rows": int(st_rows),
        "halt_rows": int(halt_rows),
        "unknown_semantics": "status_known=false,tradestatus=NULL,is_st=NULL,source=NULL",
        "bytes": out.stat().st_size,
        "sha256": _sha256_file(out),
    }
    _atomic_write_json(paths["alignment"], result, indent=1)
    _atomic_write_json(
        paths["summary"],
        {**build_summary(root), "alignment": result},
        indent=1,
    )
    return result


def _normalize_code(raw: str) -> str:
    text = raw.strip().lower()
    if text.startswith(("sh.", "sz.")):
        text = text.split(".", 1)[1]
    return text.strip()


def _select_targets(targets: list[StatusTarget], codes: str | None) -> tuple[list[StatusTarget], list[str]]:
    if not codes:
        return list(targets), []
    requested = {_normalize_code(p) for p in codes.split(",") if p.strip()}
    by_code = {t.stock_code: t for t in targets}
    selected = [t for t in targets if t.stock_code in requested]
    return selected, sorted(c for c in requested if c not in by_code)


def _default_db_path() -> str:
    env = os.environ.get("VD_DUCKDB_PATH")
    if env:
        return env
    return str(PROJECT_ROOT / "data" / "valuedashboard.duckdb")


def _make_logger(log_path: Path) -> Callable[[str], None]:
    log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(message: str) -> None:
        line = f"{cn_now().strftime('%Y-%m-%d %H:%M:%S')} {message}"
        print(line, flush=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    return log


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Baostock 最小字段历史 ST/停牌采集（4 字段 2015–2026）+ Alpha 对齐 staging"
    )
    parser.add_argument("--db-path", default=_default_db_path(), help="正式 DuckDB 路径（只读）")
    parser.add_argument("--staging-dir", default=str(DEFAULT_STAGING_DIR))
    parser.add_argument("--codes", default=None, help="只处理这些代码（灰测），逗号分隔")
    parser.add_argument(
        "--targets-from-meta", action="store_true",
        help="从 stock_meta 的 SSE/SZSE 全量证券（含退市老股）构建目标；用于 pre-2015 状态补采",
    )
    parser.add_argument("--limit", type=int, default=None, help="本次最多新处理 N 只（不含跳过）")
    parser.add_argument("--resume", action="store_true", default=True, help="默认续跑跳过已完成")
    parser.add_argument("--no-resume", dest="resume", action="store_false", help="忽略 completed 重新抓")
    parser.add_argument("--relogin-every", type=int, default=DEFAULT_RELOGIN_EVERY)
    parser.add_argument("--request-interval", type=float, default=DEFAULT_REQUEST_INTERVAL)
    parser.add_argument("--max-attempts", type=int, default=DEFAULT_MAX_ATTEMPTS)
    parser.add_argument("--request-timeout", type=float, default=DEFAULT_REQUEST_TIMEOUT)
    parser.add_argument("--start-date", default=DEFAULT_START_DATE)
    parser.add_argument("--end-date", default=DEFAULT_END_DATE)
    parser.add_argument("--align", action="store_true", default=True, help="结束自动对齐 Alpha")
    parser.add_argument("--no-align", dest="align", action="store_false", help="不自动对齐（分批时可关）")
    parser.add_argument("--align-only", action="store_true", help="只用已有 status 文件重建对齐表")
    parser.add_argument("--status", action="store_true", help="打印 summary，不联网")
    parser.add_argument("--dry-run", action="store_true", help="只列目标，不联网")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = Path(args.staging_dir)
    if args.status:
        print(json.dumps(build_summary(root), ensure_ascii=False, indent=2))
        return 0
    if args.align_only:
        result = align_status_with_alpha(args.db_path, root)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    try:
        targets = (
            load_meta_targets(args.db_path)
            if args.targets_from_meta else load_alpha_targets(args.db_path)
        )
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    selected, unknown = _select_targets(targets, args.codes)
    if unknown:
        print(f"ERROR: codes not in target set: {unknown}", file=sys.stderr)
        return 2
    if args.dry_run:
        print(
            json.dumps(
                {
                    "db_path": args.db_path,
                    "target_set": (
                        "stock_meta_SH/SZ_ALL" if args.targets_from_meta
                        else "alpha_security_price_history_SH/SZ"
                    ),
                    "alpha_targets": len(targets),
                    "selected": len(selected),
                    "requested_codes": sorted({t.stock_code for t in selected})[:20],
                    "range": f"{args.start_date}..{args.end_date}",
                    "fields": list(STATUS_FIELDS),
                    "staging_dir": str(root),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    if not selected:
        print("ERROR: no target selected", file=sys.stderr)
        return 2
    root.mkdir(parents=True, exist_ok=True)
    log = _make_logger(_paths(root)["log"])
    log(
        f"START source={STATUS_SOURCE} targets={len(selected)} limit={args.limit} "
        f"relogin_every={args.relogin_every} interval={args.request_interval} "
        f"range={args.start_date}..{args.end_date} single_worker=true staging={root}"
    )
    try:
        result = run_collect(
            selected,
            root,
            client=BaostockClient(request_timeout=args.request_timeout),
            start_date=args.start_date,
            end_date=args.end_date,
            relogin_every=args.relogin_every,
            request_interval=args.request_interval,
            max_attempts=args.max_attempts,
            limit=args.limit,
            resume=args.resume,
            align=args.align,
            alpha_db_path=args.db_path,
            log_fn=log,
        )
    except Exception as exc:  # noqa: BLE001
        log(f"FATAL {type(exc).__name__}: {exc}")
        return 1
    stats = result.get("stats", {})
    last_run = result.get("last_run") or {}
    log(
        "END completed={c} empty={e} errors={err} failed={f} remaining={r} rows={rows} "
        "st={st} halt={halt} elapsed_s={el}".format(
            c=stats.get("completed"),
            e=stats.get("empty"),
            err=stats.get("errors"),
            f=stats.get("failed"),
            r=stats.get("remaining"),
            rows=stats.get("rows"),
            st=stats.get("st_days"),
            halt=stats.get("halt_days"),
            el=last_run.get("elapsed_s"),
        )
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    hard = int(stats.get("errors") or 0) + int(stats.get("empty") or 0)
    aborted = bool(last_run.get("aborted"))
    return 1 if (aborted or hard) else 0


if __name__ == "__main__":
    raise SystemExit(main())
