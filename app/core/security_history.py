"""Baostock 退市/非上市证券历史行情与身份采集（仅 staging，不写正式库）。

背景（2026-12-17，task-10 侦察 → task-15 实现）
----------------------------------------------
正式库 ``stock_meta`` 有 706 只 ``is_listed=false`` 证券，``price_daily_raw``
只覆盖其中 7 只；``listing_date`` 缺 699 只，``is_st`` / ``is_suspended``
几乎全 NULL，且没有 ``delisting_date``、``security_status_history``。
侦察（``.planning/2026-12-17-backtest-completion/universe-price-findings.md``）
实测 Baostock 可对 SH/SZ 非上市 A 股取得：

* ``query_stock_basic``：``ipoDate`` / ``outDate`` / ``code_name`` / ``status``；
* ``query_history_k_data_plus``（``adjustflag=3`` 原始价）：从上市到终止的日线，
  含 ``preclose`` / ``volume`` / ``tradestatus`` / ``isST``。

本模块只做**可续跑采集 + staging 落盘**，不修改正式数据库、不导入正式表。
后续由单独导入器消费 staging（另行评审），避免本轮绕过 schema 契约。

硬约束（实测踩过的坑）
--------------------
1. **不能把会话失效当“无数据”**：逐只 session 约 100 次查询后返回
   ``error_code=10001001``（用户未登录）且 rows 为空。必须检查 ``error_code``；
   ``error_code!='0'`` → 记录 error 并可重试，绝不当成 basic_missing。
2. **约每 35 只重登**：``bs.logout()+bs.login()``；默认 ``relogin_every=35``。
3. **限速 0.28s**：``request_interval=0.28``，每次请求前 sleep（测试注入 fake sleep）。
4. **逐只 checkpoint**：每只先原子写 ``symbols/<bs_code>.json``（含原始 rows/basic
   和响应哈希），再原子更新 ``checkpoint.json`` / ``summary.json``；中断后可续跑。
   已 ``completed`` 与 ``basic_missing``（error_code=0 且 0 行）默认跳过；
   ``error`` / ``quality_failed`` / ``history_missing`` 下次会重试。
5. 原始响应哈希 = 对 ``error_code/error_msg/fields/rows`` 的规范化 JSON 做 SHA-256。
6. ``outDate`` 只是最后记录日/生命周期终点；末行往往 ``tradestatus=0``、成交量空，
   **不能**当退市结算价。``status=0`` 也包含吸收合并/换股/代码转换，不等于强制退市。
7. 范围仅 SH/SZ A 股（345 只目标）；BSE 246、B 股 115、2 个无记录代码不猜，
   只在 summary 的 ``out_of_scope`` / failures 中如实披露。

主要 API
--------
* :func:`load_nonlisted_targets` —— 只读正式库取 SH/SZ 非上市证券（只 SELECT）。
* :func:`run_backfill` —— 可续跑采集、校验、checkpoint、materialize。
* :func:`materialize_staging` —— 从已完成 symbol JSON 生成 JSONL + Parquet。
* :func:`build_summary` —— 供脚本 ``--status`` / 中断后续跑查看进度。
* :class:`BaostockClient` —— 真实 Baostock 适配器（延迟 import）。
* 纯函数 :func:`parse_basic_response` / :func:`validate_basic` /
  :func:`parse_history_rows` / :func:`validate_history` / :func:`hash_query_response`。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from collections import Counter
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from app.core.financial_period import cn_now

#: 来源标识（写入 staging/summary；不写入正式表）。
SECURITY_HISTORY_SOURCE = "baostock_security_history"
STAGING_SCHEMA_VERSION = 1

#: query_history_k_data_plus 固定字段（顺序与 Baostock 返回 fields 一致；按名字映射）。
BAOSTOCK_HISTORY_FIELDS: tuple[str, ...] = (
    "date",
    "code",
    "open",
    "high",
    "low",
    "close",
    "preclose",
    "volume",
    "amount",
    "adjustflag",
    "turn",
    "tradestatus",
    "pctChg",
    "isST",
)
BAOSTOCK_BASIC_FIELDS: tuple[str, ...] = (
    "code",
    "code_name",
    "ipoDate",
    "outDate",
    "type",
    "status",
)

DEFAULT_START_DATE = "1990-01-01"
DEFAULT_END_DATE = "2026-12-31"
DEFAULT_RELOGIN_EVERY = 35
DEFAULT_REQUEST_INTERVAL = 0.28
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_MATERIALIZE_EVERY = 25
DEFAULT_REQUEST_TIMEOUT = 120.0
TARGET_EXCHANGES: tuple[str, ...] = ("SSE", "SZSE")
SKIP_STATUSES: tuple[str, ...] = ("completed", "basic_missing")
SESSION_EXPIRED_ERROR_CODE = "10001001"

#: 两种采集宇宙的 scope_note（写入 checkpoint/summary，明确哪些不在范围、不猜）。
NONLISTED_SCOPE_NOTE = (
    "SH/SZ 非上市 A 股；BSE 246 只、B 股 115 只、无 Baostock 记录的 2 只"
    "（601313、300646）不在可采集范围，不猜；outDate 不是退市结算价。"
)
LISTED_SCOPE_NOTE = (
    "SH/SZ 上市 A 股（5,225 只）；BSE 上市 358 只 Baostock 不支持、不在本 staging。"
    "历史 isST 为 binary flag（ST/*ST/PT 不细分）；preclose 不能单独算总回报；"
    "本 staging 仅采集归档，不是正式表。"
)
SCOPE_NOTES: dict[str, str] = {
    "nonlisted": NONLISTED_SCOPE_NOTE,
    "listed": LISTED_SCOPE_NOTE,
}
UNIVERSE_CHOICES: tuple[str, ...] = ("nonlisted", "listed")


class BackfillAborted(RuntimeError):
    """登录失败等导致采集无法继续；已完成部分保留在 checkpoint/staging。"""


@dataclass(frozen=True)
class TargetSecurity:
    """正式库中一只待回填证券（默认沿用非上市口径；``is_listed=True`` 为上市股）。"""

    stock_code: str
    name: str
    exchange: str
    listing_date: str | None = None
    is_st: bool | None = None
    is_suspended: bool | None = None
    is_listed: bool = False

    @property
    def bs_code(self) -> str:
        mapped = to_baostock_code(self.stock_code, self.exchange)
        if mapped is None:
            raise ValueError(f"unsupported exchange for baostock: {self.exchange}")
        return mapped


@dataclass(frozen=True)
class QueryResponse:
    """一次 Baostock 查询的原始返回（未做类型转换）。"""

    fields: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    error_code: str
    error_msg: str

    @property
    def ok(self) -> bool:
        return self.error_code == "0"


@dataclass(frozen=True)
class BasicInfo:
    """``query_stock_basic`` 首行解析结果（另保留 raw_row 与响应哈希）。"""

    bs_code: str
    bs_name: str
    ipo_date: str | None
    out_date: str | None
    security_type: str
    status: str
    raw_row: tuple[str, ...]


@dataclass(frozen=True)
class HistoryRow:
    """一条日线。原始价（adjustflag=3）+ 每日交易/ST 状态。"""

    date: str
    code: str
    open: float
    high: float
    low: float
    close: float
    preclose: float | None
    volume: float | None
    amount: float | None
    adjustflag: str
    turn: float | None
    tradestatus: int
    pct_chg: float | None
    is_st: int


@dataclass(frozen=True)
class QualityIssue:
    """数据质量检查项；severity='error' 的证券不会进入 completed/正式 staging 表。"""

    severity: str
    code: str
    message: str


class SecuritySource(Protocol):
    """可注入的数据源协议（测试用 Fake；生产用 BaostockClient）。"""

    def login(self) -> tuple[str, str]: ...

    def logout(self) -> None: ...

    def query_stock_basic(self, bs_code: str) -> QueryResponse: ...

    def query_history(
        self, bs_code: str, fields: Sequence[str], start_date: str, end_date: str
    ) -> QueryResponse: ...


class BaostockClient:
    """真实 Baostock 适配器；延迟 import 使离线测试无需 baostock 客户端。"""

    def __init__(self, request_timeout: float = DEFAULT_REQUEST_TIMEOUT) -> None:
        self._bs: Any = None
        self.request_timeout = request_timeout

    def _module(self) -> Any:
        if self._bs is None:
            import baostock  # 仅真实运行需要；data-sources extra 已安装

            self._bs = baostock
        return self._bs

    def login(self) -> tuple[str, str]:
        if self.request_timeout and self.request_timeout > 0:
            # baostock 的 socketutil.send_msg 用阻塞 recv 且无超时；不设超时会在
            # 服务端半开/卡住时无限阻塞（2026-12-17 全量实跑 sh.600122 卡住 >4 分钟）。
            # socket.setdefaulttimeout 同时保护 login 的 connect；登录成功后再显式
            # 给 context.default_socket 设丢包/接收超时。
            import socket

            socket.setdefaulttimeout(self.request_timeout)
        result = self._module().login()
        code = str(result.error_code)
        if code == "0":
            self._apply_socket_timeout()
        return code, str(result.error_msg)

    def _apply_socket_timeout(self) -> None:
        if not self.request_timeout or self.request_timeout <= 0:
            return None
        try:
            import baostock.common.context as bs_context

            sock = getattr(bs_context, "default_socket", None)
            if sock is not None and hasattr(sock, "settimeout"):
                sock.settimeout(self.request_timeout)
        except Exception:
            # 设超时是防御性增强；失败不应中断登录后的正常查询。
            return None
        return None

    def logout(self) -> None:
        try:
            self._module().logout()
        except Exception:
            # Baostock 的 logout 偶发 failed；不影响已取回与已落盘数据。
            return None

    @staticmethod
    def _drain(result_set: Any) -> QueryResponse:
        fields = tuple(str(f) for f in (getattr(result_set, "fields", None) or ()))
        rows: list[tuple[str, ...]] = []
        while str(result_set.error_code) == "0" and result_set.next():
            rows.append(tuple(str(v) for v in result_set.get_row_data()))
        return QueryResponse(
            fields=fields,
            rows=tuple(rows),
            error_code=str(result_set.error_code),
            error_msg=str(result_set.error_msg),
        )

    def query_stock_basic(self, bs_code: str) -> QueryResponse:
        return self._drain(self._module().query_stock_basic(code=bs_code))

    def query_history(
        self, bs_code: str, fields: Sequence[str], start_date: str, end_date: str
    ) -> QueryResponse:
        return self._drain(
            self._module().query_history_k_data_plus(
                bs_code,
                ",".join(fields),
                start_date=start_date,
                end_date=end_date,
                frequency="d",
                adjustflag="3",
            )
        )


def to_baostock_code(stock_code: str, exchange: str) -> str | None:
    """把正式库裸代码 + exchange 映射成 Baostock 的 ``sh.`` / ``sz.`` 代码。"""
    code = (stock_code or "").strip()
    exch = (exchange or "").strip().upper()
    if not code:
        return None
    if code.lower().startswith(("sh.", "sz.")):
        return code.lower()
    if exch == "SSE":
        return f"sh.{code}"
    if exch == "SZSE":
        return f"sz.{code}"
    return None


def normalize_name(name: str | None) -> str:
    """名称比较去掉空格（DB 旧简称常有 ``*ST 长油`` 的空格形式）。"""
    return (name or "").replace(" ", "").replace("\u3000", "").strip()


def names_match(db_name: str | None, bs_name: str | None) -> bool:
    return normalize_name(db_name) == normalize_name(bs_name)


def _clean_date(value: str | None, field_name: str) -> str | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError as exc:
        raise ValueError(f"invalid {field_name}: {text!r}") from exc


def _parse_float(value: str | None, field_name: str) -> float | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError as exc:
        raise ValueError(f"invalid {field_name}: {text!r}") from exc


def _required_float(value: str | None, field_name: str) -> float:
    parsed = _parse_float(value, field_name)
    if parsed is None:
        raise ValueError(f"missing {field_name}")
    return parsed


def _parse_flag(value: str | None, field_name: str) -> int:
    text = (value or "").strip()
    if text not in ("0", "1"):
        raise ValueError(f"invalid {field_name}: {value!r}")
    return int(text)


def _field_index(fields: Sequence[str], required: Sequence[str]) -> dict[str, int]:
    index = {name: i for i, name in enumerate(fields)}
    missing = [name for name in required if name not in index]
    if missing:
        raise ValueError(f"response missing fields: {missing}; got {list(fields)}")
    return index


def hash_query_response(response: QueryResponse) -> str:
    """原始响应哈希：规范化 JSON 的 SHA-256（含 error_code/error_msg/fields/rows）。"""
    payload = {
        "error_code": response.error_code,
        "error_msg": response.error_msg,
        "fields": list(response.fields),
        "rows": [list(row) for row in response.rows],
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def parse_basic_response(response: QueryResponse) -> BasicInfo:
    """解析 ``query_stock_basic`` 的首行；空响应由调用方先判为 basic_missing。"""
    if not response.rows:
        raise ValueError("empty basic response")
    idx = _field_index(response.fields, BAOSTOCK_BASIC_FIELDS)
    row = response.rows[0]
    if len(row) < len(response.fields):
        raise ValueError(f"basic row width {len(row)} < fields {len(response.fields)}")
    return BasicInfo(
        bs_code=row[idx["code"]].strip(),
        bs_name=row[idx["code_name"]].strip(),
        ipo_date=_clean_date(row[idx["ipoDate"]], "ipoDate"),
        out_date=_clean_date(row[idx["outDate"]], "outDate"),
        security_type=row[idx["type"]].strip(),
        status=row[idx["status"]].strip(),
        raw_row=tuple(row),
    )


def validate_basic(target: TargetSecurity, info: BasicInfo) -> list[QualityIssue]:
    """校验身份/日期一致性；error 级问题使该证券不进入 completed。"""
    issues: list[QualityIssue] = []

    def add(code: str, message: str) -> None:
        issues.append(QualityIssue("error", code, message))

    if not info.bs_code or info.bs_code != target.bs_code:
        add("basic_code_mismatch", f"baostock code={info.bs_code!r}, expected {target.bs_code!r}")
    if not info.bs_name:
        add("basic_missing_name", "baostock code_name is empty")
    if info.security_type not in ("1",):
        add("basic_type_unexpected", f"type={info.security_type!r}; expected '1' (stock)")
    if info.status not in ("0", "1"):
        add("basic_status_invalid", f"status={info.status!r}; expected '0' or '1'")
    if target.is_listed:
        # 上市股：Baostock 必须 status=1 且无 outDate；status=0 说明 DB 与源冲突，
        # 不能把“已终止”的行情当仍上市，也不能静默合并。
        if info.status == "0":
            add(
                "identity_conflict",
                "db is_listed=true but baostock status=0 (delisted/terminated in source)",
            )
        if info.status == "1" and info.out_date is not None:
            add(
                "identity_conflict",
                f"db is_listed=true but baostock status=1 with outDate={info.out_date}",
            )
    else:
        # 非上市股：Baostock 必须 status=0 且有 outDate；status=1 可能代码被复用。
        if info.status == "0" and info.out_date is None:
            add("basic_missing_out_date", "status=0 but outDate is empty")
        if info.status == "1":
            add(
                "identity_conflict",
                "db is_listed=false but baostock status=1 (code may be reused)",
            )
    if info.ipo_date is None:
        add("basic_missing_ipo_date", "ipoDate is empty")
    if target.listing_date and info.ipo_date and target.listing_date != info.ipo_date:
        add(
            "listing_date_conflict",
            f"db listing_date={target.listing_date} != baostock ipoDate={info.ipo_date}",
        )
    if info.ipo_date and info.out_date and info.out_date < info.ipo_date:
        add("basic_out_before_ipo", f"outDate={info.out_date} < ipoDate={info.ipo_date}")
    return issues


def parse_history_rows(
    fields: Sequence[str], rows: Sequence[Sequence[str]]
) -> list[HistoryRow]:
    """解析原始日线行；保留 preclose/volume/tradestatus/isST（以及其它字段）。"""
    idx = _field_index(fields, BAOSTOCK_HISTORY_FIELDS)
    parsed: list[HistoryRow] = []
    for lineno, row in enumerate(rows, start=1):
        if len(row) < len(fields):
            raise ValueError(f"row {lineno} width {len(row)} < fields {len(fields)}")
        try:
            parsed.append(
                HistoryRow(
                    date=_clean_date(row[idx["date"]], "date") or "",
                    code=row[idx["code"]].strip(),
                    open=_required_float(row[idx["open"]], "open"),
                    high=_required_float(row[idx["high"]], "high"),
                    low=_required_float(row[idx["low"]], "low"),
                    close=_required_float(row[idx["close"]], "close"),
                    preclose=_parse_float(row[idx["preclose"]], "preclose"),
                    volume=_parse_float(row[idx["volume"]], "volume"),
                    amount=_parse_float(row[idx["amount"]], "amount"),
                    adjustflag=row[idx["adjustflag"]].strip(),
                    turn=_parse_float(row[idx["turn"]], "turn"),
                    tradestatus=_parse_flag(row[idx["tradestatus"]], "tradestatus"),
                    pct_chg=_parse_float(row[idx["pctChg"]], "pctChg"),
                    is_st=_parse_flag(row[idx["isST"]], "isST"),
                )
            )
        except ValueError as exc:
            raise ValueError(f"row {lineno}: {exc}") from exc
    return parsed


def validate_history(
    target: TargetSecurity,
    info: BasicInfo,
    rows: Sequence[HistoryRow],
) -> list[QualityIssue]:
    """校验价格/日期/状态完整性；error 级问题不进入 completed。"""
    issues: list[QualityIssue] = []
    seen_codes: set[str] = set()

    def add(severity: str, code: str, message: str) -> None:
        if code in seen_codes:
            return
        seen_codes.add(code)
        issues.append(QualityIssue(severity, code, message))

    if not rows:
        add("error", "empty_history", "history rows is empty")
        return issues
    last = rows[-1]
    if info.ipo_date and rows[0].date < info.ipo_date:
        add("error", "before_listing", f"first date {rows[0].date} < ipoDate {info.ipo_date}")
    if info.out_date and last.date > info.out_date:
        add("error", "after_delisting", f"last date {last.date} > outDate {info.out_date}")
    prev_date: str | None = None
    seen_dates: set[str] = set()
    for row in rows:
        if row.code != target.bs_code:
            add("error", "row_code_mismatch", f"row code {row.code!r} != {target.bs_code!r}")
        if not row.date:
            add("error", "row_missing_date", "row date is empty")
        if row.date in seen_dates:
            add("error", "duplicate_date", f"duplicate date {row.date}")
        seen_dates.add(row.date)
        if prev_date is not None and row.date < prev_date:
            add("error", "non_monotonic_dates", f"{row.date} after {prev_date}")
        prev_date = row.date
        if row.adjustflag != "3":
            add("error", "unexpected_adjustflag", f"adjustflag={row.adjustflag!r}; expected '3'")
        if row.tradestatus not in (0, 1):
            add("error", "invalid_tradestatus", f"tradestatus={row.tradestatus!r} on {row.date}")
        if row.is_st not in (0, 1):
            add("error", "invalid_is_st", f"isST={row.is_st!r} on {row.date}")
        if row.close <= 0 or row.open <= 0 or row.high <= 0 or row.low <= 0:
            add(
                "error",
                "nonpositive_price",
                f"OHLC has nonpositive value on {row.date}: "
                f"o={row.open} h={row.high} l={row.low} c={row.close}",
            )
        if row.tradestatus == 1:
            if row.volume is None:
                add("error", "tradable_missing_volume", f"tradable row {row.date} has empty volume")
            elif row.volume < 0:
                add("error", "negative_volume", f"tradable row {row.date} volume={row.volume}")
            if row.preclose is None:
                add("warning", "tradable_missing_preclose", f"preclose empty on {row.date}")
        if row.low > row.high:
            add("error", "low_above_high", f"low={row.low} > high={row.high} on {row.date}")
    if not any(row.tradestatus == 1 for row in rows):
        add("warning", "no_tradable_rows", "all rows have tradestatus=0")
    if info.out_date and last.date == info.out_date and last.tradestatus == 1:
        add("warning", "terminal_row_tradable", "last row on outDate has tradestatus=1")
    return issues


def has_hard_failures(issues: Iterable[QualityIssue]) -> bool:
    return any(issue.severity == "error" for issue in issues)


def _staging_paths(root: str | Path) -> dict[str, Path]:
    base = Path(root)
    return {
        "root": base,
        "symbols": base / "symbols",
        "checkpoint": base / "checkpoint.json",
        "summary": base / "summary.json",
        "basic_jsonl": base / "security_basic.jsonl",
        "daily_jsonl": base / "security_daily.jsonl",
        "basic_parquet": base / "security_basic.parquet",
        "daily_parquet": base / "security_daily.parquet",
        "manifest": base / "staging_manifest.json",
        "log": base / "backfill.log",
    }


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _atomic_write_json(path: Path, payload: Any, *, indent: int | None = None) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=indent, separators=None if indent else (",", ":"))
    _atomic_write_text(path, text)


def _symbol_file(root: Path, bs_code: str) -> Path:
    return _staging_paths(root)["symbols"] / f"{bs_code}.json"


def _utc_iso_now() -> str:
    # Audit timestamp only; business-day logic elsewhere uses cn_now/cn_today.
    return cn_now().isoformat(timespec="seconds")


def load_nonlisted_targets(
    db_path: str | Path,
    exchanges: Sequence[str] = TARGET_EXCHANGES,
) -> list[TargetSecurity]:
    """只读 ``stock_meta``：取 ``is_listed=false`` 且 exchange 在目标集合的证券。"""
    import duckdb

    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"formal duckdb not found: {path}")
    targets: list[TargetSecurity] = []
    conn = duckdb.connect(str(path), read_only=True)
    try:
        placeholders = ",".join("?" for _ in exchanges)
        rows = conn.execute(
            "SELECT stock_code, name, exchange, listing_date, is_st, is_suspended "
            "FROM stock_meta WHERE is_listed = false AND exchange IN (" + placeholders + ") "
            "ORDER BY exchange, stock_code",
            list(exchanges),
        ).fetchall()
    finally:
        conn.close()
    for code, name, exchange, listing_date, is_st, is_suspended in rows:
        targets.append(
            TargetSecurity(
                stock_code=str(code),
                name=str(name or ""),
                exchange=str(exchange),
                listing_date=listing_date.isoformat() if listing_date is not None else None,
                is_st=bool(is_st) if is_st is not None else None,
                is_suspended=bool(is_suspended) if is_suspended is not None else None,
                is_listed=False,
            )
        )
    return targets


def load_listed_targets(
    db_path: str | Path,
    exchanges: Sequence[str] = TARGET_EXCHANGES,
) -> list[TargetSecurity]:
    """只读 ``stock_meta``：取 ``is_listed=true`` 且 exchange 在目标集合的证券。

    默认 SSE/SZSE = 5,225 只（全市场上市 5,583 = 5,225 + BSE 358；BSE Baostock 无数据）。
    """
    import duckdb

    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(f"formal duckdb not found: {path}")
    targets: list[TargetSecurity] = []
    conn = duckdb.connect(str(path), read_only=True)
    try:
        placeholders = ",".join("?" for _ in exchanges)
        rows = conn.execute(
            "SELECT stock_code, name, exchange, listing_date, is_st, is_suspended "
            "FROM stock_meta WHERE is_listed = true AND exchange IN (" + placeholders + ") "
            "ORDER BY exchange, stock_code",
            list(exchanges),
        ).fetchall()
    finally:
        conn.close()
    for code, name, exchange, listing_date, is_st, is_suspended in rows:
        targets.append(
            TargetSecurity(
                stock_code=str(code),
                name=str(name or ""),
                exchange=str(exchange),
                listing_date=listing_date.isoformat() if listing_date is not None else None,
                is_st=bool(is_st) if is_st is not None else None,
                is_suspended=bool(is_suspended) if is_suspended is not None else None,
                is_listed=True,
            )
        )
    return targets


def load_checkpoint(root: str | Path) -> dict[str, Any]:
    path = _staging_paths(root)["checkpoint"]
    if not path.exists():
        return {
            "schema_version": STAGING_SCHEMA_VERSION,
            "source": SECURITY_HISTORY_SOURCE,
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
    """从 checkpoint 汇总当前统计；可在采集进行中/中断后随时调用。"""
    checkpoint = load_checkpoint(root)
    universe = str(checkpoint.get("universe") or "nonlisted")
    scope_note = str(checkpoint.get("scope_note") or SCOPE_NOTES.get(universe, NONLISTED_SCOPE_NOTE))
    entries: dict[str, dict[str, Any]] = checkpoint.get("symbols") or {}
    counts = Counter(str(e.get("status", "unknown")) for e in entries.values())
    completed = [e for e in entries.values() if e.get("status") == "completed"]
    failures = []
    for e in entries.values():
        if e.get("status") == "completed":
            continue
        failures.append(
            {
                "stock_code": e.get("stock_code"),
                "exchange": e.get("exchange"),
                "bs_code": e.get("bs_code"),
                "db_name": e.get("db_name"),
                "bs_name": e.get("bs_name"),
                "status": e.get("status"),
                "error": e.get("error"),
                "quality_issues": e.get("quality_issues") or [],
            }
        )
    failures.sort(key=lambda x: (str(x.get("exchange")), str(x.get("stock_code"))))
    target_count = int(checkpoint.get("target_count") or 0)
    terminal = counts.get("completed", 0) + counts.get("basic_missing", 0)
    stats = {
        "total_targets": target_count,
        "completed": counts.get("completed", 0),
        "basic_missing": counts.get("basic_missing", 0),
        "history_missing": counts.get("history_missing", 0),
        "quality_failed": counts.get("quality_failed", 0),
        "errors": counts.get("error", 0),
        "remaining": max(target_count - terminal, 0),
        "history_rows": sum(int(e.get("history_rows") or 0) for e in completed),
        "is_st_days": sum(int(e.get("is_st_days") or 0) for e in completed),
        "suspended_days": sum(int(e.get("suspended_days") or 0) for e in completed),
        "first_date": min((e["first_date"] for e in completed if e.get("first_date")), default=None),
        "last_date": max((e["last_date"] for e in completed if e.get("last_date")), default=None),
        "completed_codes": sorted(
            (e.get("stock_code") or "" for e in completed), key=lambda c: c
        ),
    }
    return {
        "schema_version": STAGING_SCHEMA_VERSION,
        "source": SECURITY_HISTORY_SOURCE,
        "universe": universe,
        "generated_at": _utc_iso_now(),
        "status": (
            "running_or_incomplete"
            if stats["remaining"]
            or stats["errors"]
            or stats["quality_failed"]
            or stats["history_missing"]
            else ("complete_with_known_gaps" if stats["basic_missing"] else "complete")
        ),
        "stats": stats,
        "failures": failures,
        "last_run": checkpoint.get("last_run"),
        "scope_note": scope_note,
    }


def _write_summary_and_checkpoint(
    root: Path, checkpoint: dict[str, Any], summary_extra: dict[str, Any] | None = None
) -> dict[str, Any]:
    paths = _staging_paths(root)
    _atomic_write_json(
        paths["checkpoint"],
        checkpoint,
        indent=1,
    )
    summary = build_summary(root)
    if summary_extra:
        summary.update(summary_extra)
    _atomic_write_json(paths["summary"], summary, indent=1)
    return summary


def _basic_section(target: TargetSecurity, info: BasicInfo, response_hash: str) -> dict[str, Any]:
    return {
        "fields": list(BAOSTOCK_BASIC_FIELDS),
        "raw_row": list(info.raw_row),
        "response_hash": response_hash,
        "bs_code": info.bs_code,
        "bs_name": info.bs_name,
        "ipo_date": info.ipo_date,
        "out_date": info.out_date,
        "security_type": info.security_type,
        "status": info.status,
        "name_match": names_match(target.name, info.bs_name),
    }


def _history_section(
    fields: Sequence[str],
    rows: Sequence[Sequence[str]],
    response_hash: str,
    parsed: Sequence[HistoryRow] | None,
) -> dict[str, Any]:
    section: dict[str, Any] = {
        "fields": list(fields),
        "rows": [list(row) for row in rows],
        "response_hash": response_hash,
        "row_count": len(rows),
        "first_date": rows[0][0] if rows else None,
        "last_date": rows[-1][0] if rows else None,
        "is_st_days": None,
        "suspended_days": None,
        "first_close": None,
        "last_close": None,
    }
    if parsed is not None:
        section["is_st_days"] = sum(1 for row in parsed if row.is_st == 1)
        section["suspended_days"] = sum(1 for row in parsed if row.tradestatus == 0)
        section["first_close"] = parsed[0].close if parsed else None
        section["last_close"] = parsed[-1].close if parsed else None
    return section


def run_backfill(
    targets: Sequence[TargetSecurity],
    staging_root: str | Path,
    *,
    scope: str = "nonlisted",
    client: SecuritySource | None = None,
    start_date: str = DEFAULT_START_DATE,
    end_date: str = DEFAULT_END_DATE,
    relogin_every: int = DEFAULT_RELOGIN_EVERY,
    request_interval: float = DEFAULT_REQUEST_INTERVAL,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    skip_completed: bool = True,
    limit: int | None = None,
    materialize_every: int = DEFAULT_MATERIALIZE_EVERY,
    materialize: bool = True,
    sleep_fn: Callable[[float], None] = time.sleep,
    log_fn: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """采集目标证券并持续落盘；可多次调用续跑。

    ``targets`` 由调用方从正式库/子集构造；``limit`` 限制本次新处理的数量
    （跳过已完成的不计入）。返回最新 summary（含 ``last_run``）。
    """
    root = Path(staging_root)
    paths = _staging_paths(root)
    paths["symbols"].mkdir(parents=True, exist_ok=True)
    if scope not in SCOPE_NOTES:
        raise ValueError(f"unknown scope: {scope!r}; expected one of {list(SCOPE_NOTES)}")
    source = client if client is not None else BaostockClient()
    log = log_fn or (lambda _message: None)
    checkpoint = load_checkpoint(root)
    entries: dict[str, dict[str, Any]] = checkpoint.setdefault("symbols", {})
    checkpoint["target_count"] = len(targets)
    checkpoint["source"] = SECURITY_HISTORY_SOURCE
    checkpoint["universe"] = scope
    checkpoint["scope_note"] = SCOPE_NOTES[scope]
    checkpoint["params"] = {
        "scope": scope,
        "start_date": start_date,
        "end_date": end_date,
        "relogin_every": relogin_every,
        "request_interval": request_interval,
        "max_attempts": max_attempts,
        "skip_completed": skip_completed,
        "limit": limit,
    }

    started_at = _utc_iso_now()
    t_run = time.perf_counter()
    processed = 0
    skipped = 0
    newly_completed = 0
    aborted: str | None = None
    stopped_by_limit = False
    since_login = 0
    imported_fields = BAOSTOCK_HISTORY_FIELDS

    def _login_or_raise() -> None:
        code, msg = source.login()
        if str(code) != "0":
            raise BackfillAborted(f"baostock login failed: error_code={code} error_msg={msg}")

    def _relogin() -> None:
        source.logout()
        _login_or_raise()

    def _call_with_retry(method: Callable[[], QueryResponse], label: str) -> QueryResponse | None:
        nonlocal since_login
        last_error = "unknown error"
        for attempt in range(1, max_attempts + 1):
            if request_interval > 0:
                sleep_fn(request_interval)
            response: QueryResponse | None = None
            try:
                response = method()
            except Exception as exc:  # noqa: BLE001 - 网络/库异常都记为可重试错误
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                if response.error_code == "0":
                    return response
                last_error = f"error_code={response.error_code} error_msg={response.error_msg}"
            log(f"RETRY {label} attempt={attempt}/{max_attempts} {last_error}")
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
            prior = entries.get(bs_code) or {}
            if skip_completed and prior.get("status") in SKIP_STATUSES:
                skipped += 1
                continue
            if since_login >= max(1, relogin_every):
                _relogin()
                since_login = 0
            since_login += 1
            t_symbol = time.perf_counter()
            fetched_at = _utc_iso_now()
            issues: list[QualityIssue] = []
            error: str | None = None
            basic_info: BasicInfo | None = None
            basic_resp: QueryResponse | None = None
            basic_section: dict[str, Any] | None = None
            hist_resp: QueryResponse | None = None
            hist_section: dict[str, Any] | None = None
            parsed_rows: list[HistoryRow] | None = None
            status = "error"

            basic_resp = _call_with_retry(
                lambda code=bs_code: source.query_stock_basic(code), f"{bs_code} basic"
            )
            if basic_resp is None:
                error = "basic query failed after retries"
            elif not basic_resp.rows:
                if basic_resp.ok:
                    status = "basic_missing"
                else:
                    error = (
                        f"basic query failed: error_code={basic_resp.error_code} "
                        f"error_msg={basic_resp.error_msg}"
                    )
            else:
                try:
                    basic_info = parse_basic_response(basic_resp)
                except ValueError as exc:
                    issues.append(QualityIssue("error", "parse_basic", str(exc)))
                    status = "quality_failed"
                else:
                    basic_section = _basic_section(
                        target, basic_info, hash_query_response(basic_resp)
                    )
                    basic_issues = validate_basic(target, basic_info)
                    issues.extend(basic_issues)
                    if has_hard_failures(basic_issues):
                        status = "quality_failed"
                    if not has_hard_failures(basic_issues):
                        hist_resp = _call_with_retry(
                            lambda code=bs_code: source.query_history(
                                code, imported_fields, start_date, end_date
                            ),
                            f"{bs_code} history",
                        )
                        if hist_resp is None:
                            error = "history query failed after retries"
                        elif not hist_resp.rows:
                            if hist_resp.ok:
                                status = "history_missing"
                            else:
                                error = (
                                    f"history query failed: error_code={hist_resp.error_code} "
                                    f"error_msg={hist_resp.error_msg}"
                                )
                        else:
                            hist_hash = hash_query_response(hist_resp)
                            try:
                                parsed_rows = parse_history_rows(hist_resp.fields, hist_resp.rows)
                            except ValueError as exc:
                                issues.append(QualityIssue("error", "parse_history", str(exc)))
                                hist_section = _history_section(
                                    hist_resp.fields, hist_resp.rows, hist_hash, None
                                )
                                status = "quality_failed"
                            else:
                                hist_section = _history_section(
                                    hist_resp.fields, hist_resp.rows, hist_hash, parsed_rows
                                )
                                hist_issues = validate_history(target, basic_info, parsed_rows)
                                issues.extend(hist_issues)
                                status = (
                                    "quality_failed"
                                    if has_hard_failures(hist_issues)
                                    else "completed"
                                )

            elapsed_s = round(time.perf_counter() - t_symbol, 3)
            record = {
                "schema_version": STAGING_SCHEMA_VERSION,
                "source": SECURITY_HISTORY_SOURCE,
                "status": status,
                "stock_code": target.stock_code,
                "exchange": target.exchange,
                "bs_code": bs_code,
                "db": {
                    "name": target.name,
                    "listing_date": target.listing_date,
                    "is_listed": target.is_listed,
                    "is_st": target.is_st,
                    "is_suspended": target.is_suspended,
                },
                "basic": basic_section,
                "history": hist_section,
                "quality_issues": [asdict(i) for i in issues],
                "error": error,
                "fetched_at": fetched_at,
                "elapsed_s": elapsed_s,
            }
            _atomic_write_json(_symbol_file(root, bs_code), record)
            entry = {
                "stock_code": target.stock_code,
                "exchange": target.exchange,
                "bs_code": bs_code,
                "db_name": target.name,
                "bs_name": basic_section["bs_name"] if basic_section else None,
                "ipo_date": basic_section["ipo_date"] if basic_section else None,
                "out_date": basic_section["out_date"] if basic_section else None,
                "bs_status": basic_section["status"] if basic_section else None,
                "name_match": basic_section["name_match"] if basic_section else None,
                "status": status,
                "history_rows": hist_section["row_count"] if hist_section else 0,
                "first_date": hist_section["first_date"] if hist_section else None,
                "last_date": hist_section["last_date"] if hist_section else None,
                "is_st_days": hist_section["is_st_days"] if hist_section else None,
                "suspended_days": hist_section["suspended_days"] if hist_section else None,
                "elapsed_s": elapsed_s,
                "error": error,
                "quality_issues": [asdict(i) for i in issues],
                "fetched_at": fetched_at,
            }
            entries[bs_code] = entry
            processed += 1
            if status == "completed":
                newly_completed += 1
            checkpoint["generated_at"] = _utc_iso_now()
            _write_summary_and_checkpoint(root, checkpoint)
            if status == "completed":
                log(
                    f"OK {bs_code} rows={entry['history_rows']} ST={entry['is_st_days']} "
                    f"susp={entry['suspended_days']} first={entry['first_date']} "
                    f"last={entry['last_date']} {elapsed_s:.2f}s"
                )
            else:
                log(f"{status.upper()} {bs_code} error={error} issues={len(issues)} {elapsed_s:.2f}s")
            if materialize and materialize_every > 0 and processed % materialize_every == 0:
                result = materialize_staging(root)
                log(f"MATERIALIZE completed={result['completed_symbols']} rows={result['daily_rows']}")
    except BackfillAborted as exc:
        aborted = str(exc)
        log(f"ABORTED {aborted}")

    elapsed_run = round(time.perf_counter() - t_run, 2)
    last_run = {
        "started_at": started_at,
        "finished_at": _utc_iso_now(),
        "elapsed_s": elapsed_run,
        "processed": processed,
        "skipped_completed": skipped,
        "newly_completed": newly_completed,
        "aborted": aborted,
        "stopped_by_limit": stopped_by_limit,
    }
    checkpoint["last_run"] = last_run
    checkpoint["generated_at"] = _utc_iso_now()
    _write_summary_and_checkpoint(root, checkpoint)
    materialized: dict[str, Any] | None = None
    if materialize:
        materialized = materialize_staging(root)
        summary = _write_summary_and_checkpoint(
            root,
            checkpoint,
            {"materialized": {
                "completed_symbols": materialized["completed_symbols"],
                "daily_rows": materialized["daily_rows"],
                "basic_rows": materialized["basic_rows"],
            }},
        )
        return summary
    return build_summary(root)


# ---------------------------------------------------------------------------
# staging 物化（JSONL + Parquet）
# ---------------------------------------------------------------------------


_BASIC_COLUMNS: tuple[tuple[str, str], ...] = (
    ("stock_code", "string"),
    ("exchange", "string"),
    ("bs_code", "string"),
    ("db_name", "string"),
    ("db_listing_date", "string"),
    ("db_is_st", "bool"),
    ("db_is_suspended", "bool"),
    ("db_is_listed", "bool"),
    ("bs_name", "string"),
    ("ipo_date", "string"),
    ("out_date", "string"),
    ("bs_type", "string"),
    ("bs_status", "string"),
    ("name_match", "bool"),
    ("basic_response_hash", "string"),
    ("history_response_hash", "string"),
    ("history_rows", "int"),
    ("first_date", "string"),
    ("last_date", "string"),
    ("is_st_days", "int"),
    ("suspended_days", "int"),
    ("quality_warning_count", "int"),
    ("fetched_at", "string"),
    ("elapsed_s", "float"),
    ("source", "string"),
)
_DAILY_COLUMNS: tuple[tuple[str, str], ...] = (
    ("stock_code", "string"),
    ("exchange", "string"),
    ("bs_code", "string"),
    ("date", "string"),
    ("open", "float"),
    ("high", "float"),
    ("low", "float"),
    ("close", "float"),
    ("preclose", "float"),
    ("volume", "float"),
    ("amount", "float"),
    ("adjustflag", "string"),
    ("turn", "float"),
    ("tradestatus", "int"),
    ("pct_chg", "float"),
    ("is_st", "int"),
    ("source", "string"),
)


def _pa_type(kind: str) -> Any:
    import pyarrow as pa

    return {
        "string": pa.string(),
        "float": pa.float64(),
        "int": pa.int64(),
        "bool": pa.bool_(),
    }[kind]


def _write_parquet_atomic(path: Path, columns: dict[str, list[Any]], spec: Sequence[tuple[str, str]]) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    arrays = [pa.array(columns[name], type=_pa_type(kind)) for name, kind in spec]
    table = pa.Table.from_arrays(arrays, names=[name for name, _ in spec])
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        pq.write_table(table, tmp)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _write_jsonl_atomic(path: Path, records: Iterable[dict[str, Any]]) -> int:
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    count = 0
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            for record in records:
                handle.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")))
                handle.write("\n")
                count += 1
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    return count


def _basic_row_from_record(record: dict[str, Any]) -> dict[str, Any]:
    basic = record["basic"]
    history = record["history"]
    issues = record.get("quality_issues") or []
    return {
        "stock_code": record["stock_code"],
        "exchange": record["exchange"],
        "bs_code": record["bs_code"],
        "db_name": record["db"]["name"],
        "db_listing_date": record["db"]["listing_date"],
        "db_is_st": record["db"]["is_st"],
        "db_is_suspended": record["db"]["is_suspended"],
        "db_is_listed": record["db"].get("is_listed", False),
        "bs_name": basic["bs_name"],
        "ipo_date": basic["ipo_date"],
        "out_date": basic["out_date"],
        "bs_type": basic["security_type"],
        "bs_status": basic["status"],
        "name_match": basic["name_match"],
        "basic_response_hash": basic["response_hash"],
        "history_response_hash": history["response_hash"],
        "history_rows": history["row_count"],
        "first_date": history["first_date"],
        "last_date": history["last_date"],
        "is_st_days": history["is_st_days"],
        "suspended_days": history["suspended_days"],
        "quality_warning_count": sum(1 for i in issues if i.get("severity") == "warning"),
        "fetched_at": record["fetched_at"],
        "elapsed_s": record["elapsed_s"],
        "source": record["source"],
    }


def _daily_rows_from_record(record: dict[str, Any]) -> list[dict[str, Any]]:
    history = record["history"]
    parsed = parse_history_rows(history["fields"], history["rows"])
    rows: list[dict[str, Any]] = []
    for row in parsed:
        rows.append(
            {
                "stock_code": record["stock_code"],
                "exchange": record["exchange"],
                "bs_code": record["bs_code"],
                "date": row.date,
                "open": row.open,
                "high": row.high,
                "low": row.low,
                "close": row.close,
                "preclose": row.preclose,
                "volume": row.volume,
                "amount": row.amount,
                "adjustflag": row.adjustflag,
                "turn": row.turn,
                "tradestatus": row.tradestatus,
                "pct_chg": row.pct_chg,
                "is_st": row.is_st,
                "source": record["source"],
            }
        )
    return rows


def materialize_staging(staging_root: str | Path) -> dict[str, Any]:
    """从已完成 symbol JSON 重建 JSONL + Parquet；原子替换，不破坏旧产物。

    daily 两路输出都采用**逐只流式**：JSONL 逐行写；Parquet 用 ``ParquetWriter``
    逐只写 row group，不在内存中保留全市场 1,000万+ 行。适用于上市股约 5,225 只、
    千万行级 staging；非上市 343 只同样走此路径。
    """
    root = Path(staging_root)
    paths = _staging_paths(root)
    paths["root"].mkdir(parents=True, exist_ok=True)
    checkpoint = load_checkpoint(root)
    entries: dict[str, dict[str, Any]] = checkpoint.get("symbols") or {}
    completed_codes = sorted(
        (code for code, entry in entries.items() if entry.get("status") == "completed"),
        key=lambda bs: (entries[bs].get("exchange") or "", entries[bs].get("stock_code") or ""),
    )
    basic_rows: list[dict[str, Any]] = []
    basic_columns: dict[str, list[Any]] = {name: [] for name, _ in _BASIC_COLUMNS}
    record_files: list[dict[str, Any]] = []
    for bs_code in completed_codes:
        symbol_path = _symbol_file(root, bs_code)
        record = json.loads(symbol_path.read_text(encoding="utf-8"))
        if record.get("status") != "completed":
            continue
        basic_row = _basic_row_from_record(record)
        basic_rows.append(basic_row)
        for name, _ in _BASIC_COLUMNS:
            basic_columns[name].append(basic_row.get(name))
        record_files.append(
            {
                "bs_code": bs_code,
                "rows": int((record.get("history") or {}).get("row_count") or 0),
                "source_path": symbol_path.name,
            }
        )
    # basic JSONL
    basic_jsonl_count = _write_jsonl_atomic(paths["basic_jsonl"], basic_rows)
    # basic Parquet
    _write_parquet_atomic(paths["basic_parquet"], basic_columns, _BASIC_COLUMNS)
    # daily：单遍流式写 JSONL（逐行）+ Parquet（逐只 row group），内存只保留单只。
    import pyarrow as pa
    import pyarrow.parquet as pq

    daily_schema = pa.schema([(name, _pa_type(kind)) for name, kind in _DAILY_COLUMNS])
    daily_jsonl_tmp = paths["daily_jsonl"].with_name(f"{paths['daily_jsonl'].name}.{os.getpid()}.tmp")
    daily_parquet_tmp = paths["daily_parquet"].with_name(
        f"{paths['daily_parquet'].name}.{os.getpid()}.tmp"
    )
    daily_count = 0
    writer: Any = None
    try:
        writer = pq.ParquetWriter(daily_parquet_tmp, daily_schema)
        with daily_jsonl_tmp.open("w", encoding="utf-8", newline="\n") as handle:
            for bs_code in completed_codes:
                record = json.loads(_symbol_file(root, bs_code).read_text(encoding="utf-8"))
                if record.get("status") != "completed":
                    continue
                daily_rows = _daily_rows_from_record(record)
                if daily_rows:
                    for daily_row in daily_rows:
                        handle.write(
                            json.dumps(daily_row, ensure_ascii=False, separators=(",", ":"))
                        )
                        handle.write("\n")
                    writer.write_table(pa.Table.from_pylist(daily_rows, schema=daily_schema))
                daily_count += len(daily_rows)
                del daily_rows
        writer.close()
        writer = None
        os.replace(daily_jsonl_tmp, paths["daily_jsonl"])
        os.replace(daily_parquet_tmp, paths["daily_parquet"])
    finally:
        if writer is not None:
            writer.close()
        for tmp_path in (daily_jsonl_tmp, daily_parquet_tmp):
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
    files = {}
    for key in ("basic_jsonl", "basic_parquet", "daily_jsonl", "daily_parquet"):
        file_path = paths[key]
        files[file_path.name] = {
            "bytes": file_path.stat().st_size if file_path.exists() else 0,
            "sha256": _sha256_file(file_path) if file_path.exists() else None,
        }
    manifest = {
        "schema_version": STAGING_SCHEMA_VERSION,
        "source": SECURITY_HISTORY_SOURCE,
        "generated_at": _utc_iso_now(),
        "completed_symbols": len(completed_codes),
        "basic_rows": basic_jsonl_count,
        "daily_rows": daily_count,
        "files": files,
        "symbol_records": record_files,
    }
    _atomic_write_json(paths["manifest"], manifest, indent=1)
    return {
        "schema_version": STAGING_SCHEMA_VERSION,
        "generated_at": manifest["generated_at"],
        "completed_symbols": len(completed_codes),
        "basic_rows": basic_jsonl_count,
        "daily_rows": daily_count,
        "files": files,
        "manifest_path": str(paths["manifest"]),
        "staging_dir": str(root),
    }


__all__ = [
    "BAOSTOCK_BASIC_FIELDS",
    "BAOSTOCK_HISTORY_FIELDS",
    "DEFAULT_END_DATE",
    "DEFAULT_MATERIALIZE_EVERY",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_REQUEST_TIMEOUT",
    "DEFAULT_RELOGIN_EVERY",
    "DEFAULT_REQUEST_INTERVAL",
    "DEFAULT_START_DATE",
    "LISTED_SCOPE_NOTE",
    "NONLISTED_SCOPE_NOTE",
    "SCOPE_NOTES",
    "SECURITY_HISTORY_SOURCE",
    "SKIP_STATUSES",
    "TARGET_EXCHANGES",
    "UNIVERSE_CHOICES",
    "BackfillAborted",
    "BaostockClient",
    "BasicInfo",
    "HistoryRow",
    "QualityIssue",
    "QueryResponse",
    "SecuritySource",
    "TargetSecurity",
    "build_summary",
    "hash_query_response",
    "has_hard_failures",
    "load_checkpoint",
    "load_listed_targets",
    "load_nonlisted_targets",
    "materialize_staging",
    "names_match",
    "parse_basic_response",
    "parse_history_rows",
    "run_backfill",
    "to_baostock_code",
    "validate_basic",
    "validate_history",
]
