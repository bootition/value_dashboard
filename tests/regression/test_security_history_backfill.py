"""Baostock 退市/非上市证券历史行情与身份回填：纯函数 + 可续跑采集 + staging。

背景（2026-12-17，reports/211 缺口 → task-10 侦察 → task-15 实现）
---------------------------------------------------------------
正式库 706 只 ``is_listed=false`` 证券仅 7 只有原始行情，``listing_date`` 缺 699 只，
``is_st``/``is_suspended`` 几乎全 NULL。侦察实测 Baostock 对 SH/SZ 343 只能给
``ipoDate/outDate/name/status`` + 原始日线（``adjustflag=3``，含 ``preclose`` /
``volume`` / ``tradestatus`` / ``isST``）。

本文件钉死采集器口径（全部用 FakeSource，**不联网、不读正式库**）：

1. 会话失效 ``error_code=10001001`` 必须重登重试，绝不能当 ``basic_missing``；
2. 约每 35 只重登 + 每次请求前 0.28s 限速（测试用 fake sleep 计数）；
3. ``error_code=0`` 且 0 行才记 ``basic_missing``；其它错误记 ``error`` 可续跑；
4. 逐只 checkpoint + 原子 symbol JSON（保留 raw rows/basic 与响应哈希）；
5. 已 completed/basic_missing 续跑跳过；error/quality_failed 续跑重试；
6. staging JSONL/Parquet 保留 preclose/volume/tradestatus/isST/ipo/out/name/status；
7. 硬校验：非正原始价、非单调日期、越界日期、身份冲突（DB 非上市 vs Baostock
   status=1）等不得进入 completed；``outDate`` 不等于结算价。
"""

from __future__ import annotations

import json
import socket
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import baostock.common.context as bs_context
import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.core.security_history import (
    BAOSTOCK_BASIC_FIELDS,
    BAOSTOCK_HISTORY_FIELDS,
    BaostockClient,
    QueryResponse,
    TargetSecurity,
    hash_query_response,
    load_listed_targets,
    load_nonlisted_targets,
    materialize_staging,
    names_match,
    parse_basic_response,
    parse_history_rows,
    run_backfill,
    to_baostock_code,
    validate_basic,
    validate_history,
)

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import backfill_security_history as script  # noqa: E402, I001


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _basic_response(
    code: str,
    name: str,
    ipo: str,
    out: str,
    *,
    status: str = "0",
    empty: bool = False,
    error: tuple[str, str] = ("0", "success"),
) -> QueryResponse:
    if error[0] != "0":
        return QueryResponse(BAOSTOCK_BASIC_FIELDS, (), error[0], error[1])
    rows = () if empty else ((code, name, ipo, out, "1", status),)
    return QueryResponse(BAOSTOCK_BASIC_FIELDS, rows, "0", "success")


def _raw_row(
    day: str,
    code: str,
    *,
    close: float = 10.0,
    preclose: float | None = 9.8,
    volume: str | None = "1000",
    tradestatus: str = "1",
    is_st: str = "0",
    adjustflag: str = "3",
) -> tuple[str, ...]:
    open_ = close - 0.1
    high = close + 0.1
    low = close - 0.2
    return (
        day,
        code,
        f"{open_:.2f}",
        f"{high:.2f}",
        f"{low:.2f}",
        f"{close:.2f}",
        "" if preclose is None else f"{preclose:.2f}",
        "" if volume is None else volume,
        "0.0" if volume == "0" or volume is None else "10000.0",
        adjustflag,
        "1.0",
        tradestatus,
        "1.0",
        is_st,
    )


def _history_response(rows: list[tuple[str, ...]]) -> QueryResponse:
    return QueryResponse(BAOSTOCK_HISTORY_FIELDS, tuple(rows), "0", "success")


def _target(
    stock_code: str,
    name: str,
    exchange: str,
    listing_date: str | None = None,
    *,
    is_listed: bool = False,
) -> TargetSecurity:
    return TargetSecurity(
        stock_code=stock_code,
        name=name,
        exchange=exchange,
        listing_date=listing_date,
        is_st=None,
        is_suspended=None,
        is_listed=is_listed,
    )


def _changyou() -> tuple[TargetSecurity, QueryResponse, QueryResponse]:
    """600087 退市长油：含 ST 日、普通停牌日、终止占位行（成交量空）。"""
    target = _target("600087", "*ST 长油", "SSE", "1997-06-12")
    basic = _basic_response("sh.600087", "退市长油", "1997-06-12", "2014-06-05")
    rows = [
        _raw_row("1997-06-12", "sh.600087", close=12.78, preclose=6.05, volume="20795076"),
        _raw_row("1997-06-13", "sh.600087", close=13.34, preclose=12.78, volume="11320000"),
        _raw_row("1997-06-16", "sh.600087", close=13.0, preclose=13.34, volume="0", tradestatus="0"),
        _raw_row(
            "2012-04-13", "sh.600087", close=1.92, preclose=1.95, volume="40866893", is_st="1"
        ),
        _raw_row(
            "2014-06-05",
            "sh.600087",
            close=0.83,
            preclose=0.83,
            volume=None,
            tradestatus="0",
        ),
    ]
    return target, basic, _history_response(rows)


def _jintian() -> tuple[TargetSecurity, QueryResponse, QueryResponse]:
    """000003 PT金田A：DB 名称带空格，Baostock 名称无空格（name_match 去空格）。"""
    target = _target("000003", "PT 金田A", "SZSE", None)
    basic = _basic_response("sz.000003", "PT金田A", "1991-07-03", "2002-06-14")
    rows = [
        _raw_row("1991-07-03", "sz.000003", close=7.3, preclose=7.2, volume="133500"),
        _raw_row(
            "2000-05-08",
            "sz.000003",
            close=6.82,
            preclose=6.82,
            volume="0",
            tradestatus="0",
        ),
        _raw_row(
            "2000-05-09", "sz.000003", close=6.48, preclose=6.82, volume="794900", is_st="1"
        ),
        _raw_row(
            "2002-06-14",
            "sz.000003",
            close=2.71,
            preclose=2.71,
            volume=None,
            tradestatus="0",
        ),
    ]
    return target, basic, _history_response(rows)


class FakeSource:
    """可脚本化 Fake Baostock：记录调用、注入错误/会话失效、模拟登录。"""

    def __init__(
        self,
        basic_by_code: dict[str, QueryResponse],
        history_by_code: dict[str, QueryResponse],
        *,
        error_plan: dict[tuple[str, str], list[str]] | None = None,
        expire_on_basic_calls: set[int] | None = None,
    ) -> None:
        self.basic_by_code = basic_by_code
        self.history_by_code = history_by_code
        self.error_plan = {k: list(v) for k, v in (error_plan or {}).items()}
        self.expire_on_basic_calls = set(expire_on_basic_calls or ())
        self.logged_in = False
        self.login_calls = 0
        self.logout_calls = 0
        self.basic_calls: list[str] = []
        self.history_calls: list[str] = []
        self.basic_attempts: Counter[str] = Counter()
        self.history_attempts: Counter[str] = Counter()
        self._basic_call_no = 0

    def login(self) -> tuple[str, str]:
        self.login_calls += 1
        self.logged_in = True
        return "0", "success"

    def logout(self) -> None:
        self.logout_calls += 1
        self.logged_in = False

    def _error(self, which: str, code: str) -> QueryResponse | None:
        plan = self.error_plan.get((which, code))
        if plan:
            err = plan.pop(0)
            return QueryResponse((), (), err, "injected error")
        return None

    def query_stock_basic(self, bs_code: str) -> QueryResponse:
        self.basic_calls.append(bs_code)
        self.basic_attempts[bs_code] += 1
        self._basic_call_no += 1
        if self._basic_call_no in self.expire_on_basic_calls:
            self.logged_in = False
            return QueryResponse((), (), "10001001", "用户未登录")
        if not self.logged_in:
            return QueryResponse((), (), "10001001", "用户未登录")
        injected = self._error("basic", bs_code)
        if injected is not None:
            return injected
        return self.basic_by_code.get(
            bs_code, QueryResponse(BAOSTOCK_BASIC_FIELDS, (), "0", "success")
        )

    def query_history(
        self, bs_code: str, fields: Any, start_date: str, end_date: str
    ) -> QueryResponse:
        self.history_calls.append(bs_code)
        self.history_attempts[bs_code] += 1
        if not self.logged_in:
            return QueryResponse((), (), "10001001", "用户未登录")
        injected = self._error("history", bs_code)
        if injected is not None:
            return injected
        return self.history_by_code.get(
            bs_code, QueryResponse(BAOSTOCK_HISTORY_FIELDS, (), "0", "success")
        )


def _two_sources() -> tuple[FakeSource, list[TargetSecurity]]:
    a_target, a_basic, a_hist = _changyou()
    b_target, b_basic, b_hist = _jintian()
    source = FakeSource(
        {"sh.600087": a_basic, "sz.000003": b_basic},
        {"sh.600087": a_hist, "sz.000003": b_hist},
    )
    return source, [a_target, b_target]


# ---------------------------------------------------------------------------
# Pure functions
# ---------------------------------------------------------------------------


def test_code_mapping_and_name_match() -> None:
    assert to_baostock_code("600087", "SSE") == "sh.600087"
    assert to_baostock_code("000003", "SZSE") == "sz.000003"
    assert to_baostock_code("430017", "BSE") is None
    assert to_baostock_code("900950", "UNKNOWN") is None
    assert names_match("PT 金田A", "PT金田A") is True
    assert names_match("*ST 长油", "退市长油") is False


def test_baostock_client_applies_socket_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """防阻塞 recv：login 成功后给 context.default_socket 设超时，并设默认 socket 超时。"""

    class DummySocket:
        def __init__(self) -> None:
            self.timeouts: list[float] = []

        def settimeout(self, seconds: float) -> None:
            self.timeouts.append(seconds)

    class FakeBS:
        def login(self) -> SimpleNamespace:
            return SimpleNamespace(error_code="0", error_msg="success")

    dummy = DummySocket()
    default_calls: list[float] = []
    monkeypatch.setattr(bs_context, "default_socket", dummy, raising=False)
    monkeypatch.setattr(socket, "setdefaulttimeout", default_calls.append)
    client = BaostockClient(request_timeout=12.5)
    client._bs = FakeBS()
    code, msg = client.login()
    assert code == "0" and msg == "success"
    assert dummy.timeouts == [12.5]
    assert default_calls == [12.5]

    # 关闭超时：不设默认超时、不触碰 socket
    dummy2 = DummySocket()
    monkeypatch.setattr(bs_context, "default_socket", dummy2, raising=False)
    disabled = BaostockClient(request_timeout=0)
    disabled._bs = FakeBS()
    disabled.login()
    assert dummy2.timeouts == []


def test_parse_basic_response_and_validation() -> None:
    target = _target("600087", "*ST 长油", "SSE", "1997-06-12")
    resp = _basic_response("sh.600087", "退市长油", "1997-06-12", "2014-06-05")
    info = parse_basic_response(resp)
    assert info.bs_name == "退市长油"
    assert info.ipo_date == "1997-06-12"
    assert info.out_date == "2014-06-05"
    assert info.status == "0"
    assert validate_basic(target, info) == []

    # 身份冲突：DB 认为非上市，但 Baostock 返回上市(status=1)，不可静默合并（可能代码复用）
    conflict = parse_basic_response(
        _basic_response("sh.600087", "退市长油", "1997-06-12", "", status="1")
    )
    codes = [i.code for i in validate_basic(target, conflict)]
    assert "identity_conflict" in codes

    # 日期不一致 / out 早于 ipo
    mismatch = parse_basic_response(
        _basic_response("sh.600087", "退市长油", "1997-06-13", "2014-06-05")
    )
    assert "listing_date_conflict" in [i.code for i in validate_basic(target, mismatch)]
    bad_dates = parse_basic_response(
        _basic_response("sh.600087", "退市长油", "1997-06-12", "1997-06-01")
    )
    assert "basic_out_before_ipo" in [i.code for i in validate_basic(target, bad_dates)]


def test_parse_and_validate_history_preserves_fields_and_catches_bad_prices() -> None:
    _, basic_resp, hist_resp = _changyou()
    info = parse_basic_response(basic_resp)
    target = _changyou()[0]
    rows = parse_history_rows(hist_resp.fields, hist_resp.rows)
    assert rows[0].preclose == 6.05
    assert rows[0].volume == 20795076.0
    assert rows[0].tradestatus == 1
    assert rows[0].is_st == 0
    assert rows[3].is_st == 1
    assert rows[-1].volume is None and rows[-1].tradestatus == 0
    assert validate_history(target, info, rows) == []

    # 非正原始价（不可交易价）：应当 error，不得进入 completed
    bad = list(hist_resp.rows)
    bad[1] = _raw_row("1997-06-13", "sh.600087", close=-1.0, preclose=12.78)
    bad_rows = parse_history_rows(hist_resp.fields, bad)
    issues = validate_history(target, info, bad_rows)
    assert any(i.severity == "error" and i.code == "nonpositive_price" for i in issues)

    # 越界日期
    late = list(hist_resp.rows) + [
        _raw_row("2014-06-06", "sh.600087", close=0.83, preclose=0.83, volume=None, tradestatus="0")
    ]
    late_issues = validate_history(target, info, parse_history_rows(hist_resp.fields, late))
    assert any(i.code == "after_delisting" and i.severity == "error" for i in late_issues)

    # 非法状态无法解析 → ValueError（采集中记 quality_failed，不写假值）
    broken = list(hist_resp.rows)
    broken[0] = _raw_row("1997-06-12", "sh.600087", is_st="X")
    with pytest.raises(ValueError, match="isST"):
        parse_history_rows(hist_resp.fields, broken)


# ---------------------------------------------------------------------------
# Full run + staging
# ---------------------------------------------------------------------------


def test_run_backfill_materializes_raw_rows_basic_and_checkpoint(tmp_path: Path) -> None:
    source, targets = _two_sources()
    staging = tmp_path / "staging"
    summary = run_backfill(
        targets,
        staging,
        client=source,
        request_interval=0,
        materialize_every=0,
    )
    stats = summary["stats"]
    assert stats["total_targets"] == 2
    assert stats["completed"] == 2
    assert stats["basic_missing"] == 0
    assert stats["history_rows"] == 9
    assert stats["is_st_days"] == 2
    assert stats["suspended_days"] == 4
    assert stats["first_date"] == "1991-07-03"
    assert stats["last_date"] == "2014-06-05"
    assert stats["remaining"] == 0
    assert summary["status"] == "complete"
    assert summary["failures"] == []
    assert summary["last_run"]["processed"] == 2

    # 逐只 symbol JSON：保留原始 rows/basic 与响应哈希
    symbols_dir = staging / "symbols"
    rec = json.loads((symbols_dir / "sh.600087.json").read_text(encoding="utf-8"))
    assert rec["status"] == "completed"
    assert rec["basic"]["raw_row"] == list(_changyou()[1].rows[0])
    assert rec["history"]["fields"] == list(BAOSTOCK_HISTORY_FIELDS)
    assert len(rec["history"]["rows"]) == 5
    assert rec["history"]["rows"][-1][7] == ""  # 末行原始 volume 为空，未伪造
    assert rec["history"]["response_hash"] == hash_query_response(_changyou()[2])
    assert rec["basic"]["response_hash"] == hash_query_response(_changyou()[1])
    assert rec["basic"]["bs_name"] == "退市长油"
    assert rec["basic"]["name_match"] is False
    rec_b = json.loads((symbols_dir / "sz.000003.json").read_text(encoding="utf-8"))
    assert rec_b["basic"]["name_match"] is True
    assert rec_b["basic"]["ipo_date"] == "1991-07-03"
    assert rec_b["basic"]["out_date"] == "2002-06-14"

    checkpoint = json.loads((staging / "checkpoint.json").read_text(encoding="utf-8"))
    assert set(checkpoint["symbols"]) == {"sh.600087", "sz.000003"}
    assert checkpoint["last_run"]["newly_completed"] == 2

    # JSONL：逐行可读，字段/类型保留
    basic_lines = [
        json.loads(line)
        for line in (staging / "security_basic.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(basic_lines) == 2
    basic_by_code = {row["stock_code"]: row for row in basic_lines}
    assert basic_by_code["600087"]["bs_name"] == "退市长油"
    assert basic_by_code["600087"]["ipo_date"] == "1997-06-12"
    assert basic_by_code["600087"]["out_date"] == "2014-06-05"
    assert basic_by_code["600087"]["bs_status"] == "0"
    assert basic_by_code["600087"]["name_match"] is False

    daily_lines = [
        json.loads(line)
        for line in (staging / "security_daily.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(daily_lines) == 9
    daily_by_key = {(row["stock_code"], row["date"]): row for row in daily_lines}
    st_row = daily_by_key[("600087", "2012-04-13")]
    assert st_row["is_st"] == 1 and st_row["tradestatus"] == 1
    assert st_row["preclose"] == 1.95 and st_row["volume"] == 40866893.0
    term_row = daily_by_key[("600087", "2014-06-05")]
    assert term_row["close"] == 0.83 and term_row["tradestatus"] == 0
    assert term_row["volume"] is None and term_row["preclose"] == 0.83
    susp_row = daily_by_key[("600087", "1997-06-16")]
    assert susp_row["tradestatus"] == 0 and susp_row["volume"] == 0.0
    assert all(row["adjustflag"] == "3" for row in daily_lines)

    # Parquet：列名/类型/行数
    daily_table = pq.read_table(staging / "security_daily.parquet")
    assert daily_table.num_rows == 9
    assert {"preclose", "volume", "tradestatus", "is_st", "pct_chg", "turn"} <= set(
        daily_table.column_names
    )
    assert daily_table.schema.field("tradestatus").type == pa.int64()
    assert daily_table.schema.field("is_st").type == pa.int64()
    assert daily_table.schema.field("volume").type == pa.float64()
    basic_table = pq.read_table(staging / "security_basic.parquet")
    assert basic_table.num_rows == 2
    assert {"ipo_date", "out_date", "bs_name", "bs_status", "history_rows"} <= set(
        basic_table.column_names
    )
    manifest = json.loads((staging / "staging_manifest.json").read_text(encoding="utf-8"))
    assert manifest["completed_symbols"] == 2
    assert manifest["basic_rows"] == 2
    assert manifest["daily_rows"] == 9
    for file_name in ("security_basic.jsonl", "security_daily.parquet"):
        assert manifest["files"][file_name]["sha256"]
        assert manifest["files"][file_name]["bytes"] > 0


def test_expired_session_is_recovered_not_treated_as_missing(tmp_path: Path) -> None:
    a_target, a_basic, a_hist = _changyou()
    b_target, b_basic, b_hist = _jintian()
    c_target = _target("600849", "上药转换", "SSE", None)
    c_basic = _basic_response("sh.600849", "上药转换", "1994-03-24", "2010-03-05")
    c_hist = _history_response(
        [
            _raw_row("1994-03-24", "sh.600849", close=18.49, preclose=18.0, volume="1000"),
            _raw_row(
                "2010-03-05",
                "sh.600849",
                close=14.73,
                preclose=14.73,
                volume=None,
                tradestatus="0",
            ),
        ]
    )
    source = FakeSource(
        {"sh.600087": a_basic, "sz.000003": b_basic, "sh.600849": c_basic},
        {"sh.600087": a_hist, "sz.000003": b_hist, "sh.600849": c_hist},
        expire_on_basic_calls={2},  # 第 2 只 basic 第一次调用：会话失效
    )
    summary = run_backfill(
        [a_target, b_target, c_target],
        tmp_path / "staging",
        client=source,
        request_interval=0,
        materialize_every=0,
    )
    stats = summary["stats"]
    assert stats["completed"] == 3
    assert stats["basic_missing"] == 0
    assert stats["errors"] == 0
    assert source.basic_attempts["sz.000003"] == 2  # 第一次 10001001 → 重登重试成功
    assert source.login_calls == 2  # 初始登录 + 失效重登
    assert source.logout_calls == 1
    # 只有 recover 后的记录进入 staging，空响应不被误记为“无数据”
    rec = json.loads(
        (tmp_path / "staging" / "symbols" / "sz.000003.json").read_text(encoding="utf-8")
    )
    assert rec["status"] == "completed"
    assert rec["error"] is None


def test_relogin_every_and_rate_limit(tmp_path: Path) -> None:
    targets = [
        _target(f"60000{i}", f"T{i}", "SSE", None) for i in range(5)
    ]
    basics = {
        f"sh.60000{i}": _basic_response(
            f"sh.60000{i}", f"T{i}", "2000-01-01", "2020-01-01"
        )
        for i in range(5)
    }
    histories = {
        f"sh.60000{i}": _history_response(
            [
                _raw_row("2000-01-01", f"sh.60000{i}", close=10.0, preclose=9.8, volume="1000"),
                _raw_row(
                    "2020-01-01",
                    f"sh.60000{i}",
                    close=10.0,
                    preclose=10.0,
                    volume=None,
                    tradestatus="0",
                ),
            ]
        )
        for i in range(5)
    }
    source = FakeSource(basics, histories)
    sleeps: list[float] = []
    summary = run_backfill(
        targets,
        tmp_path / "staging",
        client=source,
        relogin_every=2,
        request_interval=0.28,
        sleep_fn=sleeps.append,
        materialize_every=0,
    )
    assert summary["stats"]["completed"] == 5
    # 每只 2 次请求（basic+history），每次请求前 sleep 0.28
    assert len(sleeps) == 10
    assert set(sleeps) == {0.28}
    # 初始登录 1 次；第 3、5 只前各重登 1 次 → login 3 / logout 2
    assert source.login_calls == 3
    assert source.logout_calls == 2


def test_resume_skips_completed_and_processes_remaining(tmp_path: Path) -> None:
    source1, targets = _two_sources()
    staging = tmp_path / "staging"
    first = run_backfill(
        targets,
        staging,
        client=source1,
        limit=1,
        request_interval=0,
        materialize_every=0,
    )
    assert first["stats"]["completed"] == 1
    assert first["stats"]["remaining"] == 1
    assert first["last_run"]["processed"] == 1
    assert first["last_run"]["stopped_by_limit"] is True
    assert first["status"] == "running_or_incomplete"
    assert source1.basic_calls == ["sh.600087"]

    source2, _ = _two_sources()
    second = run_backfill(
        targets,
        staging,
        client=source2,
        request_interval=0,
        materialize_every=0,
    )
    assert second["stats"]["completed"] == 2
    assert second["stats"]["remaining"] == 0
    assert second["last_run"]["skipped_completed"] == 1
    assert second["last_run"]["processed"] == 1
    assert source2.basic_calls == ["sz.000003"]  # 已完成的不再请求
    assert second["status"] == "complete"
    # 续跑后 staging 两张表包含两只
    manifest = json.loads((staging / "staging_manifest.json").read_text(encoding="utf-8"))
    assert manifest["completed_symbols"] == 2
    assert manifest["daily_rows"] == 9


def test_basic_missing_is_terminal_and_not_materialized(tmp_path: Path) -> None:
    a_target, a_basic, a_hist = _changyou()
    missing_target = _target("601313", "江南嘉捷", "SSE", None)
    source = FakeSource(
        {
            "sh.600087": a_basic,
            "sh.601313": _basic_response(
                "sh.601313", "", "", "", empty=True
            ),
        },
        {"sh.600087": a_hist},
    )
    summary = run_backfill(
        [a_target, missing_target],
        tmp_path / "staging",
        client=source,
        request_interval=0,
        materialize_every=0,
    )
    stats = summary["stats"]
    assert stats["completed"] == 1
    assert stats["basic_missing"] == 1
    assert stats["errors"] == 0
    assert stats["remaining"] == 0
    assert summary["status"] == "complete_with_known_gaps"
    failure = summary["failures"][0]
    assert failure["stock_code"] == "601313"
    assert failure["status"] == "basic_missing"
    assert failure["error"] is None
    assert source.basic_attempts["sh.601313"] == 1  # error_code=0 的空响应不重试/不续跑
    assert "sh.601313" not in source.history_calls
    manifest = json.loads((tmp_path / "staging" / "staging_manifest.json").read_text(encoding="utf-8"))
    assert manifest["completed_symbols"] == 1
    assert manifest["daily_rows"] == 5
    # 续跑时 basic_missing 也被跳过
    source2 = FakeSource({"sh.600087": a_basic}, {"sh.600087": a_hist})
    again = run_backfill(
        [a_target, missing_target],
        tmp_path / "staging",
        client=source2,
        request_interval=0,
        materialize_every=0,
    )
    assert source2.basic_calls == []
    assert again["last_run"]["skipped_completed"] == 2


def test_persistent_error_is_retryable_and_does_not_count_as_missing(tmp_path: Path) -> None:
    a_target, a_basic, a_hist = _changyou()
    staging = tmp_path / "staging"
    persistent = FakeSource(
        {"sh.600087": a_basic},
        {"sh.600087": a_hist},
        error_plan={("basic", "sh.600087"): ["999999"] * 10},
    )
    failed = run_backfill(
        [a_target],
        staging,
        client=persistent,
        max_attempts=2,
        request_interval=0,
        materialize_every=0,
    )
    stats = failed["stats"]
    assert stats["errors"] == 1
    assert stats["basic_missing"] == 0
    assert stats["completed"] == 0
    assert stats["remaining"] == 1
    assert failed["status"] == "running_or_incomplete"
    assert failed["failures"][0]["status"] == "error"
    assert failed["failures"][0]["error"] is not None
    assert persistent.basic_attempts["sh.600087"] == 2  # max_attempts=2
    assert persistent.login_calls == 2  # 初始 + 第 1 次失败后重登
    assert persistent.logout_calls == 1
    # 失败记录保留在 symbol JSON 但不进入 staging 表
    assert pq.read_table(staging / "security_daily.parquet").num_rows == 0
    rec = json.loads((staging / "symbols" / "sh.600087.json").read_text(encoding="utf-8"))
    assert rec["status"] == "error"
    assert rec["history"] is None

    # 续跑：error 状态不是终态，会重新抓取并完成
    recovered = FakeSource({"sh.600087": a_basic}, {"sh.600087": a_hist})
    second = run_backfill(
        [a_target], staging, client=recovered, request_interval=0, materialize_every=0
    )
    assert second["stats"]["completed"] == 1
    assert second["stats"]["errors"] == 0
    assert second["stats"]["remaining"] == 0


def test_quality_failures_never_enter_completed_or_staging(tmp_path: Path) -> None:
    target = _target("600087", "*ST 长油", "SSE", "1997-06-12")
    basic = _basic_response("sh.600087", "退市长油", "1997-06-12", "2014-06-05")
    bad_hist = _history_response(
        [
            _raw_row("1997-06-12", "sh.600087", close=-1.0, preclose=6.05, volume="1000"),
            _raw_row(
                "2014-06-05",
                "sh.600087",
                close=0.83,
                preclose=0.83,
                volume=None,
                tradestatus="0",
            ),
        ]
    )
    source = FakeSource({"sh.600087": basic}, {"sh.600087": bad_hist})
    staging = tmp_path / "staging"
    summary = run_backfill(
        [target], staging, client=source, request_interval=0, materialize_every=0
    )
    stats = summary["stats"]
    assert stats["completed"] == 0
    assert stats["quality_failed"] == 1
    assert stats["remaining"] == 1
    assert summary["status"] == "running_or_incomplete"
    failure = summary["failures"][0]
    assert failure["status"] == "quality_failed"
    assert any(i["code"] == "nonpositive_price" for i in failure["quality_issues"])
    assert pq.read_table(staging / "security_daily.parquet").num_rows == 0
    rec = json.loads((staging / "symbols" / "sh.600087.json").read_text(encoding="utf-8"))
    assert rec["status"] == "quality_failed"
    assert rec["history"]["row_count"] == 2  # 原始数据保留供审计，未伪造清洗

    # 身份冲突（DB 非上市 vs Baostock status=1）不能进 completed，也不请求 history
    conflict_target = _target("600002", "齐鲁石化", "SSE", "1998-04-08")
    # 这里 Baostock 实际 status=0；用 status=1 模拟代码被复用，outDate 仍存在
    conflict_basic = _basic_response(
        "sh.600002", "齐鲁石化", "1998-04-08", "2014-06-05", status="1"
    )
    source2 = FakeSource({"sh.600002": conflict_basic}, {})
    staging2 = tmp_path / "staging2"
    summary2 = run_backfill(
        [conflict_target], staging2, client=source2, request_interval=0, materialize_every=0
    )
    assert summary2["stats"]["quality_failed"] == 1
    assert source2.history_calls == []
    assert "identity_conflict" in [
        i["code"] for i in summary2["failures"][0]["quality_issues"]
    ]


def test_materialize_only_rebuilds_tables_without_network(tmp_path: Path) -> None:
    source, targets = _two_sources()
    staging = tmp_path / "staging"
    run_backfill(
        targets, staging, client=source, request_interval=0, materialize_every=0
    )
    # 删除汇总产物，只留 checkpoint/symbols，确认 materialize-only 能重建
    for name in (
        "security_basic.jsonl",
        "security_daily.jsonl",
        "security_basic.parquet",
        "security_daily.parquet",
        "staging_manifest.json",
    ):
        (staging / name).unlink()
    result = materialize_staging(staging)
    assert result["completed_symbols"] == 2
    assert result["daily_rows"] == 9
    assert pq.read_table(staging / "security_daily.parquet").num_rows == 9


# ---------------------------------------------------------------------------
# Listed universe（全市场历史 isST/tradestatus/原始价）
# ---------------------------------------------------------------------------


def _listed_sources() -> tuple[FakeSource, list[TargetSecurity]]:
    maotai = _target("600519", "贵州茅台", "SSE", "2001-08-27", is_listed=True)
    pingan = _target("000001", "平安银行", "SZSE", "1991-04-03", is_listed=True)
    maotai_basic = _basic_response("sh.600519", "贵州茅台", "2001-08-27", "", status="1")
    pingan_basic = _basic_response("sz.000001", "平安银行", "1991-04-03", "", status="1")
    maotai_hist = _history_response(
        [
            _raw_row("2001-08-27", "sh.600519", close=35.0, preclose=31.39, volume="1000"),
            _raw_row(
                "2026-12-10",
                "sh.600519",
                close=1450.0,
                preclose=1440.0,
                volume="0",
                tradestatus="0",
            ),
            _raw_row("2026-12-11", "sh.600519", close=1455.0, preclose=1450.0, volume="1000"),
        ]
    )
    pingan_hist = _history_response(
        [
            _raw_row("1991-04-03", "sz.000001", close=10.0, preclose=9.8, volume="1000"),
            _raw_row("2026-12-11", "sz.000001", close=11.0, preclose=10.9, volume="1000"),
        ]
    )
    source = FakeSource(
        {"sh.600519": maotai_basic, "sz.000001": pingan_basic},
        {"sh.600519": maotai_hist, "sz.000001": pingan_hist},
    )
    return source, [maotai, pingan]


def test_listed_run_uses_listed_scope_and_preserves_status(tmp_path: Path) -> None:
    source, targets = _listed_sources()
    staging = tmp_path / "listed"
    summary = run_backfill(
        targets,
        staging,
        scope="listed",
        client=source,
        request_interval=0,
        materialize_every=0,
    )
    stats = summary["stats"]
    assert summary["universe"] == "listed"
    assert "上市" in summary["scope_note"] and "BSE" in summary["scope_note"]
    assert stats["total_targets"] == 2
    assert stats["completed"] == 2
    assert stats["history_rows"] == 5
    assert stats["is_st_days"] == 0
    assert stats["suspended_days"] == 1
    assert summary["status"] == "complete"

    rec = json.loads((staging / "symbols" / "sh.600519.json").read_text(encoding="utf-8"))
    assert rec["db"]["is_listed"] is True
    assert rec["basic"]["status"] == "1"
    assert rec["basic"]["out_date"] is None
    assert rec["basic"]["ipo_date"] == "2001-08-27"
    assert rec["history"]["rows"][1][11] == "0"  # 原始 tradestatus=0 停牌行保留
    assert rec["history"]["rows"][1][7] == "0"

    basic_lines = [
        json.loads(line)
        for line in (staging / "security_basic.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert {row["stock_code"] for row in basic_lines} == {"600519", "000001"}
    assert all(row["db_is_listed"] is True for row in basic_lines)
    assert all(row["bs_status"] == "1" and row["out_date"] is None for row in basic_lines)
    basic_table = pq.read_table(staging / "security_basic.parquet")
    assert "db_is_listed" in basic_table.column_names
    assert all(basic_table.column("db_is_listed").to_pylist())
    daily_lines = [
        json.loads(line)
        for line in (staging / "security_daily.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(daily_lines) == 5
    susp = next(r for r in daily_lines if r["date"] == "2026-12-10")
    assert susp["tradestatus"] == 0 and susp["volume"] == 0.0 and susp["is_st"] == 0
    assert pq.read_table(staging / "security_daily.parquet").num_rows == 5


def test_listed_identity_conflicts_are_quality_failed(tmp_path: Path) -> None:
    # DB 标 is_listed=true，但 Baostock status=0（已退市/终止）→ 不得当上市股静默合并
    target = _target("600002", "齐鲁石化", "SSE", "1998-04-08", is_listed=True)
    conflict = _basic_response("sh.600002", "齐鲁石化", "1998-04-08", "2006-04-24", status="0")
    source = FakeSource({"sh.600002": conflict}, {})
    summary = run_backfill(
        [target],
        tmp_path / "listed",
        scope="listed",
        client=source,
        request_interval=0,
        materialize_every=0,
    )
    assert summary["stats"]["quality_failed"] == 1
    assert summary["stats"]["completed"] == 0
    assert source.history_calls == []
    assert "identity_conflict" in [
        i["code"] for i in summary["failures"][0]["quality_issues"]
    ]

    # status=1 却带 outDate：源自相矛盾 → identity_conflict
    ok_target = _target("600519", "贵州茅台", "SSE", "2001-08-27", is_listed=True)
    weird = parse_basic_response(
        _basic_response("sh.600519", "贵州茅台", "2001-08-27", "2026-12-11", status="1")
    )
    issues = validate_basic(ok_target, weird)
    assert any(i.code == "identity_conflict" for i in issues)

    # 上市股：status=1 + outDate 空 → 通过
    good = parse_basic_response(
        _basic_response("sh.600519", "贵州茅台", "2001-08-27", "", status="1")
    )
    assert validate_basic(ok_target, good) == []


# ---------------------------------------------------------------------------
# Formal DB is read-only target loading + CLI
# ---------------------------------------------------------------------------


def _make_universe_db(path: Path, rows: list[tuple[Any, ...]]) -> None:
    conn = duckdb.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE stock_meta (stock_code VARCHAR, name VARCHAR, exchange VARCHAR, "
            "listing_date DATE, is_listed BOOLEAN, is_st BOOLEAN, is_suspended BOOLEAN)"
        )
        conn.executemany("INSERT INTO stock_meta VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    finally:
        conn.close()


def test_load_targets_only_reads_nonlisted_sh_sz(tmp_path: Path) -> None:
    db = tmp_path / "universe.duckdb"
    _make_universe_db(
        db,
        [
            ("600087", "*ST 长油", "SSE", None, False, None, None),
            ("000003", "PT 金田A", "SZSE", None, False, None, None),
            ("920305", "云创退", "BSE", None, False, None, None),
            ("600519", "贵州茅台", "SSE", "2001-08-27", True, False, False),
        ],
    )
    targets = load_nonlisted_targets(db)
    assert [(t.stock_code, t.exchange, t.listing_date) for t in targets] == [
        ("600087", "SSE", None),
        ("000003", "SZSE", None),
    ]
    assert targets[0].bs_code == "sh.600087"
    assert targets[1].bs_code == "sz.000003"


def test_load_listed_targets_only_reads_listed_sh_sz(tmp_path: Path) -> None:
    db = tmp_path / "universe.duckdb"
    _make_universe_db(
        db,
        [
            ("600519", "贵州茅台", "SSE", "2001-08-27", True, False, False),
            ("000001", "平安银行", "SZSE", "1991-04-03", True, False, False),
            ("920000", "安徽凤凰", "BSE", "2020-12-23", True, False, False),
            ("600087", "*ST 长油", "SSE", None, False, None, None),
        ],
    )
    targets = load_listed_targets(db)
    assert [(t.stock_code, t.exchange, t.is_listed) for t in targets] == [
        ("600519", "SSE", True),
        ("000001", "SZSE", True),
    ]
    assert targets[0].bs_code == "sh.600519"
    assert targets[0].listing_date == "2001-08-27"


def test_cli_dry_run_and_unknown_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    db = tmp_path / "universe.duckdb"
    _make_universe_db(
        db,
        [
            ("600087", "*ST 长油", "SSE", None, False, None, None),
            ("000003", "PT 金田A", "SZSE", None, False, None, None),
            ("920305", "云创退", "BSE", None, False, None, None),
        ],
    )
    staging = tmp_path / "staging"
    rc = script.main(
        [
            "--db-path",
            str(db),
            "--staging-dir",
            str(staging),
            "--dry-run",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["nonlisted_sh_sz_total"] == 2
    assert payload["selected"] == 2
    assert payload["requested_codes"] == ["000003", "600087"]
    assert staging.exists() is False  # dry-run 不写 staging

    rc = script.main(
        [
            "--db-path",
            str(db),
            "--staging-dir",
            str(staging),
            "--codes",
            "600087,920305",
            "--dry-run",
        ]
    )
    assert rc == 2
    captured = capsys.readouterr()
    assert "920305" in captured.err
    assert "not in SH/SZ non-listed target set" in captured.err


def test_cli_listed_universe_dry_run_and_unknown(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "universe.duckdb"
    _make_universe_db(
        db,
        [
            ("600519", "贵州茅台", "SSE", "2001-08-27", True, False, False),
            ("000001", "平安银行", "SZSE", "1991-04-03", True, False, False),
            ("920000", "安徽凤凰", "BSE", "2020-12-23", True, False, False),
            ("600087", "*ST 长油", "SSE", None, False, None, None),
        ],
    )
    staging = tmp_path / "listed"
    rc = script.main(
        [
            "--db-path",
            str(db),
            "--staging-dir",
            str(staging),
            "--universe",
            "listed",
            "--dry-run",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["universe"] == "listed"
    assert payload["listed_sh_sz_total"] == 2
    assert payload["bse_listed_out_of_scope"] == 358
    assert payload["selected"] == 2
    assert payload["requested_codes"] == ["000001", "600519"]
    assert staging.exists() is False

    rc = script.main(
        [
            "--db-path",
            str(db),
            "--staging-dir",
            str(staging),
            "--universe",
            "listed",
            "--codes",
            "600519,920000",
            "--dry-run",
        ]
    )
    assert rc == 2
    captured = capsys.readouterr()
    assert "920000" in captured.err
    assert "SH/SZ listed target set" in captured.err


def test_cli_status_and_materialize_only_without_db(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    staging = tmp_path / "staging"
    rc = script.main(["--status", "--staging-dir", str(staging)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["stats"]["completed"] == 0
    assert payload["stats"]["total_targets"] == 0

    rc = script.main(["--materialize-only", "--staging-dir", str(staging)])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["completed_symbols"] == 0
    assert (staging / "security_daily.parquet").exists()
