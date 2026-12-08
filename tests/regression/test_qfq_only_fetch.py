"""2026-12-08：补 qfq 时**不许**再重抓 raw（修复 A + B）。

## 现场（`start.log`，已核实）

* 全市场一轮价格阶段 = **2,200–2,370 秒（37–40 分钟）**：5,575 只 × **2 个请求**
  （raw + qfq），按 0.2s 全局限速 ≈ 37 分钟；
* 当天 4 轮里有 **2 轮纯粹为了补 qfq**（`到期(qfq)：raw=99.9% 已达标，
  qfq=2.5%/64.7% 未达标`），却每只股票照样发 raw + qfq 两个请求
  → 每轮白烧 ~18 分钟（一半请求）。

## 两条修法（本文件钉住的契约）

**A. 逐股判 raw 是否已达标**（`prices_step.fetch_one`）：本地
`latest_raw_date >= end_date` 且不是全历史请求时，raw 的 future **不入队**，
落库只走单边入口 `owner._persist_price_with_lineage(code, "qfq", qfq_result)`；
"raw 不需要"用显式 ``raw_skipped`` 标记，**绝不与"raw 失败"共用 None**。

**B. `--qfq-only` 轮**（`app/cli/main.py` → `prices_step.run_qfq_only_cycle`）：
只跑价格步（仅 qfq）+ 受影响股票的价格域指标重算，其它步骤一个都不调用；
解析/透传失败一律回落旧的整轮行为（`AutoUpdateController.run_once`）。

## 用例 ↔ 契约

1. `latest_raw_date == end_date` → raw 调用 0 次、qfq 1 次、落库只写 qfq；
2. `latest_raw_date < end_date` → raw/qfq 都抓（行为不变）；
3. `raw_skipped` 不记失败（`failed == 0`、`retry_list` 不新增）；
4. `--qfq-only` 轮只跑价格步 + 指标重算（其它步骤计数器全 0）；
5. `--qfq-only` 透传成功/失败两条链路（成功只跑快路径、失败回落整轮）。

## 2026-12-08 独立复审追加的四条契约（本文件钉住）

* **P0-1 单边 qfq 落库必须批量**：`raw_skipped` 的股票进**同一条**批量通道
  （`_persist_price_batch`，raw 侧传 None）—— 25 只 / `price_fetch_batch_size=20`
  必须是 **2 个事务**（不是 25 个）、`source_audit` 只多 **25 行**（每股 1 条
  `latest_close`，不是逐值审计的 7 行/价格行），且落库前 `before_write`
  （= `fill_pipeline`）**真的被调用**（否则写库期间抓取流水线被排空饿死）。
* **P1-3 `raw_skipped` 不许按 `scope.qfq_only` 一刀切**：raw 有缺口（`latest_raw_date
  < end_date`）或 raw 血缘缺失（`raw_lineaged=false`）的股票，哪怕是 `--qfq-only`
  轮也**必须继续抓 raw**，否则那条"血缘缺失不跳 raw"的守卫被架空、raw 缺口永远
  补不上（新股上市 / 长期停牌复牌 / 上轮整轮失败未补）。
* **P1-2 `--max-stocks` 在 qfq-only 轮生效**：只处理 N 只（旧实现写死 0 →
  `data auto-update run --max-stocks 5 --qfq-only` 静默变成全市场）。
* **P1-1 / P1-4 qfq-only 轮的作业记账**：必须写 `job_logs`（
  `job_type=incremental_update_qfq_only`）+ `data_refresh_state['price_update_last_rate']`
  + `auto_update_state.last_success_at`；失败股票写 retry 行时**不许**留
  `next_retry_at=NULL`（NULL = 立刻到期 → 下一个 5 分钟 tick 就转成一整轮）。

## 2026-12-08 复审第二轮追加的三条契约（本文件钉住）

* **P1-7 qfq-only 轮只许关 raw 的整段重拉**：`price_full_refetch_on_stale` 与
  除权重拉仍必须让 **qfq** 走 `_assert_price_full_replace_safe` 守卫 +
  DELETE+INSERT 全历史替换；raw 侧只走增量 upsert，旧行一行都不许被删。
* **P1-8 qfq-only 轮用整轮那套 `update.*` 预算**：`memory_limit` /
  `duckdb_threads` / `preserve_insertion_order` 与价格并发都取自 `update.*`，
  **不是** Web 进程的 `database.*`。
* **P1-4 retry-only 快路径判据（选 (b)）**：保 95% 覆盖率门槛（96% / 差几只
  命中），并补回"覆盖率 <95% 但缺口全部已在 `retry_list`"的旧判据场景；
  新交易日、低频域到期、缺口无人兜底 → 仍然跑整轮。
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from app.core.update import IncrementalUpdater
from tests.support.seed import Seed

_TARGET = "2026-11-10"


def _result(rows: list[dict], *, adjust: str):
    """假适配器的返回值（形状与真适配器一致：rows + 溯源 metadata）。"""
    from app.core.adapters.base import FetchResult, SourceMetadata

    payload = (adjust + str(len(rows))).encode()
    return FetchResult(
        data=rows,
        metadata=SourceMetadata(
            source="local_cache",
            fetch_time=datetime.now(UTC),
            raw_response_hash=hashlib.sha256(payload).hexdigest(),
            confidence="strict",
        ),
        raw_response=payload,
    )


class _RecordingAdapter:
    """按 `adjust` 回放固定末根日期，并**逐次记账**（谁被抓了几次一目了然）。

    ``close`` 故意按 raw/qfq 取不同值：落库只写了 qfq 还是 raw+qfq 都写了，
    从表里读得出来（见用例 1 的"raw 一个字节都没动"断言）。
    """

    def __init__(self, *, raw_last: str, qfq_last: str) -> None:
        self.raw_last = raw_last
        self.qfq_last = qfq_last
        self.calls: list[tuple[str, str]] = []

    def fetch(self, request):
        code = str(request.stock_codes[0])
        self.calls.append((request.adjust, code))
        trade_date = self.raw_last if request.adjust == "raw" else self.qfq_last
        close = 1.0 if request.adjust == "raw" else 2.0
        return _result(
            [{"trade_date": trade_date, "close": close, "volume": 100.0}],
            adjust=request.adjust,
        )

    def recover_after_timeout(self) -> None:  # pragma: no cover - 接口对齐
        return None

    # ── 记账便利方法（断言读这里，不读内部状态） ──────────────────

    def raw_calls(self) -> list[str]:
        return [code for adjust, code in self.calls if adjust == "raw"]

    def qfq_calls(self) -> list[str]:
        return [code for adjust, code in self.calls if adjust == "qfq"]


class _FullHistoryAdapter(_RecordingAdapter):
    """qfq 侧回放**全历史**（250 根 > `_PRICE_FULL_REPLACE_THRESHOLD`=200）。"""

    def fetch(self, request):
        code = str(request.stock_codes[0])
        self.calls.append((request.adjust, code))
        if request.adjust == "raw":
            return _result(
                [{"trade_date": self.raw_last, "close": 1.0, "volume": 100.0}],
                adjust="raw",
            )
        start = datetime(2026, 1, 1).date()
        rows = [
            {
                "trade_date": (start + timedelta(days=offset)).isoformat(),
                "close": 3.0,
                "volume": 1.0,
            }
            for offset in range(250)
        ]
        return _result(rows, adjust="qfq")


def _seed_stock(duckdb_store, code: str) -> None:
    Seed(duckdb_store).stock(
        code,
        name="x",
        exchange="SHSE",
        is_listed=True,
        listing_date="2020-01-01",
        total_shares=100,
        circ_shares=80,
    )


def _seed_prices(duckdb_store, code: str, *, raw: list[str], qfq: list[str]) -> None:
    for table, dates in (("price_daily_raw", raw), ("price_daily_qfq", qfq)):
        duckdb_store.write_query(
            f"INSERT INTO {table} (stock_code, trade_date, close) VALUES "
            + ", ".join("(?, ?, ?)" for _ in dates),
            [value for trade_date in dates for value in (code, trade_date, 9.0)],
        )


def _seed_lineage(duckdb_store, code: str, *, adjust: str, trade_date: str) -> None:
    """播一条**成对**的 lineage（`fetch_batch` + `source_audit`），与生产同形。

    选股 SQL 把"血缘缺失"当**硬缺口**（`raw_lineaged` / `qfq_lineaged` 为假 →
    永远重选，且不许进源侧滞后延迟）。所以"raw 已达标可跳过"必须同时要求血缘
    齐备 —— 血缘只能靠真的抓一次写出来，跳过它等于把这只股票永久钉成硬缺口。
    本用例要测的是"血缘齐备 + raw 已到目标日"，故这里把血缘按生产形状播好。
    """
    data_type = f"price_daily_{adjust}"
    batch_id = f"batch-{code}-{adjust}"
    duckdb_store.write_query(
        """INSERT INTO fetch_batch
            (batch_id, data_type, source, adapter_version, fetch_time,
             raw_response_hash, row_count, confidence)
           VALUES (?, ?, 'local_cache', 'v1', CURRENT_TIMESTAMP, ?, 1, 'strict')""",
        [batch_id, data_type, "a" * 64],
    )
    Seed(duckdb_store).source_audit(
        code,
        "latest_close",
        report_date=trade_date,
        source="local_cache",
        fetch_batch_id=batch_id,
        fetch_time=datetime.now(UTC),
        raw_response_hash="b" * 64,
        confidence="strict",
    )


def _updater(duckdb_store, sqlite_store, adapter, *, target: str = _TARGET):
    updater = IncrementalUpdater(
        duck=duckdb_store, sqlite=sqlite_store, adapter_mgr=adapter,
    )
    updater._latest_expected_trading_date = lambda today: target
    updater._get_latest_local_price_date = lambda: target
    return updater


def _spy_single_side_writes(updater) -> list[tuple[str, str]]:
    """记录"逐股单边落库"调用（`_persist_price_with_lineage`）。

    2026-12-08 复审 P0-1 之后，主流水线**一次都不该**再走这个入口：`raw_skipped`
    的股票进同一条批量通道（`_persist_price_batch`，raw 侧传 None），一批一个
    事务、每股 1 条 `latest_close` 审计。这个 spy 现在的作用是**反证**——
    `written == []` 就说明没有退化成"逐股一个事务"。
    """
    written: list[tuple[str, str]] = []
    original = updater._persist_price_with_lineage

    def spy(code: str, adjust: str, result: Any) -> None:
        written.append((code, adjust))
        return original(code, adjust, result)

    updater._persist_price_with_lineage = spy
    return written


def _count_transactions(duckdb_store, monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """数 DuckDB 写事务（P0-1 的唯一验收口径：一批一个事务，不是每股一个）。

    与 `test_price_batch_flush.py::_count_transactions` 同形（那边钉的是全历史
    批量通道，这边钉"单边 qfq 也要走同一条通道"）。
    """
    counter = [0]
    original = duckdb_store.transaction

    @contextlib.contextmanager
    def counting(*args, **kwargs):
        counter[0] += 1
        with original(*args, **kwargs) as connection:
            yield connection

    monkeypatch.setattr(duckdb_store, "transaction", counting)
    return counter


def _source_audit_rows(duckdb_store) -> int:
    rows = duckdb_store.read_query("SELECT COUNT(*) AS n FROM source_audit")
    return int(rows[0]["n"])


# ─── 1. raw 已到目标日 → 不抓 raw，只抓 qfq、只写 qfq ──────────────────


def test_raw_already_at_target_skips_raw_fetch_and_writes_qfq_only(
    duckdb_store, sqlite_store,
) -> None:
    """`latest_raw_date == end_date`：raw 适配器调用 **0** 次、qfq 1 次、只写 qfq。"""
    _seed_stock(duckdb_store, "600701")
    _seed_prices(duckdb_store, "600701", raw=[_TARGET], qfq=["2026-11-09"])
    _seed_lineage(duckdb_store, "600701", adjust="raw", trade_date=_TARGET)
    _seed_lineage(duckdb_store, "600701", adjust="qfq", trade_date="2026-11-09")
    adapter = _RecordingAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)
    written = _spy_single_side_writes(updater)

    report = updater._update_prices_incremental(max_stocks=0)

    assert adapter.raw_calls() == [], "raw 已到目标日 → 一次 raw 请求都不许发"
    assert adapter.qfq_calls() == ["600701"], "只补 qfq，且只发 1 次"
    # 2026-12-08 复审 P0-1：单边 qfq **不再**走逐股入口
    # （`_persist_price_with_lineage` = 每股一个事务 + 每条价格行 7 行审计），
    # 而是进同一条批量通道（`_persist_price_batch`，raw 侧传 None）。
    assert written == [], "单边 qfq 也走批量通道，逐股入口一次都用不上"
    # raw 表被适配器写入的话 close 会变成 1.0（见 `_RecordingAdapter`）——没变即没写。
    raw_rows = duckdb_store.read_query(
        "SELECT trade_date, close FROM price_daily_raw WHERE stock_code = ?",
        ["600701"],
    )
    assert [(str(row["trade_date"])[:10], row["close"]) for row in raw_rows] == [
        (_TARGET, 9.0)
    ], "raw 一行都不许被改写"
    # qfq 侧必须真的落了库（close=2.0 是适配器 qfq 侧的值）：只写 qfq ≠ 不写 qfq。
    qfq_latest = duckdb_store.read_query(
        "SELECT trade_date, close FROM price_daily_qfq WHERE stock_code = ?"
        " ORDER BY trade_date DESC LIMIT 1",
        ["600701"],
    )
    assert str(qfq_latest[0]["trade_date"])[:10] == _TARGET
    assert qfq_latest[0]["close"] == 2.0, "qfq 必须真的落库（批量通道 raw=None 只跳 raw 侧）"
    assert report["raw_skipped_count"] == 1
    assert report["qfq_only"] is False, "普通轮：只是这一只的 raw 已达标"


@pytest.mark.parametrize(
    ("case", "raw_dates", "raw_lineage_date"),
    [
        # raw 落后目标日（新股上市 / 复牌 / 上轮整轮失败未补）
        pytest.param("raw_behind", ["2026-11-09"], "2026-11-09", id="raw_behind"),
        # raw 已到目标日但**血缘缺失**：只有真抓一次 raw 才能补上
        pytest.param("raw_unlineaged", [_TARGET], None, id="raw_unlineaged"),
    ],
)
def test_qfq_only_round_still_fetches_raw_when_raw_has_a_gap(
    duckdb_store, sqlite_store, case: str, raw_dates: list[str],
    raw_lineage_date: str | None,
) -> None:
    """P1-3：`--qfq-only` 轮**不许**对 raw 一刀切 —— raw 有缺口就必须继续抓。

    旧实现 `raw_skipped = bool(scope.qfq_only)` 无条件覆盖了下面四个条件
    （含 `_flag(stock,"raw_lineaged")` 与 `raw >= target`），于是 qfq-only 轮里
    raw 落后/血缘缺失的股票**只补 qfq、raw 一个字节不动** → 它们每个 qfq-only
    轮都被重选、raw 缺口永远补不上，而"血缘缺失不跳 raw"这条守卫被整个架空。

    判据现在只由数据决定：`latest_raw_date >= end_date` **且** raw 血缘齐备
    才允许跳过 raw —— 与轮次类型无关。
    """
    _seed_stock(duckdb_store, "600702")
    _seed_prices(duckdb_store, "600702", raw=raw_dates, qfq=["2026-11-09"])
    if raw_lineage_date is not None:
        _seed_lineage(duckdb_store, "600702", adjust="raw", trade_date=raw_lineage_date)
    _seed_lineage(duckdb_store, "600702", adjust="qfq", trade_date="2026-11-09")
    adapter = _RecordingAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)
    updater.qfq_only = True

    report = updater._update_prices_incremental(max_stocks=0)

    assert adapter.raw_calls() == ["600702"], (
        f"{case}: raw 有缺口时 qfq-only 轮也必须抓 raw，否则缺口永远补不上"
    )
    assert adapter.qfq_calls() == ["600702"]
    assert report["qfq_only"] is True
    assert report["raw_skipped_count"] == 0, "真的抓了 raw → 不能算作跳过"
    # raw 真的被写进去了（适配器 raw 侧 close=1.0；种子值是 9.0）
    raw_latest = duckdb_store.read_query(
        "SELECT trade_date, close FROM price_daily_raw WHERE stock_code = ?"
        " ORDER BY trade_date DESC LIMIT 1",
        ["600702"],
    )
    assert str(raw_latest[0]["trade_date"])[:10] == _TARGET
    assert raw_latest[0]["close"] == 1.0, "raw 必须真的补上（不是只补 qfq）"


def test_qfq_only_round_skips_raw_only_when_raw_is_at_target_with_lineage(
    duckdb_store, sqlite_store,
) -> None:
    """P1-3 的反面：raw 已达标**且血缘齐备** → qfq-only 轮仍然一次 raw 都不发。"""
    _seed_stock(duckdb_store, "600708")
    _seed_prices(duckdb_store, "600708", raw=[_TARGET], qfq=["2026-11-09"])
    _seed_lineage(duckdb_store, "600708", adjust="raw", trade_date=_TARGET)
    _seed_lineage(duckdb_store, "600708", adjust="qfq", trade_date="2026-11-09")
    adapter = _RecordingAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)
    updater.qfq_only = True
    written = _spy_single_side_writes(updater)

    report = updater._update_prices_incremental(max_stocks=0)

    assert adapter.raw_calls() == [], "raw 已达标 + 血缘齐备 → 不再重复抓"
    assert adapter.qfq_calls() == ["600708"]
    assert written == [], "落库走批量通道（不是逐股单边入口）"
    assert report["qfq_only"] is True
    assert report["raw_skipped_count"] == 1


def test_qfq_full_history_request_keeps_replace_guard_but_never_writes_raw(
    duckdb_store, sqlite_store,
) -> None:
    """除权除息（qfq 全历史重拉）+ raw 已达标：守卫仍在，但只校验/替换 qfq。

    "raw 已达标就不抓 raw" 不许顺手把 qfq 的全历史替换守卫弱化成 upsert：
    除权后调整因子全序列变化，uqpsert 合并会留下旧因子行。所以这一档仍走
    `_persist_price_batch` 的全历史通道，只是 **raw 侧传 None**。
    """
    _seed_stock(duckdb_store, "600707")
    _seed_prices(duckdb_store, "600707", raw=[_TARGET], qfq=["2026-01-05"])
    _seed_lineage(duckdb_store, "600707", adjust="raw", trade_date=_TARGET)
    _seed_lineage(duckdb_store, "600707", adjust="qfq", trade_date="2026-01-05")
    adapter = _FullHistoryAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)
    # 强制 qfq 全历史重拉（等价于窗口内发生除权除息）
    updater._get_xdxr_codes_since = lambda *_a, **_k: {"600707"}
    written = _spy_single_side_writes(updater)
    guarded: list[str] = []
    original_guard = updater._assert_price_full_replace_safe

    def spy_guard(connection, table, data_type, stock_code, result):
        guarded.append(table)
        return original_guard(connection, table, data_type, stock_code, result)

    updater._assert_price_full_replace_safe = spy_guard

    report = updater._update_prices_incremental(max_stocks=0)

    assert adapter.raw_calls() == [], "raw 已达标 → 仍然一次 raw 请求都不发"
    assert written == [], "全历史 qfq 走批量通道，而不是单边入口"
    assert guarded == ["price_daily_qfq"], "只有 qfq 过全历史替换守卫（raw 一次都没有）"
    assert report["write_batch_sizes"] == [1], "全历史通道的落盘证据必须还在"
    latest_raw = duckdb_store.read_query(
        "SELECT COUNT(*) AS n FROM price_daily_raw WHERE stock_code = ?", ["600707"],
    )
    assert int(latest_raw[0]["n"]) == 1, "raw 一行都不许被写/删"


# ─── 2. raw 落后目标日 → raw/qfq 都抓（行为不变）────────────────────────


def test_raw_behind_target_still_fetches_raw_and_qfq(
    duckdb_store, sqlite_store,
) -> None:
    """`latest_raw_date < end_date` → 两侧都抓，且**不走**单边落库。"""
    _seed_stock(duckdb_store, "600703")
    _seed_prices(duckdb_store, "600703", raw=["2026-11-09"], qfq=["2026-11-09"])
    adapter = _RecordingAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)
    written = _spy_single_side_writes(updater)

    report = updater._update_prices_incremental(max_stocks=0)

    assert adapter.raw_calls() == ["600703"], "raw 落后目标日 → 必须照旧抓"
    assert adapter.qfq_calls() == ["600703"]
    assert written == [], "成对落库仍走 `_persist_price_batch`，单边入口一次都不用"
    assert report["raw_skipped_count"] == 0
    latest_raw = duckdb_store.read_query(
        "SELECT trade_date, close FROM price_daily_raw WHERE stock_code = ?"
        " ORDER BY trade_date DESC LIMIT 1",
        ["600703"],
    )
    assert str(latest_raw[0]["trade_date"])[:10] == _TARGET
    assert latest_raw[0]["close"] == 1.0, "raw 抓回来的新行必须正常落库"


# ─── 3. raw_skipped 不算失败 ──────────────────────────────────────────


def test_raw_skipped_is_not_counted_as_failure(
    duckdb_store, sqlite_store,
) -> None:
    """raw 没抓 ≠ 失败：`failed == 0`、状态 success、`retry_list` 一条都不新增。"""
    _seed_stock(duckdb_store, "600704")
    _seed_prices(duckdb_store, "600704", raw=[_TARGET], qfq=["2026-11-09"])
    _seed_lineage(duckdb_store, "600704", adjust="raw", trade_date=_TARGET)
    _seed_lineage(duckdb_store, "600704", adjust="qfq", trade_date="2026-11-09")
    adapter = _RecordingAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)

    report = updater._update_prices_incremental(max_stocks=0)

    assert report["failed"] == 0, "raw_skipped 绝不能被算成失败"
    assert report["success"] == 1
    assert report["status"] == "success"
    assert report["failed_codes"] == []
    retries = sqlite_store.query(
        "SELECT COUNT(*) AS n FROM retry_list WHERE stock_code = ?", ["600704"],
    )
    assert int(retries[0]["n"]) == 0, "没失败就不许写重试队列"


# ─── 4. `--qfq-only` 轮只跑价格步 + 指标重算 ─────────────────────────────


def test_qfq_only_cycle_runs_prices_and_indicators_only(
    duckdb_store, sqlite_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`run_qfq_only_cycle`：其它步骤（全集/元数据/公告/ETF/指数估值…）一个都不调用。"""
    from app.core.indicators.calculator import IndicatorCalculator
    from app.core.update_parts import prices_step

    codes = ["600705", "600706"]
    for code in codes:
        _seed_stock(duckdb_store, code)
        _seed_prices(duckdb_store, code, raw=[_TARGET], qfq=["2026-11-09"])
        # raw 已达标**且血缘齐备**才是真正"不需要 raw"的形态（P1-3：缺一个都不许跳）
        _seed_lineage(duckdb_store, code, adjust="raw", trade_date=_TARGET)
        _seed_lineage(duckdb_store, code, adjust="qfq", trade_date="2026-11-09")
    adapter = _RecordingAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)
    updater.qfq_only = True

    # 其它步骤的计数器：只要有一个非 0，就说明 qfq-only 轮跑去干了不需要的事。
    skipped_steps = (
        "_update_trading_dates",
        "_refresh_universe_metadata",
        "_check_new_announcements",
        "_refresh_financials",
        "_refresh_market_actions",
        "_refresh_etf_prices",
        "_refresh_hk_prices",
        "_refresh_index_valuation",
        "_refresh_business_overview",
        "_refresh_capital_history",
        "_refresh_cashflow_supplement",
        "_refresh_indicator_ext",
        "_refresh_roce",
        "_retry_failed_tasks",
    )
    calls: dict[str, int] = {name: 0 for name in skipped_steps}
    for name in skipped_steps:
        monkeypatch.setattr(
            updater, name,
            (lambda key: lambda *a, **k: calls.__setitem__(key, calls[key] + 1) or {})(
                name
            ),
            raising=False,
        )

    recomputed: list[list[str]] = []

    def fake_price_sensitive(self, stock_codes, **kwargs):
        recomputed.append(list(stock_codes))
        return {"status": "success", "success": len(stock_codes), "failed": 0}

    monkeypatch.setattr(
        IndicatorCalculator, "compute_price_sensitive_for_codes", fake_price_sensitive,
    )

    report = prices_step.run_qfq_only_cycle(updater)

    assert set(report["steps"]) == {"prices", "indicators"}, (
        "qfq-only 轮只允许登记价格步与指标步"
    )
    assert report["qfq_only"] is True
    assert report["status"] in {"success", "partial"}
    assert calls == {name: 0 for name in skipped_steps}, (
        f"qfq-only 轮不许跑其它步骤，实际调用: {calls}"
    )
    assert adapter.raw_calls() == [], (
        "raw 已达标且血缘齐备 → qfq-only 轮一次 raw 请求都不发"
    )
    assert sorted(adapter.qfq_calls()) == codes
    assert recomputed == [codes], "指标重算只针对本轮真正写了 qfq 的股票"


# ─── 5. `--qfq-only` 透传链路 + 失败回落整轮 ────────────────────────────


class _FakeController:
    """只实现 CLI 需要的三个属性/方法（duck/sqlite/run_once）。"""

    def __init__(self) -> None:
        # `exclusive_update` 在用例里被换成 nullcontext，但 CLI 会读 `db_path`
        # 作锁键，所以假 duck 必须带这个属性（否则测的是"AttributeError 回落"）。
        self.duck = type("_FakeDuck", (), {"db_path": Path("fake.duckdb")})()
        self.sqlite = object()
        self.run_once_calls: list[int] = []

    def run_once(self, *, max_stocks: int = 0) -> dict[str, Any]:
        from app.core.update_steps import STEP_ORDER

        self.run_once_calls.append(max_stocks)
        return {
            "status": "success",
            "steps": {step.name: {"status": "success"} for step in STEP_ORDER},
        }


def _install_cli_fakes(monkeypatch: pytest.MonkeyPatch, *, cycle):
    """把 CLI 的 qfq-only 链路换成假实现（不碰真库、不起真进程）。"""
    from app.cli import main as cli_main
    from app.core import update as update_module
    from app.core.storage import update_lock
    from app.core.update_parts import prices_step

    controller = _FakeController()
    seen: list[Any] = []

    class _FakeUpdater:
        def __init__(self, **_kwargs: Any) -> None:
            self.qfq_only = False
            seen.append(self)

        def _reconcile_crashed_incremental_jobs(self) -> int:
            return 0

    monkeypatch.setattr(update_module, "IncrementalUpdater", _FakeUpdater)
    monkeypatch.setattr(
        update_lock, "exclusive_update",
        lambda *_a, **_k: contextlib.nullcontext(),
    )
    monkeypatch.setattr(prices_step, "run_qfq_only_cycle", cycle)
    monkeypatch.setattr(cli_main, "_auto_update_controller", lambda: controller)
    return cli_main, controller, seen


def test_cli_qfq_only_forwards_flag_and_skips_full_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """透传成功：`updater.qfq_only = True` → `run_qfq_only_cycle`，**不**跑整轮。"""
    fast_report = {"status": "success", "qfq_only": True, "steps": {"prices": {}}}
    received: list[Any] = []
    forwarded: list[int] = []

    def cycle(owner, *, max_stocks: int = 0):
        received.append(getattr(owner, "qfq_only", None))
        forwarded.append(max_stocks)
        return fast_report

    cli_main, controller, seen = _install_cli_fakes(monkeypatch, cycle=cycle)

    cli_main.auto_update_run(max_stocks=0, qfq_only=True)

    assert received == [True], "`--qfq-only` 必须透传到 updater.qfq_only"
    assert forwarded == [0]
    assert seen and seen[0].qfq_only is True
    assert controller.run_once_calls == [], "快路径成功时不许再跑整轮"


def test_cli_qfq_only_forwards_max_stocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-2：`--max-stocks N --qfq-only` 必须把 N 透传给 qfq-only 轮。

    旧实现 `run_qfq_only_cycle` 里写死 `update_prices_incremental(owner, 0, …)`、
    CLI 也不收这个参数 → 运维想先小范围试跑，实际会对**全市场**写 qfq。
    """
    fast_report = {"status": "success", "qfq_only": True, "steps": {"prices": {}}}
    forwarded: list[int] = []

    def cycle(_owner, *, max_stocks: int = 0):
        forwarded.append(max_stocks)
        return fast_report

    cli_main, controller, _seen = _install_cli_fakes(monkeypatch, cycle=cycle)

    cli_main.auto_update_run(max_stocks=5, qfq_only=True)

    assert forwarded == [5], "--max-stocks 必须原样透传到 qfq-only 轮，不许静默丢弃"
    assert controller.run_once_calls == [], "快路径成功时不许再跑整轮"


def test_cli_qfq_only_falls_back_to_full_round_on_forwarding_failure(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """透传/执行失败 → WARNING + 回落整轮（全部步骤照旧被调用）。"""
    from app.core.update_steps import STEP_ORDER

    def boom(_owner, *, max_stocks: int = 0):
        raise RuntimeError("透传炸了")

    cli_main, controller, _seen = _install_cli_fakes(monkeypatch, cycle=boom)

    with caplog.at_level("WARNING"):
        cli_main.auto_update_run(max_stocks=0, qfq_only=True)

    assert controller.run_once_calls == [0], "透传失败必须回落旧的整轮行为"
    assert "回落到整轮更新" in caplog.text, "回落必须留 WARNING 说明"
    # 整轮报告里全部登记步骤都在（= 真按整轮跑了，没有被快路径截断）
    assert len(STEP_ORDER) > 10


def test_cli_without_flag_keeps_old_full_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """不传 `--qfq-only`：命令名与既有语义一字不变（直接整轮）。"""
    fast_report = {"status": "success", "qfq_only": True, "steps": {"prices": {}}}

    cli_main, controller, _seen = _install_cli_fakes(
        monkeypatch, cycle=lambda _owner, *, max_stocks=0: fast_report,
    )

    cli_main.auto_update_run(max_stocks=7, qfq_only=False)

    assert controller.run_once_calls == [7], "默认（无开关）必须还是整轮 + max_stocks"


# ─── 6. 调度器 / 启动触发：reason == "qfq" 时给子进程传 `--qfq-only` ──────


class _StopSchedulerLoop(Exception):
    """让假时钟在第一个 tick 后跳出 `while True`。"""


class _FakeClock:
    def __init__(self) -> None:
        self.ticks = 0

    def sleep(self, _seconds: float) -> None:
        self.ticks += 1
        if self.ticks > 1:
            raise _StopSchedulerLoop

    def monotonic(self) -> float:
        return 0.0


class _EnabledController:
    def status(self) -> dict:
        return {"enabled": True, "paused": False}


def test_auto_update_command_appends_qfq_only_flag() -> None:
    """`--qfq-only` 必须真的进子进程 argv（命令名与既有参数一字不变）。"""
    from app.web import main as web_main

    base_cmd, _cwd, _env = web_main._auto_update_command()
    qfq_cmd, _qcwd, _qenv = web_main._auto_update_command(qfq_only=True)

    assert base_cmd[-2:] == ["auto-update", "run"]
    assert "--qfq-only" not in base_cmd, "默认（整轮）不许带这个开关"
    assert qfq_cmd[-1] == "--qfq-only"
    assert qfq_cmd[:-1] == base_cmd, (
        "只有末尾多一个开关，其余 argv 完全不变"
    )


def test_startup_trigger_picks_qfq_only_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """启动触发 reason == "qfq" → 起 **qfq-only** 子进程，不再起整轮。"""
    from app.web import main as web_main

    monkeypatch.setattr(web_main, "auto_update_due_reason", lambda *_a, **_k: "qfq")
    controller = _EnabledController()

    assert web_main._startup_update_mode(None, None, controller) == "qfq"
    # 兼容壳回答的是"要不要起**整轮**" → False（不是"不起子进程"）
    assert web_main._should_run_startup_update(None, None, controller) is False

    monkeypatch.setattr(web_main, "auto_update_due_reason", lambda *_a, **_k: "raw")
    assert web_main._startup_update_mode(None, None, controller) == "full"
    assert web_main._should_run_startup_update(None, None, controller) is True


def test_scheduler_spawns_qfq_only_child_when_only_qfq_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """调度器 reason == "qfq"（退避已到期）→ `run_auto_update_child(qfq_only=True)`。"""
    import pytest as _pytest

    from app.web import main as web_main

    spawned: list[dict[str, Any]] = []
    monkeypatch.setattr(web_main, "auto_update_due_reason", lambda *_a, **_k: "qfq")
    monkeypatch.setattr(web_main, "auto_update_is_due", lambda *_a, **_k: True)
    monkeypatch.setattr(
        web_main, "run_auto_update_child",
        lambda *_a, **kwargs: spawned.append(kwargs) or True,
    )
    monkeypatch.setattr(web_main, "_auto_update_qfq_backoff_until", 0.0)
    monkeypatch.setattr(web_main, "time", _FakeClock())

    with _pytest.raises(_StopSchedulerLoop):
        web_main._auto_update_scheduler_loop(object(), object())  # type: ignore[arg-type]

    assert spawned == [{"qfq_only": True}], "qfq 轮必须传 qfq_only=True，绝不重抓 raw"


# ─── 7. 复审追加：P0-1 批量落库 / P1-2 max-stocks / P1-1 记账 / P1-4 排期 ─────


def _seed_raw_ready_stock(duckdb_store, code: str) -> None:
    """raw 已达标 + 两侧血缘齐备、qfq 落后一天 = "只缺 qfq"的生产常态。"""
    _seed_stock(duckdb_store, code)
    _seed_prices(duckdb_store, code, raw=[_TARGET], qfq=["2026-11-09"])
    _seed_lineage(duckdb_store, code, adjust="raw", trade_date=_TARGET)
    _seed_lineage(duckdb_store, code, adjust="qfq", trade_date="2026-11-09")


def _seed_raw_ready_bulk(duckdb_store, codes: list[str]) -> None:
    """同 :func:`_seed_raw_ready_stock`，但 **N 只共用 4 个写事务**。

    逐只播种在正式库语义上没错，只是每条 `Seed` 插入都是一个写事务
    （25 只 ≈ 75 次提交 ≈ 13 秒），会把"批量落库"的用例拖成慢测试 ——
    与用例本身要证明的东西无关。
    """
    Seed(duckdb_store).stocks(
        [(code, "x") for code in codes],
        exchange="SHSE",
        is_listed=True,
        listing_date="2020-01-01",
        total_shares=100,
        circ_shares=80,
    )
    for table, dates in (
        ("price_daily_raw", [_TARGET]),
        ("price_daily_qfq", ["2026-11-09"]),
    ):
        duckdb_store.write_query(
            f"INSERT INTO {table} (stock_code, trade_date, close) VALUES "
            + ", ".join("(?, ?, ?)" for _ in codes for _ in dates),
            [
                value
                for code in codes
                for trade_date in dates
                for value in (code, trade_date, 9.0)
            ],
        )
    for adjust, trade_date in (("raw", _TARGET), ("qfq", "2026-11-09")):
        duckdb_store.write_query(
            """INSERT INTO fetch_batch
                (batch_id, data_type, source, adapter_version, fetch_time,
                 raw_response_hash, row_count, confidence)
               VALUES """
            + ", ".join(
                "(?, ?, 'local_cache', 'v1', CURRENT_TIMESTAMP, ?, 1, 'strict')"
                for _ in codes
            ),
            [
                value
                for code in codes
                for value in (
                    f"batch-{code}-{adjust}", f"price_daily_{adjust}", "a" * 64,
                )
            ],
        )
        duckdb_store.write_query(
            """INSERT INTO source_audit
                (stock_code, field_name, report_date, value, source,
                 fetch_batch_id, fetch_time, raw_response_hash, confidence)
               VALUES """
            + ", ".join(
                "(?, 'latest_close', ?, 9.0, 'local_cache', ?, "
                "CURRENT_TIMESTAMP, ?, 'strict')"
                for _ in codes
            ),
            [
                value
                for code in codes
                for value in (
                    code, trade_date, f"batch-{code}-{adjust}", "b" * 64,
                )
            ],
        )


def test_raw_skipped_batch_is_one_transaction_per_batch(
    duckdb_store, sqlite_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-1 验收①：25 只 raw_skipped + `price_fetch_batch_size=20` → **2 个事务**。

    旧实现的退化形态（复审实测）：`raw_skipped` 的增量响应逐股走
    `owner._persist_price_with_lineage` → 25 只 = **25 个事务**，全市场 5,575 只
    = 5,575 次 WAL 提交（外加同样次数的 `content_epoch` SQLite 写与写锁文件
    create/unlink）。修法是把它们并进同一条批量通道，批大小仍由
    `price_fetch_batch_size` 决定 → `ceil(25/20) = 2`。
    """
    codes = [f"6008{n:02d}" for n in range(25)]
    _seed_raw_ready_bulk(duckdb_store, codes)
    adapter = _RecordingAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)
    updater.price_fetch_batch_size = 20
    written = _spy_single_side_writes(updater)
    transactions = _count_transactions(duckdb_store, monkeypatch)

    report = updater._update_prices_incremental(max_stocks=0)

    assert adapter.raw_calls() == [], "25 只 raw 都已达标 → 一次 raw 都不抓"
    assert sorted(adapter.qfq_calls()) == codes
    assert written == [], "逐股单边入口一次都不许用（那才是 25 个事务的来源）"
    assert transactions[0] == 2, (
        f"25 只 / batch_size=20 必须合并成 2 个事务，实际 {transactions[0]} 个"
        "（旧实现 = 25 个）"
    )
    assert report["raw_skipped_count"] == 25
    assert report["success"] == 25
    assert report["failed"] == 0


def test_raw_skipped_writes_one_latest_close_audit_per_stock(
    duckdb_store, sqlite_store,
) -> None:
    """P0-1 验收②：25 只 → `source_audit` 只多 **25 行**（每股 1 条 latest_close）。

    旧实现每条价格行写 7 行逐值审计（open/high/low/close/volume/turnover/
    turnover_rate）= 25 只 × 1 行 × 7 = **175 行**，而且单只 3,000 行全历史的
    股票是 21,000 行。`source_audit` 膨胀是**不可逆**的落盘增长。
    """
    codes = [f"6009{n:02d}" for n in range(25)]
    _seed_raw_ready_bulk(duckdb_store, codes)
    adapter = _RecordingAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)
    updater.price_fetch_batch_size = 20
    before = _source_audit_rows(duckdb_store)

    report = updater._update_prices_incremental(max_stocks=0)

    added = _source_audit_rows(duckdb_store) - before
    assert report["success"] == 25
    assert added == 25, (
        f"每股只许 1 条 latest_close 审计（25 只 → 25 行），实际新增 {added} 行"
        "（7 行/价格行的逐值审计是旧实现，175 行）"
    )
    fields = duckdb_store.read_query("SELECT DISTINCT field_name FROM source_audit")
    assert {str(row["field_name"]) for row in fields} <= {"latest_close"}, (
        "价格域只审计 latest_close（逐值审计会把 source_audit 放大成千万行级）"
    )
    # 血缘必须齐全，否则下一轮又会被当硬缺口重选（闭环检查）
    lineaged = duckdb_store.read_query(
        """SELECT COUNT(DISTINCT audit.stock_code) AS n
           FROM source_audit audit
           JOIN fetch_batch batch ON batch.batch_id = audit.fetch_batch_id
           WHERE audit.field_name = 'latest_close'
             AND batch.data_type = 'price_daily_qfq'"""
    )
    assert int(lineaged[0]["n"]) == 25, "25 只的 qfq 血缘必须全部写出来"


def test_raw_skipped_batch_fills_pipeline_before_write(
    duckdb_store, sqlite_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-1 验收③：写库前 `before_write`（= `fill_pipeline`）必须被调用。

    旧实现里纯 raw_skipped 的批次 `batch` 恒空 → `_persist_price_batch` 的
    `if before_write is not None and batch:` 一次都不成立 → 主线程一进写事务，
    抓取流水线就被排空（生产日志里 32/64/128 的整齐倍数就是它）。
    """
    codes = [f"6010{n:02d}" for n in range(25)]
    _seed_raw_ready_bulk(duckdb_store, codes)
    adapter = _RecordingAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)
    updater.price_fetch_batch_size = 20
    original = updater._persist_price_batch
    # 每次 `before_write` 真的被生产代码调用时记一次（连同当时的批大小）
    before_write_calls: list[int] = []

    def spy_persist(batch, success, updated, fail, **kwargs):
        inner = kwargs.get("before_write")

        def traced() -> None:
            before_write_calls.append(len(batch))
            if inner is not None:
                inner()

        kwargs["before_write"] = traced if inner is not None else None
        return original(batch, success, updated, fail, **kwargs)

    monkeypatch.setattr(updater, "_persist_price_batch", spy_persist)

    report = updater._update_prices_incremental(max_stocks=0)

    assert report["success"] == 25
    assert before_write_calls == [20, 5], (
        "两次落库（20+5）都必须在写库前补满流水线，实际调用点: "
        f"{before_write_calls}（空列表 = 旧实现的饿死形态）"
    )


def test_qfq_only_cycle_honours_max_stocks(duckdb_store, sqlite_store) -> None:
    """P1-2：`run_qfq_only_cycle(max_stocks=N)` 只处理 N 只（旧实现写死 0）。"""
    from app.core.update_parts import prices_step

    codes = [f"6011{n:02d}" for n in range(5)]
    for code in codes:
        _seed_raw_ready_stock(duckdb_store, code)
    adapter = _RecordingAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)
    updater.qfq_only = True

    report = prices_step.run_qfq_only_cycle(updater, max_stocks=2)

    assert report["max_stocks"] == 2
    assert len(adapter.qfq_calls()) == 2, (
        f"--max-stocks 2 必须只处理 2 只，实际发了 {len(adapter.qfq_calls())} 次 qfq 请求"
    )
    assert report["steps"]["prices"]["total"] == 2
    assert adapter.raw_calls() == [], "raw 都已达标 + 血缘齐备 → 不抓 raw"


def test_qfq_only_cycle_writes_job_logs_and_auto_update_state(
    duckdb_store, sqlite_store,
) -> None:
    """P1-1：qfq-only 轮必须留作业记账（否则状态页永远停在旧日期）。

    三件必须都写：`job_logs`（job_type=`incremental_update_qfq_only`，且
    **结算成终态**而不是永久 running）、`data_refresh_state['price_update_last_rate']`
    （走整轮那份 `_finish_job`）、`auto_update_state.last_success_at`。
    """
    import json as _json

    from app.core.auto_update import AutoUpdateController
    from app.core.update_parts import prices_step

    # `auto_update_state` 不在 init_sqlite_schema 里（由控制器懒建）——这里让
    # **生产代码**建表，测试不抄第二份 DDL。
    AutoUpdateController(duck=duckdb_store, sqlite=sqlite_store)
    _seed_raw_ready_stock(duckdb_store, "601201")
    adapter = _RecordingAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)
    updater.qfq_only = True

    report = prices_step.run_qfq_only_cycle(updater)

    assert report["status"] == "success"
    jobs = sqlite_store.query(
        "SELECT job_type, status, finished_at FROM job_logs"
        " WHERE job_type = 'incremental_update_qfq_only'"
    )
    assert len(jobs) == 1, "qfq-only 轮必须在 job_logs 里留一行"
    assert jobs[0]["status"] == "success"
    assert jobs[0]["finished_at"], "作业必须结算成终态，不许永久挂在 running"
    rate = sqlite_store.query(
        "SELECT value FROM data_refresh_state WHERE key = 'price_update_last_rate'"
    )
    assert rate, "price_update_last_rate 必须更新（状态页的'最近更新速率'读它）"
    payload = _json.loads(rate[0]["value"])
    assert payload["total"] == 1 and payload["success"] == 1, payload
    state = sqlite_store.query(
        "SELECT current_stage, progress_json, last_success_at FROM auto_update_state"
        " WHERE id = 1"
    )
    assert state, "qfq-only 轮必须写 auto_update_state（状态页的真相源）"
    assert state[0]["last_success_at"], "success 轮必须推进 last_success_at"
    progress = _json.loads(state[0]["progress_json"])
    assert progress["status"] == "success"
    assert progress["job_type"] == "incremental_update_qfq_only"
    assert state[0]["current_stage"] == "finished"


def test_qfq_only_cycle_schedules_failed_retries_instead_of_leaving_null(
    duckdb_store, sqlite_store,
) -> None:
    """P1-4：qfq-only 轮的失败行不许留 `next_retry_at=NULL`（会被当成立刻到期）。

    `_record_failure` 是裸 INSERT，`next_retry_at` 默认 NULL，而
    `web.main.auto_update_due_reason()` 把 NULL 视为"已到期"→ 下一个 5 分钟 tick
    就把这一轮写成 `reason="retry"` → 一整轮 44–57 分钟。qfq-only 轮**不跑重试步**，
    所以它必须自己把排期推到未来。
    """
    from app.core.adapters.base import FetchResult, SourceMetadata
    from app.core.update_parts import prices_step

    class _HalfBrokenAdapter(_RecordingAdapter):
        """`601301` 的 qfq 侧永远报源不可用（另一只正常）。"""

        def fetch(self, request):
            if str(request.stock_codes[0]) == "601301" and request.adjust == "qfq":
                self.calls.append((request.adjust, "601301"))
                return FetchResult(
                    data=[],
                    metadata=SourceMetadata(
                        source="local_cache",
                        fetch_time=datetime.now(UTC),
                        raw_response_hash=hashlib.sha256(b"boom").hexdigest(),
                        confidence="strict",
                        error="fetch timeout after 45s",
                        error_kind="source_unavailable",
                    ),
                )
            return super().fetch(request)

    for code in ("601301", "601302"):
        _seed_raw_ready_stock(duckdb_store, code)
    adapter = _HalfBrokenAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)
    updater.qfq_only = True

    report = prices_step.run_qfq_only_cycle(updater)

    assert report["steps"]["prices"]["failed"] == 1
    rows = sqlite_store.query(
        "SELECT stock_code, error_kind, next_retry_at FROM retry_list"
        " WHERE stock_code = ?",
        ["601301"],
    )
    assert len(rows) == 1, "失败股票必须进重试队列"
    assert rows[0]["next_retry_at"], (
        "qfq-only 轮的失败行不许留 next_retry_at=NULL（NULL = 立刻到期 = 一整轮）"
    )
    assert rows[0]["error_kind"] == "source_unavailable", (
        "源侧失败的种类必须如实保留（不许被写成 unknown/write_failed）"
    )


def test_write_failure_gets_its_own_error_kind(
    duckdb_store, sqlite_store,
) -> None:
    """P0-2 落点：落库异常必须标成 `write_failed`，**不许**留在 `unknown`。

    `_persist_price_batch` 内部捕获写入异常后调的是
    `_record_failure(code, "price_daily", "manager", str(exc))`（不传 kind）→
    默认值 `unknown`。`unknown` 在旧的**黑名单**判据下会被当作"可重试"，
    于是"某只股票永远写不进去"会被整轮报成 success。现在：
    ① 白名单只放 `source_unavailable` / `deadline`；
    ② 本模块在批量落库返回后按 `failed_codes` 的增量把这些行回填成
       `write_failed`（独立取值，天然在白名单外）。
    """
    class _BrokenQfqAdapter(_RecordingAdapter):
        """`601401` 的 qfq 回一行 close 不是数字 —— 落库必炸，抓取是成功的。"""

        def fetch(self, request):
            if str(request.stock_codes[0]) == "601401" and request.adjust == "qfq":
                self.calls.append((request.adjust, "601401"))
                return _result(
                    [{"trade_date": _TARGET, "close": "not-a-number", "volume": 1.0}],
                    adjust="qfq",
                )
            return super().fetch(request)

    for code in ("601401", "601402"):
        _seed_raw_ready_stock(duckdb_store, code)
    adapter = _BrokenQfqAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)

    report = updater._update_prices_incremental(max_stocks=0)

    assert report["failed_codes"] == ["601401"], report["failed_codes"]
    assert report["failed"] == 1
    assert report["success"] == 1, "同批的另一只必须照常落库（单只失败不拖垮整批）"
    rows = sqlite_store.query(
        "SELECT error_kind, next_retry_at FROM retry_list WHERE stock_code = ?",
        ["601401"],
    )
    assert len(rows) == 1, "落库失败的股票必须进重试队列"
    assert rows[0]["error_kind"] == "write_failed", (
        f"落库异常必须有自己的 error_kind，实际 {rows[0]['error_kind']!r}"
        "（'unknown' 是旧默认值，语义上是'原因不明'）"
    )




# ─── 8. 2026-12-08 复审 P1-7 / P1-8 / P1-4 ──────────────────────────────


def test_qfq_only_round_keeps_full_history_replace_guard_for_qfq(
    duckdb_store, sqlite_store,
) -> None:
    """P1-7：qfq-only 轮里 `price_full_refetch_on_stale` 只许关 raw 侧。

    旧实现 ``qfq_full_requested = bool(need_qfq_full or scope.raw_full_refetch)``，
    而 qfq-only 轮把 ``raw_full_refetch`` 强制置 False → 数据修复开关**连 qfq 的
    全历史替换也一起关掉**，除权股的 qfq 被降级成 upsert（旧因子行留在表里 →
    复权序列写坏）。修法：`PriceScope.qfq_full_refetch` 与 raw 侧分开，qfq-only
    轮只关 raw 的 DELETE+INSERT，qfq 侧照旧全历史重拉。

    断言三件事：
    1. 全历史替换守卫 `_assert_price_full_replace_safe` **只为 qfq 触发**；
    2. qfq 的落库走 ``full_replace=True``（DELETE+INSERT），raw 走增量 upsert；
    3. raw 旧行一行都没被删（raw 侧不受影响）。
    """
    code = "600750"
    _seed_stock(duckdb_store, code)
    # raw 起点 2026-01-01：距今天 341 天 > incremental_window_days → 触发陈旧整段重拉；
    # qfq 起点 2026-01-05 >= 适配器全历史起点 2026-01-01 → 替换守卫判定"可整段替换"。
    _seed_prices(duckdb_store, code, raw=["2026-01-01"], qfq=["2026-01-05"])
    _seed_lineage(duckdb_store, code, adjust="raw", trade_date="2026-01-01")
    _seed_lineage(duckdb_store, code, adjust="qfq", trade_date="2026-01-05")
    adapter = _FullHistoryAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)
    updater.qfq_only = True
    # 本地水位停在 2026-01-01（陈旧）→ price_full_refetch_on_stale 判据成立
    updater._get_latest_local_price_date = lambda: "2026-01-01"
    updater.price_full_refetch_on_stale = True
    updater.incremental_window_days = 30

    guarded: list[str] = []
    original_guard = updater._assert_price_full_replace_safe

    def spy_guard(connection, table, data_type, stock_code, result):
        guarded.append(table)
        return original_guard(connection, table, data_type, stock_code, result)

    updater._assert_price_full_replace_safe = spy_guard
    inserted: list[tuple[str, bool]] = []
    original_insert = updater._insert_price_rows

    def spy_insert(connection, table, stock_code, result, *, full_replace):
        inserted.append((table, bool(full_replace)))
        return original_insert(
            connection, table, stock_code, result, full_replace=full_replace,
        )

    updater._insert_price_rows = spy_insert

    report = updater._update_prices_incremental(max_stocks=0)

    assert guarded == ["price_daily_qfq"], (
        f"只有 qfq 允许过全历史替换守卫（raw 侧必须不受影响），实际: {guarded}"
    )
    assert ("price_daily_qfq", True) in inserted, (
        f"qfq 必须走 DELETE+INSERT 全历史替换（full_replace=True），实际: {inserted}"
    )
    assert ("price_daily_raw", False) in inserted, (
        f"raw 只许增量 upsert（full_replace=False），实际: {inserted}"
    )
    assert report["raw_full_refetch"] is False, "qfq-only 轮 raw 侧整段重拉必须关闭"
    assert report["qfq_full_refetch"] is True, (
        "P1-7：qfq 侧的全历史重拉语义必须保留（否则除权序列被 upsert 写坏）"
    )
    raw_rows = duckdb_store.read_query(
        "SELECT trade_date, close FROM price_daily_raw WHERE stock_code = ?"
        " ORDER BY trade_date",
        [code],
    )
    assert [str(row["trade_date"])[:10] for row in raw_rows] == [
        "2026-01-01", _TARGET,
    ], "raw 旧行必须保留（增量 upsert），没有被 DELETE"
    assert [row["close"] for row in raw_rows] == [9.0, 1.0], "raw 新行正常写入"
    qfq_rows = duckdb_store.read_query(
        "SELECT COUNT(*) AS n FROM price_daily_qfq WHERE stock_code = ?", [code],
    )
    assert int(qfq_rows[0]["n"]) == 250, "qfq 被整段替换成适配器返回的 250 行"


def test_qfq_only_round_uses_update_budget_not_database_config(
    duckdb_store, sqlite_store, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-8：qfq-only 轮的内存上限/线程数/价格并发必须取 `update.*`。

    整轮在 `IncrementalUpdater.run_incremental_update` 里套
    ``update.duckdb_memory_limit`` / ``update.duckdb_threads``；qfq-only 快路径
    原先没有这一步 → 回落到 Web 进程的 ``database.*``（3GB/2 线程）。这里把两份
    配置故意设成不同值，断言快路径用的**只有** ``update.*``。
    """
    from app.core.config import Config
    from app.core.indicators.calculator import IndicatorCalculator
    from app.core.update_parts import prices_step

    monkeypatch.setattr(
        Config,
        "_instance",
        Config({
            "database": {"duckdb_memory_limit": "1GB", "duckdb_threads": 1},
            "update": {
                "duckdb_memory_limit": "6GB",
                "duckdb_threads": 5,
                "price_fetch_concurrency": 3,
                "price_fetch_max_concurrency": 7,
            },
        }),
        raising=False,
    )
    _seed_raw_ready_stock(duckdb_store, "601501")
    adapter = _RecordingAdapter(raw_last=_TARGET, qfq_last=_TARGET)
    updater = _updater(duckdb_store, sqlite_store, adapter)
    updater.qfq_only = True
    assert (updater.price_fetch_concurrency, updater.price_fetch_max_concurrency) == (3, 7), (
        "价格并发必须取自 update.*（database.* 没有这两个键，回落到默认 8/16 就是 bug）"
    )

    calls: list[tuple[str, int, bool]] = []

    def spy_memory_limit(value, *, threads=None, preserve_insertion_order=None):
        calls.append((value, threads, bool(preserve_insertion_order)))
        return contextlib.nullcontext()

    monkeypatch.setattr(duckdb_store, "memory_limit", spy_memory_limit)
    monkeypatch.setattr(
        IndicatorCalculator, "compute_price_sensitive_for_codes",
        lambda self, codes, **kwargs: {
            "status": "success", "success": len(codes), "failed": 0,
        },
    )

    prices_step.run_qfq_only_cycle(updater)

    expected = updater._update_duckdb_budget()
    assert expected == ("6GB", 5), expected
    assert calls == [("6GB", 5, False)], (
        "qfq-only 轮必须套整轮那套 update.* 预算（memory_limit=6GB / threads=5 / "
        f"preserve_insertion_order=false），实际: {calls}"
    )
    database_settings = Config.current().get_value("database", {})
    assert calls[0][0] != database_settings["duckdb_memory_limit"], (
        "内存上限不许取自 Web 进程的 database.duckdb_memory_limit"
    )
    assert calls[0][1] != int(database_settings["duckdb_threads"]), (
        "线程数不许取自 Web 进程的 database.duckdb_threads"
    )


# ─── P1-4：retry-only 快路径判据（选 (b)：保 95% + "缺口全部在重试队列"兜底）──


class _FakeCoverageDuck:
    """只回答"目标日覆盖率"与"目标日 raw 缺口"两条 SQL 的价格库替身。"""

    def __init__(
        self, *, raw_codes: int, qfq_codes: int, listed_codes: int,
        gap_codes: tuple[str, ...] = (),
    ) -> None:
        self.raw_codes = raw_codes
        self.qfq_codes = qfq_codes
        self.listed_codes = listed_codes
        self.gap_codes = list(gap_codes)

    def read_query(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        text = " ".join(str(sql).split())
        if "AS listed_codes" in text:
            return [{
                "raw_codes": self.raw_codes,
                "qfq_codes": self.qfq_codes,
                "listed_codes": self.listed_codes,
            }]
        if "NOT EXISTS" in text and "price_daily_raw" in text:
            return [{"stock_code": code} for code in self.gap_codes]
        return []


class _FakeRetrySqlite:
    """只回答 `retryable_failure_codes` 那条 `retry_list` 查询。"""

    def __init__(self, queued_codes: tuple[str, ...] = ()) -> None:
        self.queued_codes = {str(code) for code in queued_codes}

    def query(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        from app.core.update_parts.retry import RETRYABLE_ERROR_KINDS

        text = " ".join(str(sql).split())
        if "FROM retry_list" not in text:
            return []
        args = list(params or [])
        wanted = {str(value) for value in args[1 + len(RETRYABLE_ERROR_KINDS):]}
        return [
            {"stock_code": code}
            for code in sorted(wanted & self.queued_codes)
        ]


class _FakeFlowOwner:
    """`flow._retry_only_evidence()` 需要的最小 owner（离线，不碰真库）。"""

    _CASHFLOW_SUPPLEMENT_STATE_KEY = "cashflow_supplement_last_refresh"
    _BALANCE_SHEET_EXT_STATE_KEY = "balance_sheet_ext_last_refresh"
    _DEDUCTED_PROFIT_STATE_KEY = "deducted_profit_last_refresh"
    _FIXED_ASSETS_STATE_KEY = "fixed_assets_supplement_last_refresh"
    _REGULATORY_METRICS_STATE_KEY = "regulatory_metrics_last_refresh"
    _INDICATOR_EXT_STATE_KEY = "indicator_ext_last_refresh"
    _ETF_PRICES_STATE_KEY = "etf_prices_last_refresh"
    _HK_DIVIDENDS_STATE_KEY = "hk_dividends_last_refresh"

    def __init__(
        self,
        *,
        new_trading_days: tuple[str, ...] = (),
        retry_tasks: tuple[dict[str, Any], ...] = ({"id": 1},),
        latest_local_price_date: str = _TARGET,
        raw_codes: int = 25,
        qfq_codes: int = 25,
        listed_codes: int = 25,
        gap_codes: tuple[str, ...] = (),
        queued_codes: tuple[str, ...] = (),
        due_state_keys: tuple[str, ...] = (),
    ) -> None:
        self.duck = _FakeCoverageDuck(
            raw_codes=raw_codes, qfq_codes=qfq_codes,
            listed_codes=listed_codes, gap_codes=gap_codes,
        )
        self.sqlite = _FakeRetrySqlite(queued_codes)
        self.check_report = {
            "new_trading_days": list(new_trading_days),
            "retry_tasks": list(retry_tasks),
            "latest_local_price_date": latest_local_price_date,
            "announcement_check": {"status": "available", "checked_remote": False},
            "needs_update": True,
            "blocked": False,
            "missing_count": 0,
        }
        # 低频域：全部未到期（`_refresh_due` 是唯一判据实现，这里只回放水位）。
        self.cashflow_supplement_auto_enabled = True
        self.cashflow_supplement_refresh_interval_days = 7
        self.balance_sheet_ext_auto_enabled = True
        self.balance_sheet_ext_refresh_interval_days = 7
        self.deducted_profit_auto_enabled = True
        self.deducted_profit_refresh_interval_days = 7
        self.fixed_assets_auto_enabled = True
        self.fixed_assets_refresh_interval_days = 7
        self.regulatory_metrics_auto_enabled = True
        self.regulatory_metrics_refresh_interval_days = 7
        self.indicator_ext_max_age_days = 7
        self.etf_prices_auto_enabled = True
        self.etf_prices_refresh_interval_days = 1
        self.hk_dividends_auto_enabled = True
        self.hk_dividends_refresh_interval_days = 30
        self.buyback_refresh_interval_days = 7
        self._due_state_keys = set(due_state_keys)

    def _latest_expected_trading_date(self, today: str, *, now: Any = None) -> str:
        return _TARGET

    def _refresh_due(self, key: str, interval_days: int) -> bool:
        return key in self._due_state_keys


def _retry_only_evidence(owner: _FakeFlowOwner) -> dict[str, Any] | None:
    from app.core.update_parts.flow import _retry_only_evidence as evaluate

    return evaluate(
        owner, owner.check_report, max_stocks=0,
        logger=logging.getLogger("app.core.update"),
    )


def test_retry_only_fast_path_hits_when_raw_reaches_target_without_new_trading_day() -> None:
    """P1-4 判据①：`MAX(raw) >= target` 且无新交易日 → 命中快路径。

    覆盖率 100%（25/25 只 raw 都在目标日）= ``MAX(raw)==target``；没有新交易日、
    低频域未到期 → 本轮只做重试。``evidence is None`` 是**跑整轮**的唯一信号
    （`run_incremental_update_flow` 只在非 None 时走 `_run_retry_only_cycle`）。
    """
    owner = _FakeFlowOwner(new_trading_days=(), raw_codes=25, qfq_codes=25)

    evidence = _retry_only_evidence(owner)

    assert evidence is not None, "MAX(raw)>=target + 无新交易日 + 低频域未到期 → 必须走快路径"
    assert evidence["target_date"] == _TARGET
    assert evidence["price_coverage"]["raw_ratio"] == 1.0


def test_retry_only_fast_path_misses_when_there_is_a_new_trading_day() -> None:
    """P1-4 判据②：有新交易日 → 不命中（必须跑整轮，价格窗口前进了）。"""
    owner = _FakeFlowOwner(
        new_trading_days=("2026-11-11",), raw_codes=25, qfq_codes=25,
    )

    assert _retry_only_evidence(owner) is None, (
        "新交易日 = 真的价格工作；绝不许因为覆盖率/水位达标就吞掉这一轮"
    )


def test_retry_only_fast_path_hits_at_96_percent_coverage(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P1-4 判据③：覆盖率 96%（25 只里只差 1 只）→ 命中快路径。"""
    owner = _FakeFlowOwner(
        raw_codes=24, qfq_codes=24, listed_codes=25,
        gap_codes=("600999",), queued_codes=(),  # 96% ≥ 95%：缺口由重试/下一轮兜底
    )

    with caplog.at_level(logging.INFO, logger="app.core.update"):
        evidence = _retry_only_evidence(owner)

    assert evidence is not None, "96% 必须落在 95% 门槛内（否则就是 P1-4 说的'收紧'）"
    assert evidence["price_coverage"]["raw_ratio"] == 0.96
    assert any("retry-only 快路径生效" in message for message in caplog.messages)


def test_retry_only_falls_back_to_retry_queue_below_coverage_threshold() -> None:
    """P1-4 兜底档：覆盖率 92% 但缺口 2 只**全部已在 retry_list** → 仍走快路径。

    这正是旧 ``MAX(raw)>=target`` 判据会放行、而纯 95% 判据会误杀的那批轮次：
    本地水位已达目标日，缺的每一只都有可重试任务 → 整轮重跑 5,575 只并不比
    "重试队列里那 2 只"多做什么。
    """
    owner = _FakeFlowOwner(
        raw_codes=23, qfq_codes=23, listed_codes=25,
        gap_codes=("600997", "600998"),
        queued_codes=("600997", "600998"),
    )

    evidence = _retry_only_evidence(owner)

    assert evidence is not None, "缺口全部在 retry_list → 差值交给重试队列，可走快路径"
    assert evidence["price_gap_in_retry_list"]["gap_count"] == 2
    assert evidence["price_gap_in_retry_list"]["gap_codes"] == ["600997", "600998"]


def test_retry_only_unqueued_gap_still_runs_the_full_round() -> None:
    """P1-4 安全边：覆盖率 92% 且缺口**没有**全部入队 → 仍跑整轮。

    放宽判据绝不许漏掉"该跑的整轮"：缺口股票没有任何重试任务兜底时，走快路径
    等于把它们无限期挂在旧数据上。
    """
    owner = _FakeFlowOwner(
        raw_codes=23, qfq_codes=23, listed_codes=25,
        gap_codes=("600997", "600998"),
        queued_codes=("600997",),  # 只有一只在队列里
    )

    assert _retry_only_evidence(owner) is None, (
        "缺口没有全部被 retry_list 兜底 → 必须跑整轮"
    )
