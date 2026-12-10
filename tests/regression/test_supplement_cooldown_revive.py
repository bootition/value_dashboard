"""补采失败冷却必须"真的到期" + 连续失败必须能降级（2026-12-05 线上 P0）。

事故现场（同一秒的两行日志）
--------------------------
    18:22:39  补采 balance_sheet_ext：102 只待补全部处于失败冷却，本轮跳过（不计为已追平）
    18:22:39  补采步骤 balance_sheet_ext: status=deferred targeted=0 updated=0
              failed=0 deferred=0 remaining=102

`remaining=102` 但 `targeted=0` ⇒ 冷却把整个域锁死，每轮 0 只更新、永远补不上。

根因（旧 `app/core/supplement.py`，修复前）
------------------------------------------
1. **自我续期**：`_record_attempts` 写的是 `attempts[code] = now.isoformat()` ——
   冷却态**只有一个时间戳、没有失败次数**。于是"源侧确实没有该期数据"的股票
   每 `retry_days` 到期被重抓一次、再把时间戳覆盖成 `now` ⇒ 下个窗口又从"现在"
   起算，队列永远排不空（`remaining=102` 恒定）。
2. **边界差一**：`_filter_cooldown` 用 `moment >= now - retry_days` 判"仍在冷却"，
   `last_attempt + retry_days == now`（到期那一刻）**仍被挡住**。
3. **没有出口**：全库没有"连续失败 N 次 → 永久不可得"的分支，抓 5 次和抓 50 次
   一样排队，因此既不会收敛、也**不可解释**（日志只有一句"全部处于失败冷却"，
   看不出每只失败几次、下次何时可试）。

修复后的策略在 `app/core/update_parts/supplement_cooldown.py`（纯函数，可喂时间）。
本文件钉死 5 条契约：

1. 冷却区间**下界/上界**：到期当天（`<=`）进队、差一秒不进；
2. 连续失败 `DEGRADE_AFTER` 次 → 降级 `permanently_unavailable`，不再进队、
   不再算 remaining，且"降级 M 只"日志**只在降级那一次**出现；
3. **自我续期回归**：失败写入不得把下次可试时刻推超过 `retry_days`
   （写的是真实尝试时刻，不是"现在 + 窗口"）；
4. **每轮上限**：200 只同时到期，本轮最多取 `max_stocks` 只（不放大请求量）；
5. **状态可解释**：`remaining = targeted + deferred + permanently_unavailable
   + 未到期`（四桶互斥；有批上限时再加 `batch_capped` 一项，见第 4 条）。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta

import pytest

from app.core import supplement as supplement_mod
from app.core.supplement import BALANCE_SHEET_EXT, SupplementFetcher
from app.core.update_parts.supplement_cooldown import CooldownPolicy
from tests.support.seed import Seed

#: 目标报告期（`balance_sheet_ext` 是 latest_period 判据：本源最新期 < 目标期即待补）。
PERIOD = "2026-09-30"
CODE = "600519"
#: 与 `update.supplement_degrade_after_failures` 的默认值一致。
DEGRADE_AFTER = 5
RETRY_DAYS = 7


# ─── 夹具 / 脚手架 ────────────────────────────────────────────────────


def _seed_pending(store, codes: Iterable[str] = (CODE,)) -> None:
    """造一批"已上市 + 有利润表 + 但没有任何 `balance_sheet_ext` 行"的股票。

    三表里只要有该股任何一行 income，`_pending_sql` 的 universe 就包含它；
    判据表 `balance_sheet_ext` 里没有行 ⇒ 本源最新报告期为空 ⇒ 必然待补。
    """
    codes = list(codes)
    with store.transaction() as conn:
        seed = Seed(store).join(conn)
        seed.stocks(
            [(code, code) for code in codes],
            exchange="SSE",
            listing_date="2015-01-05",
            is_listed=True,
            is_st=False,
            is_suspended=False,
        )
        for code in codes:
            seed.income(code, "2019-12-31", revenue=1.0)


@pytest.fixture
def clock(monkeypatch) -> dict[str, datetime]:
    """可推进的假时钟。

    冷却是否**真的到期**只能靠时间推进来证明（不能真等 7 天）。被测代码所有
    冷却读写都走 `app.core.supplement._utcnow()`，所以推进这一个字典即可。
    """
    state = {"now": datetime(2026, 12, 5, 18, 22, 39, tzinfo=UTC)}
    monkeypatch.setattr(supplement_mod, "_utcnow", lambda: state["now"])
    return state


@pytest.fixture
def no_network(monkeypatch) -> None:
    """取数层换成"永远失败"：源侧没有该期数据的那 102 只就是这种形态。"""

    def fake_fetch(self, spec, code, exchange, dates, **kwargs):  # noqa: ANN001, ARG001
        return []

    monkeypatch.setattr(SupplementFetcher, "_fetch_rows", fake_fetch)


def _fetcher(duckdb_store, sqlite_store) -> SupplementFetcher:
    return SupplementFetcher(duck=duckdb_store, sqlite=sqlite_store)


# ─── 1. 冷却区间的下界 / 上界 ─────────────────────────────────────────


def test_cooldown_enters_queue_exactly_when_it_expires(
    duckdb_store, sqlite_store, clock,
) -> None:
    """`last_attempt + cooldown <= now` 才进队：到期当天进队，差一秒不进。

    旧实现 `moment >= now - retry_days` 是 `>` 语义，到期那一刻仍判"在冷却"
    （窗口被悄悄拉长）——这条用例把边界钉在 `<=` 上。
    """
    _seed_pending(duckdb_store)
    fetcher = _fetcher(duckdb_store, sqlite_store)
    base = clock["now"]
    # 第 1 次失败 → 冷却 1 天（退避基数 1 天，上限 retry_days=1）
    fetcher._record_outcomes(
        BALANCE_SHEET_EXT, failed=[CODE], period=PERIOD, now=base,
        policy=CooldownPolicy(retry_days=1, degrade_after=DEGRADE_AFTER),
    )

    # 上界：还差 1 秒到期 → 不进队（但必须被记成"冷却中"，不能凭空消失）
    clock["now"] = base + timedelta(days=1) - timedelta(seconds=1)
    assert fetcher.pending_codes(BALANCE_SHEET_EXT, [PERIOD], retry_days=1) == []
    assert fetcher.last_cooldown_blocked == 1

    # 下界：恰好到期 → 必须重新进队
    clock["now"] = base + timedelta(days=1)
    assert [
        code for code, _exchange in
        fetcher.pending_codes(BALANCE_SHEET_EXT, [PERIOD], retry_days=1)
    ] == [CODE]


def test_cooldown_does_not_hold_a_stock_before_it_expires(
    duckdb_store, sqlite_store, clock,
) -> None:
    """未到期不进队（`targeted` 必须为 0，且理由是"全在冷却"而不是"没得补"）。"""
    _seed_pending(duckdb_store)
    fetcher = _fetcher(duckdb_store, sqlite_store)
    base = clock["now"]
    fetcher._record_outcomes(
        BALANCE_SHEET_EXT, failed=[CODE], period=PERIOD, now=base,
    )

    clock["now"] = base + timedelta(hours=12)
    report = fetcher.refresh(
        BALANCE_SHEET_EXT, periods=[PERIOD], max_stocks=10, retry_days=RETRY_DAYS,
    )
    assert report["status"] == "deferred"
    assert report["reason"] == "all_pending_in_cooldown"
    assert report["targeted"] == 0
    assert report["cooldown_blocked"] == 1
    assert report["remaining_pending"] == 1, "冷却中的仍算待补，不能被当成已追平"


# ─── 2. 连续失败 5 次 → 永久不可得 ────────────────────────────────────


def test_five_consecutive_failures_degrade_and_leave_remaining(
    duckdb_store, sqlite_store, clock, no_network, caplog,
) -> None:
    """连续失败 `DEGRADE_AFTER` 次 → `permanently_unavailable`：不进队、不算 remaining。

    并且"降级 M 只（连续失败≥5）"**只在降级那一次**打出来（后续轮次不再刷屏）。
    """
    caplog.set_level(logging.INFO, logger="app.core.supplement")
    _seed_pending(duckdb_store)
    fetcher = _fetcher(duckdb_store, sqlite_store)
    policy = CooldownPolicy(retry_days=RETRY_DAYS, degrade_after=DEGRADE_AFTER)

    reports = []
    for _round in range(DEGRADE_AFTER):
        report = fetcher.refresh(
            BALANCE_SHEET_EXT, periods=[PERIOD], max_stocks=10,
            retry_days=RETRY_DAYS,
        )
        reports.append(report)
        assert report["targeted"] == 1, report
        # 下一次失败只能发生在"到期那一刻"之后（冷却不是摆设）
        record = fetcher._load_attempts(BALANCE_SHEET_EXT)[CODE]
        clock["now"] = policy.next_attempt_at(record)

    last = reports[-1]
    assert last["degraded_this_round"] == 1, last
    assert last["permanently_unavailable_total"] == 1
    assert last["remaining_pending"] == 0, "降级后不得再算 remaining"

    # 第 6 轮：不再进队、不再降级、不再算 remaining
    clock["now"] += timedelta(days=1)
    after = fetcher.refresh(
        BALANCE_SHEET_EXT, periods=[PERIOD], max_stocks=10, retry_days=RETRY_DAYS,
    )
    assert after["targeted"] == 0
    assert after["reason"] == "no_pending_codes", after
    assert after["permanently_unavailable"] == 1
    assert after["permanently_unavailable_total"] == 1
    assert after["degraded_this_round"] == 0
    assert after["remaining_pending"] == 0, "永久不可得不得再把 remaining 顶在 >0"

    degrade_logs = [
        record.getMessage() for record in caplog.records
        if "降级" in record.getMessage() and "连续失败≥" in record.getMessage()
    ]
    assert len(degrade_logs) == 1, degrade_logs
    assert f"降级 1 只（连续失败≥{DEGRADE_AFTER}）" in degrade_logs[0]


def test_degradation_is_scoped_to_the_target_period(
    duckdb_store, sqlite_store, clock,
) -> None:
    """降级只对**当前目标期**有效：季报推进后必须复活，否则又是"永久补不上"。"""
    _seed_pending(duckdb_store)
    fetcher = _fetcher(duckdb_store, sqlite_store)
    base = clock["now"]
    policy = CooldownPolicy(retry_days=RETRY_DAYS, degrade_after=DEGRADE_AFTER)
    for _ in range(DEGRADE_AFTER):
        fetcher._record_outcomes(
            BALANCE_SHEET_EXT, failed=[CODE], period=PERIOD, now=base, policy=policy,
        )
    assert fetcher._load_attempts(BALANCE_SHEET_EXT)[CODE].degraded_at is not None
    assert fetcher.pending_codes(BALANCE_SHEET_EXT, [PERIOD], retry_days=RETRY_DAYS) == []

    # 目标期换成下一季 → 同一只股票重新进队（失败次数也重新起算）
    next_period = "2026-12-31"
    assert [
        code for code, _exchange in
        fetcher.pending_codes(BALANCE_SHEET_EXT, [next_period], retry_days=RETRY_DAYS)
    ] == [CODE]


# ─── 3. 自我续期回归 ─────────────────────────────────────────────────


def test_failure_never_pushes_next_attempt_beyond_retry_days(
    duckdb_store, sqlite_store, clock,
) -> None:
    """失败写入不得把下次可试时刻推超过 `retry_days`（自我续期的直接回归）。

    旧实现每次失败都写 `now`，而"窗口"又从 `now` 重新起算 —— 队列里永远有
    "刚失败过"的股票。修复后写的是**真实尝试时刻**，且退避天数恒
    `<= retry_days`（逐次变大，但封顶），所以窗口只会"到期 → 重试 → 到期"，
    连续失败到第 5 次就降级出队，不会无限续期。
    """
    _seed_pending(duckdb_store)
    fetcher = _fetcher(duckdb_store, sqlite_store)
    # 关掉降级，单看退避排期本身
    policy = CooldownPolicy(retry_days=RETRY_DAYS, degrade_after=99)
    waits: list[float] = []
    for expected_failures in range(1, 6):
        attempted_at = clock["now"]
        fetcher._record_outcomes(
            BALANCE_SHEET_EXT, failed=[CODE], period=PERIOD,
            now=attempted_at, policy=policy,
        )
        record = fetcher._load_attempts(BALANCE_SHEET_EXT)[CODE]
        assert record.failures == expected_failures
        # 写入的是真实尝试时刻，不是 "now + 冷却"
        assert record.last_attempt == attempted_at
        next_attempt = policy.next_attempt_at(record)
        assert next_attempt is not None
        wait = (next_attempt - record.last_attempt).total_seconds() / 86400
        waits.append(wait)
        assert wait <= RETRY_DAYS, "冷却不得被推超过 retry_days（自我续期）"
        clock["now"] = next_attempt
    # 逐次退避 + 上限：1, 2, 4, 7, 7 天
    assert waits == [1, 2, 4, RETRY_DAYS, RETRY_DAYS]


def test_success_clears_failures_but_keeps_a_short_cooldown(
    duckdb_store, sqlite_store, clock,
) -> None:
    """抓到数也必须留一次短冷却：否则"抓到行但没追平目标期"会变成每轮热重抓。

    `latest_period` 判据下"本轮抓到了行"≠"已追平"（源可能只回更老的期）。
    若成功就把账本删干净，这类股票会变成**每轮无冷却重抓** —— 反向的请求量
    放大（正是本次修复要避免的另一半）。
    """
    _seed_pending(duckdb_store)
    fetcher = _fetcher(duckdb_store, sqlite_store)
    base = clock["now"]
    fetcher._record_outcomes(BALANCE_SHEET_EXT, failed=[CODE], period=PERIOD, now=base)
    assert fetcher._load_attempts(BALANCE_SHEET_EXT)[CODE].failures == 1

    # 下一轮取到有效数值 → 失败次数必须清零
    clock["now"] = base + timedelta(days=1)
    fetcher._record_outcomes(
        BALANCE_SHEET_EXT, succeeded=[CODE], period=PERIOD, now=clock["now"],
    )
    record = fetcher._load_attempts(BALANCE_SHEET_EXT)[CODE]
    assert record.failures == 0, "成功必须清零，否则偶发失败会攒成误降级"
    assert record.last_attempt == clock["now"]

    # 但本轮之后仍在冷却里：不会下一轮又抓一次（不放大请求量）
    assert fetcher.pending_codes(BALANCE_SHEET_EXT, [PERIOD], retry_days=RETRY_DAYS) == []
    assert fetcher.last_cooldown_blocked == 1


# ─── 4. 每轮上限（不放大请求量）──────────────────────────────────────


def test_round_cap_limits_how_many_cooled_stocks_revive(
    duckdb_store, sqlite_store, clock, no_network,
) -> None:
    """200 只同时到期，本轮最多取既有批上限（`max_stocks`）——不放大请求量。"""
    codes = [f"600{index:03d}" for index in range(200)]
    _seed_pending(duckdb_store, codes)
    fetcher = _fetcher(duckdb_store, sqlite_store)

    report = fetcher.refresh(
        BALANCE_SHEET_EXT, periods=[PERIOD], max_stocks=100, retry_days=RETRY_DAYS,
    )

    assert report["pending_total"] == 200
    assert report["targeted"] == 100, "到期 200 只也只能抓批上限 100 只"
    assert report["batch_capped"] == 100
    assert report["cooldown_blocked"] == 0
    assert report["permanently_unavailable"] == 0
    # 四桶 + 被上限挡下的那部分 = 本轮开始时的待补总数
    assert (
        report["targeted"] + report["batch_capped"]
        + report["cooldown_blocked"] + report["permanently_unavailable"]
    ) == report["pending_total"]
    # 200 只**全都**还留着：本轮抓过的 100 只失败后进冷却，另外 100 只连队都没进。
    # 谁都不许"消失" —— 否则 `remaining` 会凭空归零、水位被误推进。
    assert report["remaining_pending"] == 200
    attempt_after = fetcher._load_attempts(BALANCE_SHEET_EXT)
    assert len(attempt_after) == 100, "只有真正抓过的 100 只记账（不抓的不记冷却）"
    assert all(record.failures == 1 for record in attempt_after.values())


# ─── 5. 状态可解释（remaining = targeted + deferred + 永久不可得 + 未到期）──


def test_round_state_is_self_explanatory(duckdb_store, sqlite_store, clock, no_network) -> None:
    """`remaining = targeted + deferred + permanently_unavailable + 未到期`。

    事故里 `remaining=102 & targeted=0` 之所以"不可解释"，是因为剩下 102 只
    既没进队、也没被计数。修复后四个桶必须能把 remaining 分完，并且逐只
    明细（失败几次 / 下次何时可试）可以直接读到。
    """
    ready_code, cooling_code, degraded_code = "600001", "600002", "600003"
    _seed_pending(duckdb_store, [ready_code, cooling_code, degraded_code])
    fetcher = _fetcher(duckdb_store, sqlite_store)
    base = clock["now"]
    retry_days = RETRY_DAYS
    policy = CooldownPolicy(retry_days=retry_days, degrade_after=DEGRADE_AFTER)

    # 冷却中：5 分钟前失败过一次（1 天窗口内 → 未到期）
    fetcher._record_outcomes(
        BALANCE_SHEET_EXT, failed=[cooling_code], period=PERIOD,
        now=base - timedelta(minutes=5), policy=policy,
    )
    # 已降级：连续失败 DEGRADE_AFTER 次
    for _ in range(DEGRADE_AFTER):
        fetcher._record_outcomes(
            BALANCE_SHEET_EXT, failed=[degraded_code], period=PERIOD,
            now=base - timedelta(days=40), policy=policy,
        )
    assert fetcher._load_attempts(BALANCE_SHEET_EXT)[degraded_code].degraded_at is not None

    report = fetcher.refresh(
        BALANCE_SHEET_EXT, periods=[PERIOD], max_stocks=10, retry_days=retry_days,
    )

    assert report["pending_total"] == 3
    assert report["targeted"] == 1, "只有从未失败的那只进队"
    assert report["deferred"] == 0
    assert report["permanently_unavailable"] == 1
    assert report["cooldown_blocked"] == 1
    assert report["batch_capped"] == 0
    assert report["pending_total"] == (
        report["targeted"] + report["deferred"]
        + report["permanently_unavailable"] + report["cooldown_blocked"]
    ), "四个桶必须把 remaining 分完（否则 remaining=102 & targeted=0 无法解释）"
    # 逐只明细：失败几次 / 下次何时可试
    assert report["failure_counts"][cooling_code] == 1
    assert report["failure_counts"][degraded_code] == DEGRADE_AFTER
    assert cooling_code in report["next_attempt_at"]
    assert report["next_attempt_at"][cooling_code] > clock["now"].isoformat()
    # 已降级的既不在冷却里等，也不再算 remaining
    assert degraded_code not in report["next_attempt_at"]
    assert report["remaining_pending"] == 2, "可行动的只剩 冷却中 1 + 本轮又失败 1"
