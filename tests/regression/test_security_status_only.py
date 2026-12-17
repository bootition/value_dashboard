"""最小字段 ST/停牌采集器 + 官方生命周期 staging：离线回归（不联网、不读正式库）。

对应 task-36 实测 → task-40 实现：
1. 4 字段 `date,code,tradestatus,isST` 解析/校验；非法值/乱序/越界拒绝；
2. 单 worker 采集：每 35 只重登、0.28s 限速、`10001001` 自愈；
3. 逐只 checkpoint/resume：completed 跳过不覆盖、error/empty 重试；
4. per-code parquet 字段与值；summary rows/st/halt/date range；
5. 与 Alpha 11.7M 价表左连接：known 行 source=baostock_status_only；未覆盖行
   status_known=false / tradestatus=NULL / is_st=NULL / source=NULL；
6. 官方交易所生命周期 369 匹配 → `security_lifecycle`/`security_terminal_status` staging；
   settlement 保留 missing、不伪造；6 异常只标记不猜。
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.core.security_history import QueryResponse

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))

import collect_security_status_only as status_script  # noqa: E402, I001
import prepare_exchange_lifecycle_staging as lifecycle_script  # noqa: E402, I001

STATUS_FIELDS = status_script.STATUS_FIELDS


def _row(day: str, code: str, tradestatus: str = "1", is_st: str = "0") -> tuple[str, ...]:
    return (day, code, tradestatus, is_st)


def _resp(bs_code: str, rows: list[tuple[str, ...]], fields: Any = STATUS_FIELDS) -> QueryResponse:
    return QueryResponse(tuple(fields), tuple(rows), "0", "success")


def _target(code: str = "600519", exchange: str = "SSE", name: str = "贵州茅台") -> Any:
    return status_script.StatusTarget(stock_code=code, exchange=exchange, name=name, is_listed=True)


class FakeStatusSource:
    """Fake Baostock：仅 login/logout/query_history；可注入错误/会话失效。"""

    def __init__(
        self,
        data: dict[str, QueryResponse],
        *,
        error_plan: dict[str, list[str]] | None = None,
        expire_on_calls: set[int] | None = None,
    ) -> None:
        self.data = data
        self.error_plan = {k: list(v) for k, v in (error_plan or {}).items()}
        self.expire_on_calls = set(expire_on_calls or ())
        self.logged_in = False
        self.login_calls = 0
        self.logout_calls = 0
        self.calls: list[str] = []
        self.attempts: Counter[str] = Counter()
        self.call_no = 0

    def login(self) -> tuple[str, str]:
        self.login_calls += 1
        self.logged_in = True
        return "0", "success"

    def logout(self) -> None:
        self.logout_calls += 1
        self.logged_in = False

    def query_history(
        self, bs_code: str, fields: Any, start_date: str, end_date: str
    ) -> QueryResponse:
        self.calls.append(bs_code)
        self.attempts[bs_code] += 1
        self.call_no += 1
        if self.call_no in self.expire_on_calls:
            self.logged_in = False
            return QueryResponse((), (), "10001001", "用户未登录")
        if not self.logged_in:
            return QueryResponse((), (), "10001001", "用户未登录")
        plan = self.error_plan.get(bs_code)
        if plan:
            err = plan.pop(0)
            return QueryResponse((), (), err, "injected error")
        return self.data.get(bs_code, QueryResponse(tuple(fields), (), "0", "success"))


def _sample_data() -> dict[str, QueryResponse]:
    return {
        "sh.600519": _resp(
            "sh.600519",
            [
                _row("2015-01-05", "sh.600519", "1", "0"),
                _row("2015-01-06", "sh.600519", "0", "0"),  # 停牌日
                _row("2015-01-07", "sh.600519", "1", "0"),
            ],
        ),
        "sz.000001": _resp(
            "sz.000001",
            [
                _row("2015-01-05", "sz.000001", "1", "0"),
                _row("2015-01-06", "sz.000001", "1", "1"),  # ST 日
                _row("2015-01-07", "sz.000001", "1", "0"),
                _row("2015-01-08", "sz.000001", "1", "0"),
            ],
        ),
        "sh.600000": _resp(
            "sh.600000",
            [
                _row("2015-01-05", "sh.600000", "1", "0"),
                _row("2015-01-06", "sh.600000", "1", "0"),
            ],
        ),
        "sh.600001": _resp("sh.600001", [_row("2015-01-05", "sh.600001", "1", "0")]),
        "sh.600002": _resp("sh.600002", [_row("2015-01-05", "sh.600002", "1", "0")]),
    }


# ---------------------------------------------------------------------------
# Pure validation / targets
# ---------------------------------------------------------------------------


def test_normalize_status_rows_accepts_valid_and_rejects_bad() -> None:
    rows = status_script.normalize_status_rows(
        _resp(
            "sh.600519",
            [
                _row("2015-01-05", "sh.600519", "1", "0"),
                _row("2015-01-06", "sh.600519", "0", "0"),
                _row("2015-01-07", "sh.600519", "1", "1"),
            ],
        ),
        "sh.600519",
    )
    assert [(r.date, r.tradestatus, r.is_st) for r in rows] == [
        ("2015-01-05", 1, 0),
        ("2015-01-06", 0, 0),
        ("2015-01-07", 1, 1),
    ]
    assert rows[0].stock_code == "600519"

    with pytest.raises(ValueError, match="invalid tradestatus"):
        status_script.normalize_status_rows(_resp("sh.600519", [_row("2015-01-05", "sh.600519", "9", "0")]), "sh.600519")
    with pytest.raises(ValueError, match="invalid isST"):
        status_script.normalize_status_rows(_resp("sh.600519", [_row("2015-01-05", "sh.600519", "1", "X")]), "sh.600519")
    with pytest.raises(ValueError, match="code"):
        status_script.normalize_status_rows(_resp("sh.600519", [_row("2015-01-05", "sh.600000", "1", "0")]), "sh.600519")
    with pytest.raises(ValueError, match="outside"):
        status_script.normalize_status_rows(_resp("sh.600519", [_row("2014-12-31", "sh.600519", "1", "0")]), "sh.600519")
    with pytest.raises(ValueError, match="not strictly increasing"):
        status_script.normalize_status_rows(
            _resp(
                "sh.600519",
                [
                    _row("2015-01-06", "sh.600519", "1", "0"),
                    _row("2015-01-05", "sh.600519", "1", "0"),
                ],
            ),
            "sh.600519",
        )
    with pytest.raises(ValueError, match="missing fields"):
        status_script.normalize_status_rows(
            _resp("sh.600519", [("2015-01-05", "sh.600519", "1")], fields=("date", "code", "tradestatus")),
            "sh.600519",
        )


def test_load_alpha_targets_only_sh_sz_distinct(tmp_path: Path) -> None:
    db = tmp_path / "alpha.duckdb"
    conn = duckdb.connect(str(db))
    try:
        conn.execute(
            "CREATE TABLE stock_meta (stock_code VARCHAR, name VARCHAR, exchange VARCHAR, is_listed BOOLEAN)"
        )
        conn.execute(
            "CREATE TABLE security_price_history (stock_code VARCHAR, trade_date DATE, source VARCHAR)"
        )
        conn.executemany(
            "INSERT INTO stock_meta VALUES (?, ?, ?, ?)",
            [
                ("600519", "贵州茅台", "SSE", True),
                ("000001", "平安银行", "SZSE", True),
                ("920000", "安徽凤凰", "BSE", True),
                ("600087", "*ST 长油", "SSE", False),
            ],
        )
        conn.executemany(
            "INSERT INTO security_price_history VALUES (?, CAST(? AS DATE), ?)",
            [
                ("600519", "2015-01-05", "alphapilot_opendata"),
                ("600519", "2015-01-06", "alphapilot_opendata"),
                ("000001", "2015-01-05", "alphapilot_opendata"),
                ("920000", "2025-01-02", "alphapilot_opendata"),
                ("600087", "2015-01-05", "alphapilot_opendata"),
            ],
        )
    finally:
        conn.close()
    targets = status_script.load_alpha_targets(db)
    assert [(t.stock_code, t.exchange) for t in targets] == [
        ("600087", "SSE"),
        ("600519", "SSE"),
        ("000001", "SZSE"),
    ]
    assert [t.bs_code for t in targets] == ["sh.600087", "sh.600519", "sz.000001"]


# ---------------------------------------------------------------------------
# Collect / checkpoint / resume
# ---------------------------------------------------------------------------


def test_collect_checkpoint_resume_fields_and_summary(tmp_path: Path) -> None:
    targets = [_target("600519"), _target("000001", "SZSE", "平安银行")]
    staging = tmp_path / "status-only"
    fake1 = FakeStatusSource(_sample_data())
    first = status_script.run_collect(
        targets,
        staging,
        client=fake1,
        limit=1,
        request_interval=0,
        align=False,
    )
    assert first["stats"]["total_targets"] == 2
    assert first["stats"]["completed"] == 1
    assert first["stats"]["remaining"] == 1
    assert first["stats"]["rows"] == 3
    assert first["stats"]["halt_days"] == 1
    assert first["stats"]["st_days"] == 0
    assert first["last_run"]["processed"] == 1
    assert first["last_run"]["stopped_by_limit"] is True
    assert fake1.calls == ["sh.600519"]
    code_file = staging / "codes" / "sh.600519.parquet"
    assert code_file.exists()
    assert not (staging / "codes" / "sz.000001.parquet").exists()
    table = pq.read_table(code_file)
    assert table.column_names == ["stock_code", "date", "tradestatus", "is_st", "source"]
    rows = table.to_pylist()
    assert [r["date"] for r in rows] == [
        date(2015, 1, 5),
        date(2015, 1, 6),
        date(2015, 1, 7),
    ]
    assert [r["tradestatus"] for r in rows] == [1, 0, 1]
    assert [r["is_st"] for r in rows] == [0, 0, 0]
    assert all(r["stock_code"] == "600519" and r["source"] == "baostock_status_only" for r in rows)
    checkpoint = json.loads((staging / "checkpoint.json").read_text(encoding="utf-8"))
    assert set(checkpoint["symbols"]) == {"sh.600519"}
    assert checkpoint["symbols"]["sh.600519"]["status"] == "completed"

    # 续跑：跳过 completed（不发请求、不覆盖文件），补第二只
    fake2 = FakeStatusSource(_sample_data())
    before = code_file.read_bytes()
    second = status_script.run_collect(
        targets, staging, client=fake2, request_interval=0, align=False
    )
    assert fake2.calls == ["sz.000001"]  # 已完成的不再请求
    assert fake2.attempts["sh.600519"] == 0
    assert code_file.read_bytes() == before  # 未覆盖
    stats = second["stats"]
    assert stats["completed"] == 2
    assert stats["remaining"] == 0
    assert stats["rows"] == 7
    assert stats["st_days"] == 1
    assert stats["halt_days"] == 1
    assert stats["first_date"] == "2015-01-05"
    assert stats["last_date"] == "2015-01-08"
    assert second["last_run"]["skipped_completed"] == 1
    assert second["last_run"]["processed"] == 1
    assert second["status"] == "complete"
    sz_rows = pq.read_table(staging / "codes" / "sz.000001.parquet").to_pylist()
    assert any(r["is_st"] == 1 for r in sz_rows)
    assert len(sz_rows) == 4


def test_relogin_rate_limit_and_10001001_self_heal(tmp_path: Path) -> None:
    codes = ["600000", "600001", "600002", "600004", "600005"]
    targets = [_target(c, "SSE", c) for c in codes]
    data = {}
    for c in codes:
        data[f"sh.{c}"] = _resp(
            f"sh.{c}",
            [
                _row("2015-01-05", f"sh.{c}", "1", "0"),
                _row("2015-01-06", f"sh.{c}", "1", "0"),
            ],
        )
    fake = FakeStatusSource(data, expire_on_calls={2})
    sleeps: list[float] = []
    summary = status_script.run_collect(
        targets,
        tmp_path / "status-only",
        client=fake,
        relogin_every=2,
        request_interval=0.28,
        sleep_fn=sleeps.append,
        align=False,
    )
    assert summary["stats"]["completed"] == 5
    assert summary["stats"]["errors"] == 0
    # 第 2 个 query call 被踢 10001001 → 重登重试成功，不是失败/空
    assert fake.attempts["sh.600001"] == 2
    assert fake.login_calls == 3  # 初始 + 失效重登 + 每 2 只的主动重登
    assert fake.logout_calls == 2
    # 每只 2 行、无 ST/停牌
    assert summary["stats"]["rows"] == 10
    # sleeps: code1 1 + code2(2 attempts) 2 + code3/4/5 各1 = 6 次，每次 0.28
    assert len(sleeps) == 6
    assert set(sleeps) == {0.28}


def test_empty_and_error_are_not_completed_and_retry(tmp_path: Path) -> None:
    staging = tmp_path / "status-only"
    targets = [_target("600519"), _target("000001", "SZSE", "平安银行")]
    # 600519 空返回 error_code=0 → empty（不写假状态）；000001 持久错误
    fake1 = FakeStatusSource(
        {"sh.600519": _resp("sh.600519", [])},
        error_plan={"sz.000001": ["999999"] * 10},
    )
    first = status_script.run_collect(
        targets, staging, client=fake1, max_attempts=2, request_interval=0, align=False
    )
    stats = first["stats"]
    assert stats["completed"] == 0
    assert stats["empty"] == 1
    assert stats["errors"] == 1
    assert stats["failed"] == 2
    assert stats["remaining"] == 2
    assert not (staging / "codes" / "sh.600519.parquet").exists()
    assert not (staging / "codes" / "sz.000001.parquet").exists()
    checkpoint = json.loads((staging / "checkpoint.json").read_text(encoding="utf-8"))
    assert checkpoint["symbols"]["sh.600519"]["status"] == "empty"
    assert checkpoint["symbols"]["sz.000001"]["status"] == "error"
    assert fake1.attempts["sz.000001"] == 2
    assert fake1.login_calls == 2  # 初始 + 第 1 次失败重登
    assert {f["status"] for f in first["failures"]} == {"empty", "error"}

    # 续跑：empty/error 不是终态，重试；000001 恢复成功；600519 仍空
    data2 = _sample_data()
    data2["sh.600519"] = _resp("sh.600519", [])  # 仍空 → 不进入 completed
    fake2 = FakeStatusSource(data2)
    second = status_script.run_collect(
        targets, staging, client=fake2, max_attempts=2, request_interval=0, align=False
    )
    assert fake2.calls == ["sh.600519", "sz.000001"]
    assert second["stats"]["completed"] == 1
    assert second["stats"]["empty"] == 1
    assert second["stats"]["errors"] == 0
    assert second["stats"]["remaining"] == 1
    assert (staging / "codes" / "sz.000001.parquet").exists()
    assert not (staging / "codes" / "sh.600519.parquet").exists()

    # 校验失败同样记 error，绝不写假 parquet
    fake3 = FakeStatusSource(
        {"sh.600519": _resp("sh.600519", [_row("2015-01-05", "sh.600519", "1", "X")])}
    )
    third = status_script.run_collect(
        [_target("600519")], tmp_path / "bad", client=fake3, request_interval=0, align=False
    )
    assert third["stats"]["errors"] == 1
    assert third["stats"]["completed"] == 0
    assert not (tmp_path / "bad" / "codes" / "sh.600519.parquet").exists()


# ---------------------------------------------------------------------------
# Alignment with Alpha price rows
# ---------------------------------------------------------------------------


def _make_alpha_db(path: Path, rows: list[tuple[str, str]]) -> None:
    conn = duckdb.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE security_price_history (stock_code VARCHAR, trade_date DATE, source VARCHAR)"
        )
        conn.executemany(
            "INSERT INTO security_price_history VALUES (?, CAST(? AS DATE), 'alphapilot_opendata')",
            rows,
        )
    finally:
        conn.close()


def test_align_status_with_alpha_known_and_unknown(tmp_path: Path) -> None:
    db = tmp_path / "alpha.duckdb"
    _make_alpha_db(
        db,
        [
            ("600519", "2015-01-05"),
            ("600519", "2015-01-06"),
            ("600519", "2015-01-09"),  # Alpha 有、状态无 → unknown
            ("000001", "2015-01-05"),
            ("000001", "2015-01-06"),
            ("000002", "2015-01-05"),  # 整只未采 → unknown
        ],
    )
    staging = tmp_path / "status-only"
    targets = [_target("600519"), _target("000001", "SZSE", "平安银行")]
    status_script.run_collect(
        targets, staging, client=FakeStatusSource(_sample_data()), request_interval=0, align=False
    )
    result = status_script.align_status_with_alpha(db, staging)
    assert result["alpha_rows"] == 6
    assert result["known_rows"] == 4
    assert result["unknown_rows"] == 2
    assert result["known_codes"] == 2
    assert result["total_codes"] == 3
    assert result["st_rows"] == 1
    assert result["halt_rows"] == 1
    out = staging / "status_only_daily.parquet"
    assert out.exists()
    table = pq.read_table(out)
    assert table.column_names == list(status_script.ALIGN_COLUMNS)
    rows = table.to_pylist()
    assert len(rows) == 6
    by_key = {(r["stock_code"], r["date"]): r for r in rows}
    known = by_key[("600519", date(2015, 1, 6))]
    assert known["status_known"] is True
    assert known["tradestatus"] == 0 and known["is_st"] == 0
    assert known["source"] == "baostock_status_only"
    st_row = by_key[("000001", date(2015, 1, 6))]
    assert st_row["is_st"] == 1 and st_row["status_known"] is True
    unknown_date = by_key[("600519", date(2015, 1, 9))]
    assert unknown_date["status_known"] is False
    assert unknown_date["tradestatus"] is None and unknown_date["is_st"] is None
    assert unknown_date["source"] is None
    unknown_code = by_key[("000002", date(2015, 1, 5))]
    assert unknown_code["status_known"] is False
    assert unknown_code["tradestatus"] is None and unknown_code["is_st"] is None
    assert unknown_code["source"] is None
    assert table.schema.field("status_known").type == pa.bool_()
    alignment = json.loads((staging / "alignment.json").read_text(encoding="utf-8"))
    assert alignment["unknown_semantics"] == "status_known=false,tradestatus=NULL,is_st=NULL,source=NULL"


def test_align_with_zero_status_files_all_unknown(tmp_path: Path) -> None:
    db = tmp_path / "alpha.duckdb"
    _make_alpha_db(db, [("600519", "2015-01-05"), ("000001", "2015-01-05")])
    staging = tmp_path / "status-only"
    result = status_script.align_status_with_alpha(db, staging)
    assert result["alpha_rows"] == 2
    assert result["known_rows"] == 0 and result["unknown_rows"] == 2
    rows = pq.read_table(staging / "status_only_daily.parquet").to_pylist()
    assert all(r["status_known"] is False and r["tradestatus"] is None and r["is_st"] is None and r["source"] is None for r in rows)


# ---------------------------------------------------------------------------
# Official lifecycle staging
# ---------------------------------------------------------------------------


def _make_lifecycle_db(path: Path) -> None:
    conn = duckdb.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE security_terminal_status (stock_code VARCHAR PRIMARY KEY, name VARCHAR, "
            "listing_date DATE, is_listed BOOLEAN, market_group VARCHAR, price_rows BIGINT, "
            "first_price_date DATE, last_price_date DATE, xdxr_rows BIGINT, dividend_rows BIGINT, "
            "settlement_status VARCHAR, flags VARCHAR)"
        )
        conn.execute(
            "CREATE TABLE stock_meta (stock_code VARCHAR, name VARCHAR, exchange VARCHAR, is_listed BOOLEAN, listing_date DATE)"
        )
        conn.executemany(
            "INSERT INTO stock_meta VALUES (?, ?, ?, ?, CAST(? AS DATE))",
            [
                ("600001", "邯郸钢铁", "SSE", False, None),
                ("900950", "新城B股", "UNKNOWN", False, None),
                ("601313", "江南嘉捷", "SSE", False, None),
                ("200002", "万科B", "UNKNOWN", False, None),
                ("601360", "三六零", "SSE", True, "2012-01-16"),
            ],
        )
        conn.executemany(
            "INSERT INTO security_terminal_status VALUES (?, ?, CAST(? AS DATE), ?, ?, ?, CAST(? AS DATE), CAST(? AS DATE), ?, ?, ?, ?)",
            [
                ("600001", "邯郸钢铁", None, False, "a_share", 0, None, None, 0, 0, "delist_settlement_missing", "delist_settlement_missing;no_local_raw_price;no_local_action_events;listing_date_missing"),
                ("900950", "新城B股", None, False, "b_share", 0, None, None, 0, 0, "delist_settlement_missing", "delist_settlement_missing;listing_date_missing"),
                ("601313", "江南嘉捷", None, False, "a_share", 0, None, None, 0, 0, "delist_settlement_missing", "delist_settlement_missing;listing_date_missing"),
                ("200002", "万科B", None, False, "b_share", 0, None, None, 0, 0, "delist_settlement_missing", "delist_settlement_missing;listing_date_missing"),
            ],
        )
    finally:
        conn.close()


def test_prepare_exchange_lifecycle_staging(tmp_path: Path) -> None:
    db = tmp_path / "formal.duckdb"
    _make_lifecycle_db(db)
    matches = tmp_path / "matches.json"
    matches.write_text(
        json.dumps(
            {
                "matched_count": 2,
                "matched": [
                    {
                        "code": "600001", "name": "邯郸钢铁", "exchange": "SSE",
                        "list_name": "邯郸钢铁", "list_listing": "1998-01-22", "list_term": "2009-12-29",
                        "source": "sh_delist", "db_listing": None, "bs_ipo": "1998-01-22", "bs_out": "2009-12-29",
                    },
                    {
                        "code": "900950", "name": "新城B股", "exchange": "UNKNOWN",
                        "list_name": "新城Ｂ股", "list_listing": "1997-10-16", "list_term": "2015-11-23",
                        "source": "sh_delist", "db_listing": None, "bs_ipo": None, "bs_out": None,
                    },
                ],
                "unmatched": [
                    {"code": "601313", "name": "江南嘉捷", "exchange": "SSE", "db_listing": None},
                    {"code": "200002", "name": "万科B", "exchange": "UNKNOWN", "db_listing": None},
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    out = tmp_path / "lifecycle-import"
    manifest = lifecycle_script.prepare_lifecycle_staging(matches, db, out)
    assert manifest["counts"]["matched"] == 2
    assert manifest["counts"]["unmatched"] == 2
    assert manifest["counts"]["anomalies"] == 1
    assert manifest["counts"]["terminal_overlay_rows"] == 4
    assert manifest["counts"]["terminal_update_rows"] == 2
    assert manifest["counts"]["settlement_preserved"] == {"delist_settlement_missing": 4}
    assert manifest["counts"]["flags_listing_date_missing_before"] == 4
    assert manifest["counts"]["flags_listing_date_missing_after"] == 2

    lifecycle_table = pq.read_table(out / "security_lifecycle_369.parquet")
    assert lifecycle_table.column_names == list(lifecycle_script.LIFECYCLE_COLUMNS)
    lrows = {r["stock_code"]: r for r in lifecycle_table.to_pylist()}
    assert lrows["600001"]["ipo_date"] == date(1998, 1, 22)
    assert lrows["600001"]["out_date"] == date(2009, 12, 29)
    assert lrows["600001"]["bs_code"] == "sh.600001"
    assert lrows["600001"]["source"] == "sh_delist"
    assert lrows["600001"]["bs_status"] == "0"
    assert lrows["600001"]["history_rows"] is None
    assert lrows["900950"]["bs_code"] is None  # B 股 Baostock 不支持
    assert lrows["900950"]["exchange"] == "SSE"
    assert lrows["900950"]["ipo_date"] == date(1997, 10, 16)
    assert lrows["900950"]["out_date"] == date(2015, 11, 23)

    term_table = pq.read_table(out / "security_terminal_status_706.parquet")
    assert term_table.column_names == list(lifecycle_script.TERMINAL_COLUMNS)
    trows = {r["stock_code"]: r for r in term_table.to_pylist()}
    assert trows["600001"]["listing_date"] == date(1998, 1, 22)
    assert "listing_date_missing" not in trows["600001"]["flags"]
    assert "official_lifecycle_from_exchange" in trows["600001"]["flags"]
    assert trows["600001"]["settlement_status"] == "delist_settlement_missing"
    assert trows["601313"]["listing_date"] is None
    assert "listing_date_missing" in trows["601313"]["flags"]
    assert trows["601313"]["settlement_status"] == "delist_settlement_missing"
    update_table = pq.read_table(out / "security_terminal_status_update_369.parquet")
    assert update_table.num_rows == 2
    assert set(r["stock_code"] for r in update_table.to_pylist()) == {"600001", "900950"}

    anomalies = json.loads((out / "anomalies_6.json").read_text(encoding="utf-8"))
    assert anomalies["count"] == 1
    a = anomalies["rows"][0]
    assert a["stock_code"] == "601313"
    assert a["successor_candidate"] == "601360"
    assert a["verified"] is False and a["do_not_guess"] is True
    unmatched = json.loads((out / "unmatched_337.json").read_text(encoding="utf-8"))
    assert unmatched["count"] == 2
    assert {r["category"] for r in unmatched["rows"]} == {
        "sh_sz_a_code_change_or_never_listed_anomaly",
        "b_share_not_in_exchange_delist_or_active",
    }
    # JSONL 同样可读
    jsonl_lines = (out / "security_lifecycle_369.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(jsonl_lines) == 2 and json.loads(jsonl_lines[0])["stock_code"] == "600001"


# ---------------------------------------------------------------------------
# CLI no-network checks
# ---------------------------------------------------------------------------


def test_cli_dry_run_status_and_align_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "alpha.duckdb"
    _make_alpha_db(db, [("600519", "2015-01-05"), ("000001", "2015-01-05")])
    conn = duckdb.connect(str(db))
    try:
        conn.execute(
            "CREATE TABLE stock_meta (stock_code VARCHAR, name VARCHAR, exchange VARCHAR, is_listed BOOLEAN)"
        )
        conn.executemany(
            "INSERT INTO stock_meta VALUES (?, ?, ?, ?)",
            [("600519", "贵州茅台", "SSE", True), ("000001", "平安银行", "SZSE", True)],
        )
    finally:
        conn.close()
    staging = tmp_path / "status-only"
    rc = status_script.main(
        ["--db-path", str(db), "--staging-dir", str(staging), "--dry-run"]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["alpha_targets"] == 2
    assert payload["fields"] == ["date", "code", "tradestatus", "isST"]
    assert not staging.exists()
    rc = status_script.main(["--staging-dir", str(staging), "--status"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["stats"]["total_targets"] == 0
    rc = status_script.main(["--db-path", str(db), "--staging-dir", str(staging), "--align-only"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["known_rows"] == 0
    assert (staging / "status_only_daily.parquet").exists()
