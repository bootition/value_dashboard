"""国债曲线变化的影响面**按日收敛**（2026-12-10 线上：一条收益率 → 全市场 5,580 只）。

## 现场

```
18:23:09  indicator_scope: 国债曲线内容变化 → 全市场 div_yield_spread_* 必须重算（15ffdfd…）
18:23:11  calculator: 开始计算指标快照: 5580 只股票
```

`div_yield_spread_*` 的口径决定了真正的依赖面只有一条：

    对每只股票、每个关键期限，取 **不晚于该股价格日的最近一个曲线点**，
    陈旧 > 5 自然日或曲线缺失 → NULL；利差 = TTM 股息率 − 该点 `yield_pct`。

= "按 `trade_date` 对齐的整条曲线"，不是"最新一期收益率"。所以：

* 只新增一个曲线日 T → 只有"价格日 >= T"的行会变（停牌股价格日 < T → 一个格子都不动）；
* 订正某个**历史日** D 的收益率 → 只有"价格日落在 [D, 下一个未改动曲线日)"的行会变。

本文件把这两个结论钉成回归，并覆盖三种必须**降级成全市场扫描**的情形
（结构变化 / 无基线 / 缺口水位读不出）与"行序变了但内容没变 → 0 重算"。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from app.core.indicators.calculator import IndicatorCalculator
from app.core.update_parts import indicator_scope as scope_module
from app.core.update_parts import treasury_curve_scope as curve_module
from tests.support.seed import Seed

PERIOD = "2025-12-31"
#: 曲线日：12-04 是"没有任何股票对齐"的旧日期（用来证明 0 行收敛），
#: 12-07/08/09 是"上一轮已有的三天"，12-10 是本轮新增的那一天。
CURVE_DATES = ("2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09")
NEW_CURVE_DATE = "2026-12-10"
KEY_TENORS = (0.25, 0.5, 1, 2, 3, 5, 7, 10, 30)
#: 每个曲线日的 10 年期收益率（逐日不同，才看得出"对齐到了哪一天"）。
YIELD_10Y = {
    "2026-12-04": 2.10, "2026-12-07": 2.20, "2026-12-08": 2.25,
    "2026-12-09": 2.30, "2026-12-10": 2.40,
}
#: 其余期限：所有曲线日取同一个值（本用例只关心"哪一天"，不关心期限间差异）。
YIELD_OTHER = 1.50
DPS = 1.0
CLOSE = 10.0
#: 价格日 = 12-10（新曲线日）→ 曲线一追加，它们的对齐点从 12-09 挪到 12-10。
AFFECTED_DATES = "2026-12-10"
#: 价格日 = 12-08（新曲线日之前就停牌）→ 对齐点永远是 12-08，曲线怎么变都不动。
STALE_PRICE_DATE = "2026-12-08"


def _codes(prefix: int, count: int) -> list[str]:
    return [f"60{prefix:02d}{index:02d}" for index in range(count)]


AFFECTED = _codes(1, 5)       # 价格日 = 新曲线日：会被重算
STALE = _codes(2, 5)          # 价格日停在更早：不该被重算
NO_DIVIDEND = _codes(3, 3)    # 价格日 = 新曲线日，但没有分红 → 利差恒 NULL
SUSPENDED = _codes(4, 2)      # 停牌（is_suspended=True）+ 价格日停在 12-07


def _yield_for(day: str) -> float:
    return YIELD_10Y[day]


def _seed_curve(duckdb_store: Any, days: tuple[str, ...]) -> None:
    seed = Seed(duckdb_store)
    for day in days:
        for tenor in KEY_TENORS:
            seed.treasury_yield_curve(
                day, float(tenor),
                _yield_for(day) if tenor == 10 else YIELD_OTHER,
                if_exists="ignore",
            )


def _seed_snapshots(duckdb_store: Any) -> None:
    """AFFECTED/NO_DIVIDEND 价格日 = 12-10；STALE = 12-08；SUSPENDED = 12-07。"""
    seed = Seed(duckdb_store)
    for code in [*AFFECTED, *NO_DIVIDEND]:
        seed.stock(code, name=f"S{code}", exchange="SZSE", is_listed=True)
        seed.snapshot(
            code, PERIOD, latest_close=CLOSE, latest_price_date=AFFECTED_DATES,
        )
    for code in STALE:
        seed.stock(code, name=f"S{code}", exchange="SZSE", is_listed=True)
        seed.snapshot(
            code, PERIOD, latest_close=CLOSE, latest_price_date=STALE_PRICE_DATE,
        )
    for code in SUSPENDED:
        seed.stock(
            code, name=f"S{code}", exchange="SZSE", is_listed=True, is_suspended=True,
        )
        seed.snapshot(
            code, PERIOD, latest_close=CLOSE, latest_price_date="2026-12-07",
        )
    # 分红：AFFECTED / STALE / SUSPENDED 都有（TTM 股息率 = 1.0/10×100 = 10.0）；
    # NO_DIVIDEND 没有 → 9 个利差列恒 NULL，曲线怎么变都不该写。
    for code in [*AFFECTED, *STALE, *SUSPENDED]:
        seed.dividends(code, [("2026-11-01", "2026-10-01", DPS)])


def _calculator(duckdb_store: Any, sqlite_store: Any) -> IndicatorCalculator:
    return IndicatorCalculator(duck=duckdb_store, sqlite=sqlite_store)


def _write_state(duckdb_store: Any, sqlite_store: Any) -> str:
    """把"当前曲线"写成上一轮水位（= 模拟上一轮成功刷新后的 `settle`）。"""
    state = curve_module.encode_curve_state(curve_module.curve_state(duckdb_store))
    with sqlite_store.transaction() as connection:
        connection.execute(
            """INSERT INTO data_refresh_state (key, value, updated_at)
               VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET
                 value = excluded.value, updated_at = excluded.updated_at""",
            [curve_module.TREASURY_CURVE_STATE_KEY, state, datetime.now(UTC).isoformat()],
        )
    return state


def _read_state(sqlite_store: Any) -> Any:
    rows = sqlite_store.query(
        "SELECT value FROM data_refresh_state WHERE key = ?",
        [curve_module.TREASURY_CURVE_STATE_KEY],
    )
    return rows[0]["value"] if rows else None


def _spreads(duckdb_store: Any) -> dict[str, dict[str, Any]]:
    columns = ", ".join(calculator_spread_columns())
    rows = duckdb_store.read_query(
        f"SELECT stock_code, {columns} FROM indicator_snapshot ORDER BY stock_code"
    )
    return {str(row["stock_code"]): row for row in rows}


def calculator_spread_columns() -> list[str]:
    from app.core.adapters.czb_mof_adapter import CZB_CURVE_YIELD_TENOR_LABELS

    return [
        "ttm_dividend_yield",
        *(CZB_CURVE_YIELD_TENOR_LABELS[tenor] for tenor in KEY_TENORS),
    ]


def _baseline(duckdb_store: Any, sqlite_store: Any) -> dict[str, Any]:
    """建"上一轮已经刷过利差"的现场：曲线 12-07/08/09 + 快照 + 上一轮水位。

    第一遍刷新**没有**水位 → `scope.applied=False`（降级全市场），把每只股票的
    利差按当前曲线写成"正确的旧值"；随后写水位，模拟这一轮成功收尾。
    """
    _seed_curve(duckdb_store, CURVE_DATES)
    _seed_snapshots(duckdb_store)
    first = _calculator(duckdb_store, sqlite_store).refresh_treasury_spreads()
    assert first["status"] == "success", first
    assert first["scope"]["applied"] is False, first["scope"]
    _write_state(duckdb_store, sqlite_store)
    return first


# ─── ① 曲线只新增 1 天 → 只重算"那一天 × 有行情的股票" ─────────────────────


def test_new_curve_day_only_recomputes_that_price_day(duckdb_store, sqlite_store) -> None:
    """新增 12-10 一天 → 只有"价格日 = 12-10"的行进 SQL，停牌股一行不动。

    修前：`refresh_treasury_spreads(None)` 无条件 UPDATE 全市场（本例 15 行）。
    修后：受影响价格日区间 = `[2026-12-10, +∞)` → 只有 5+3 行进 SQL，
    其中 3 行没分红（利差恒 NULL）→ 真正写库 5 行。
    """
    _baseline(duckdb_store, sqlite_store)
    before = _spreads(duckdb_store)
    # 旧值是按 12-09 的曲线算的：10 年期 10.0 − 2.30 = 7.70
    assert before[AFFECTED[0]]["div_yield_spread_10y"] == pytest.approx(7.70)
    # 停牌股对齐 12-08：10.0 − 2.25 = 7.75（新增 12-10 与它们无关）
    assert before[STALE[0]]["div_yield_spread_10y"] == pytest.approx(7.75)

    _seed_curve(duckdb_store, (NEW_CURVE_DATE,))
    report = _calculator(duckdb_store, sqlite_store).refresh_treasury_spreads()

    assert report["status"] == "success", report
    scope = report["scope"]
    assert scope["applied"] is True, scope
    assert scope["changed_dates"] == 1, scope
    # 只有 12-10 那一档进 SQL（8 行 = 5 只有分红 + 3 只无分红），
    # 另外 7 行（5 只停牌在 12-08 + 2 只停牌在 12-07）被日期区间挡掉。
    assert report["total"] == len(AFFECTED) + len(NO_DIVIDEND), report
    assert scope["excluded_by_date"] == len(STALE) + len(SUSPENDED), scope
    # 真正写库的只有"值会变的"5 行（3 只无分红的 9 个利差列本来就是 NULL）。
    assert report["updated"] == len(AFFECTED), report
    assert report["unchanged"] == len(NO_DIVIDEND), report

    after = _spreads(duckdb_store)
    for code in AFFECTED:
        assert after[code]["div_yield_spread_10y"] == pytest.approx(7.60), (
            f"{code} 没吃到新曲线（12-10 的 10 年期 2.40）：{after[code]}"
        )
    for code in [*STALE, *SUSPENDED]:
        assert after[code]["div_yield_spread_10y"] == pytest.approx(
            before[code]["div_yield_spread_10y"],
        ), f"{code} 价格日早于新曲线日，不该被重算：{after[code]}"
    for code in NO_DIVIDEND:
        assert after[code]["div_yield_spread_10y"] is None


# ─── ② 曲线历史值被修正 → 只重算"受影响日期集合"，不许漏 ─────────────────


def test_historical_correction_recomputes_affected_dates_only(duckdb_store, sqlite_store) -> None:
    """订正 12-08 的 10 年期收益率 → 只有"价格日 = 12-08"的行变，且**真的变了**。

    区间推演：改动日 D=12-08，每个期限上"严格大于 D 的最近一个未改动日" = 12-09
    → 区间 `[12-08, 12-09)` → 只命中停牌在 12-08 的那 5 只。
    """
    _baseline(duckdb_store, sqlite_store)
    before = _spreads(duckdb_store)

    duckdb_store.write_query(
        "UPDATE treasury_yield_curve SET yield_pct = yield_pct + 1.0 "
        "WHERE curve_date = DATE '2026-12-08' AND tenor_years = 10.0"
    )
    report = _calculator(duckdb_store, sqlite_store).refresh_treasury_spreads()

    assert report["status"] == "success", report
    assert report["scope"]["applied"] is True, report["scope"]
    assert report["total"] == len(STALE), report
    assert report["updated"] == len(STALE), report
    after = _spreads(duckdb_store)
    for code in STALE:
        # 10.0 − (2.25 + 1.0) = 6.75：改的是旧数据，必须跟着变（不许漏）
        assert after[code]["div_yield_spread_10y"] == pytest.approx(6.75), after[code]
        # 其它期限没改 → 值不变（值不变不写，但整行仍按新曲线重算过）
        assert after[code]["div_yield_spread_1y"] == pytest.approx(10.0 - YIELD_OTHER)
    # 对齐 12-09 的那批完全不受影响
    for code in AFFECTED:
        assert after[code]["div_yield_spread_10y"] == pytest.approx(
            before[code]["div_yield_spread_10y"],
        ), after[code]


def test_correction_nobody_aligns_to_recomputes_zero_rows(duckdb_store, sqlite_store) -> None:
    """订正一个**没有任何股票对齐**的旧曲线日 → 0 行（修前是 5,580 行全刷）。"""
    _baseline(duckdb_store, sqlite_store)
    before = _spreads(duckdb_store)

    duckdb_store.write_query(
        "UPDATE treasury_yield_curve SET yield_pct = yield_pct + 0.5 "
        "WHERE curve_date = DATE '2026-12-04' AND tenor_years = 10.0"
    )
    report = _calculator(duckdb_store, sqlite_store).refresh_treasury_spreads()

    # 区间 [12-04, 12-07)：没有任何股票的价格日落在这一天 → 一行都不用算。
    # 这是"成功但没事干"，不是跳过——成功才能推进水位，否则下一轮又判"曲线变了"。
    assert report["status"] == "success", report
    assert report["total"] == 0, report
    assert report["updated"] == 0, report
    assert report["reason"] == "no_affected_rows", report
    assert _spreads(duckdb_store) == before

    # 同一套推演也可以精确到"几只"：订正 12-07 → 区间 [12-07, 12-08) →
    # 只有价格日停在 12-07 的那 2 只停牌股。
    _write_state(duckdb_store, sqlite_store)
    duckdb_store.write_query(
        "UPDATE treasury_yield_curve SET yield_pct = yield_pct + 0.5 "
        "WHERE curve_date = DATE '2026-12-07' AND tenor_years = 10.0"
    )
    narrowed = _calculator(duckdb_store, sqlite_store).refresh_treasury_spreads()
    assert narrowed["total"] == len(SUSPENDED), narrowed
    assert narrowed["updated"] == len(SUSPENDED), narrowed
    for code in SUSPENDED:
        assert _spreads(duckdb_store)[code]["div_yield_spread_10y"] == pytest.approx(
            10.0 - (YIELD_10Y["2026-12-07"] + 0.5),
        )


def test_removed_curve_day_recomputes_rows_that_aligned_to_it(duckdb_store, sqlite_store) -> None:
    """删掉一个曲线日 → 原本对齐到它的行必须跟着退到上一个曲线点（不许漏）。"""
    _baseline(duckdb_store, sqlite_store)
    duckdb_store.write_query(
        "DELETE FROM treasury_yield_curve WHERE curve_date = DATE '2026-12-08'"
    )
    report = _calculator(duckdb_store, sqlite_store).refresh_treasury_spreads()

    assert report["scope"]["applied"] is True, report["scope"]
    assert report["total"] == len(STALE), report
    assert report["updated"] == len(STALE), report
    for code in STALE:
        # 对齐点 12-08 → 12-07：10.0 − 2.20 = 7.80
        assert _spreads(duckdb_store)[code]["div_yield_spread_10y"] == pytest.approx(7.80)


# ─── ③ 结构变化 / 首次建库 → 全量（不回退优化）──────────────────────────


def test_no_baseline_falls_back_to_full_market_scan(duckdb_store, sqlite_store) -> None:
    """没有上一轮水位（首次建库 / 从 v1 整表摘要升级）→ 全市场扫描 + 计划全量。"""
    _seed_curve(duckdb_store, CURVE_DATES)
    _seed_snapshots(duckdb_store)

    scope = curve_module.pending_curve_scope(duckdb_store, sqlite_store)
    assert scope.applied is False, scope
    assert scope.reason == "no_baseline", scope

    report = _calculator(duckdb_store, sqlite_store).refresh_treasury_spreads()
    assert report["scope"]["applied"] is False, report["scope"]
    # 全市场扫描 = 所有"有最新收盘价"的行（停牌股也算，因为它们确实有价格）
    assert report["total"] == len(AFFECTED) + len(STALE) + len(NO_DIVIDEND) + len(SUSPENDED)
    assert report["updated"] == len(AFFECTED) + len(STALE) + len(SUSPENDED)


def test_structure_change_falls_back_to_full_market_scan(duckdb_store, sqlite_store) -> None:
    """曲线表结构变了（列增删/改名）→ 按日摘要不再可比 → 全市场扫描。"""
    _baseline(duckdb_store, sqlite_store)
    duckdb_store.write_query(
        "ALTER TABLE treasury_yield_curve ADD COLUMN IF NOT EXISTS probe VARCHAR"
    )
    scope = curve_module.pending_curve_scope(duckdb_store, sqlite_store)
    assert scope.applied is False, scope
    assert scope.reason == "structure_changed", scope

    report = _calculator(duckdb_store, sqlite_store).refresh_treasury_spreads()
    assert report["status"] == "success", report
    assert report["scope"]["applied"] is False, report["scope"]
    assert report["total"] == len(AFFECTED) + len(STALE) + len(NO_DIVIDEND) + len(SUSPENDED)


def test_plan_reports_bootstrap_when_curve_state_missing(duckdb_store, sqlite_store) -> None:
    """`_plan_treasury_curve`：没有 v2 水位 → baseline_missing，交给 bootstrap 全量。"""
    _seed_curve(duckdb_store, CURVE_DATES)
    owner = _Owner(duckdb_store, sqlite_store)

    planned = scope_module._plan_treasury_curve(owner)
    assert planned.baseline_missing is True, planned
    assert planned.changed is False, planned
    assert planned.scope.applied is False, planned.scope

    # 建好水位后：内容没变 → 不判变化（0 重算）
    scope_module._write_scalar(
        owner, scope_module.TREASURY_CURVE_FP_KEY, planned.state_json,
    )
    steady = scope_module._plan_treasury_curve(owner)
    assert steady.baseline_missing is False
    assert steady.changed is False, steady.scope_report()
    assert steady.scope.ranges == ()

    # 结构一变 → 判"变了"但**明确降级**成市场级扫描，并给出原因
    duckdb_store.write_query(
        "ALTER TABLE treasury_yield_curve ADD COLUMN IF NOT EXISTS probe VARCHAR"
    )
    changed = scope_module._plan_treasury_curve(owner)
    assert changed.changed is True
    assert changed.scope.applied is False
    assert changed.scope.reason == "structure_changed"


# ─── ③b 从 v1 整表摘要升级到 v2 按日水位（不许白烧一轮全量）───────────────


def test_v1_watermark_adopts_v2_baseline_without_recompute(duckdb_store, sqlite_store) -> None:
    """v1 水位与当前内容一致 → 直接采纳 v2 基线（0 重算），不升级成整轮全量。"""
    _seed_curve(duckdb_store, CURVE_DATES)
    _seed_snapshots(duckdb_store)
    owner = _Owner(duckdb_store, sqlite_store)
    # 现场形态：只有 v1 整表摘要（生产库 2026-12-10 就是这样：
    # indicator_treasury_curve_fingerprint:v1 = 67a637ce85181e2b），没有 v2 状态。
    scope_module._write_scalar(
        owner,
        curve_module.LEGACY_TREASURY_CURVE_FP_KEY,
        curve_module.legacy_curve_fingerprint(duckdb_store),
    )

    planned = scope_module._plan_treasury_curve(owner)
    assert planned.baseline_missing is False, planned.scope_report()
    assert planned.changed is False, planned.scope_report()
    assert planned.scope.applied is True, planned.scope
    assert planned.scope.reason == "adopted_v1_baseline", planned.scope
    # 采纳即落盘：下一轮起就是正常的按日差异
    assert curve_module.decode_curve_state(_read_state(sqlite_store)) is not None
    steady = scope_module._plan_treasury_curve(owner)
    assert steady.baseline_missing is False
    assert steady.changed is False


def test_v1_watermark_mismatch_degrades_to_full_market_scan(duckdb_store, sqlite_store) -> None:
    """v1 水位对不上（变了但说不出哪天）→ 域级全量扫描，不许假装按日收敛。"""
    _seed_curve(duckdb_store, CURVE_DATES)
    _seed_snapshots(duckdb_store)
    owner = _Owner(duckdb_store, sqlite_store)
    scope_module._write_scalar(
        owner, curve_module.LEGACY_TREASURY_CURVE_FP_KEY, "0123456789abcdef",
    )

    planned = scope_module._plan_treasury_curve(owner)
    assert planned.baseline_missing is False, planned.scope_report()
    assert planned.changed is True, planned.scope_report()
    assert planned.scope.applied is False, planned.scope
    assert planned.scope.reason == "legacy_fingerprint_mismatch", planned.scope

    # 快路径：全市场扫描（本例 15 行都进 SQL），值不变的一行都不写
    report = _calculator(duckdb_store, sqlite_store).refresh_treasury_spreads(
        scope=planned.scope,
    )
    assert report["status"] == "success", report
    assert report["scope"]["applied"] is False, report["scope"]
    assert report["total"] == len(AFFECTED) + len(STALE) + len(NO_DIVIDEND) + len(SUSPENDED)
    assert report["updated"] == len(AFFECTED) + len(STALE) + len(SUSPENDED)


# ─── ④ 指纹变化但内容等价（行序变了）→ 不重算 ────────────────────────────


def test_row_order_change_does_not_recompute(duckdb_store, sqlite_store) -> None:
    """物理行序变了、内容一模一样 → 指纹不变 → 0 行、0 写。"""
    _baseline(duckdb_store, sqlite_store)
    before = _spreads(duckdb_store)
    before_state = _read_state(sqlite_store)

    # 整表重排（物理顺序反过来），内容逐值不变
    duckdb_store.write_query(
        """CREATE OR REPLACE TABLE treasury_yield_curve_reordered AS
           SELECT * FROM treasury_yield_curve ORDER BY curve_date DESC, tenor_years DESC"""
    )
    duckdb_store.write_query("DELETE FROM treasury_yield_curve")
    duckdb_store.write_query(
        "INSERT INTO treasury_yield_curve SELECT * FROM treasury_yield_curve_reordered"
    )
    duckdb_store.write_query("DROP TABLE treasury_yield_curve_reordered")

    scope = curve_module.pending_curve_scope(duckdb_store, sqlite_store)
    assert scope.applied is True, scope
    assert scope.reason == "curve_unchanged", scope
    assert scope.ranges == ()

    report = _calculator(duckdb_store, sqlite_store).refresh_treasury_spreads()
    assert report["status"] == "success", report
    assert report["total"] == 0, report
    assert report["updated"] == 0, report
    assert _spreads(duckdb_store) == before
    assert _read_state(sqlite_store) == before_state


def test_fingerprint_ignores_non_key_tenors(duckdb_store, sqlite_store) -> None:
    """非关键期限（真库 111 个里另外 102 个）不喂任何快照列 → 改它 0 重算。"""
    _baseline(duckdb_store, sqlite_store)
    before_state = _read_state(sqlite_store)
    # 5.25 年不在 KEY_TENORS 里，`div_yield_spread_*` 没有任何一列取它
    Seed(duckdb_store).treasury_yield_curve("2026-12-09", 5.25, 3.33, if_exists="ignore")

    scope = curve_module.pending_curve_scope(duckdb_store, sqlite_store)
    assert scope.applied is True, scope
    assert scope.ranges == (), scope
    assert curve_module.encode_curve_state(
        curve_module.curve_state(duckdb_store)
    ) == before_state


# ─── ⑤ 缺口/停牌股票不计入 ───────────────────────────────────────────────


def test_suspended_and_gap_rows_are_not_recomputed(duckdb_store, sqlite_store) -> None:
    """停牌（价格日停在旧曲线日）与无收盘价（缺口）的股票都不计入重算行。"""
    _baseline(duckdb_store, sqlite_store)
    # 一只"有快照但没有收盘价"的缺口股：修前它也在 WHERE 里被过滤，
    # 这里钉住它同样不会因为曲线变化被算进来。
    seed = Seed(duckdb_store)
    gap_code = "600999"
    seed.stock(gap_code, name="GAP", exchange="SZSE", is_listed=True)
    seed.snapshot(
        gap_code, PERIOD, latest_close=None, latest_price_date=AFFECTED_DATES,
    )
    before = _spreads(duckdb_store)

    _seed_curve(duckdb_store, (NEW_CURVE_DATE,))
    report = _calculator(duckdb_store, sqlite_store).refresh_treasury_spreads()

    assert report["status"] == "success", report
    assert report["total"] == len(AFFECTED) + len(NO_DIVIDEND), report
    assert report["updated"] == len(AFFECTED), report
    codes_touched = {
        code for code, row in _spreads(duckdb_store).items() if row != before.get(code)
    }
    assert codes_touched == set(AFFECTED), codes_touched
    assert gap_code not in codes_touched
    assert all(code not in codes_touched for code in [*STALE, *SUSPENDED, *NO_DIVIDEND])


# ─── 辅助：`_plan_treasury_curve` 只要求 owner 的三个属性 ──────────────────


class _Owner:
    """`_plan_treasury_curve` 需要的最小 owner 形状（与 `IncrementalUpdater` 同接口）。"""

    def __init__(self, duck: Any, sqlite: Any) -> None:
        self.duck = duck
        self.sqlite = sqlite

    def _read_refresh_state(self, key: str) -> str | None:
        rows = self.sqlite.query(
            "SELECT value FROM data_refresh_state WHERE key = ?", [key],
        )
        return str(rows[0].get("value")) if rows else None

    def _write_refresh_state(self, key: str, value: str) -> None:
        with self.sqlite.transaction() as connection:
            connection.execute(
                """INSERT INTO data_refresh_state (key, value, updated_at)
                   VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                     value = excluded.value, updated_at = excluded.updated_at""",
                [key, value, datetime.now(UTC).isoformat()],
            )
