"""国债曲线变化的**影响面收敛**：按 `(curve_date, 期限)` 增量指纹 → 按价格日收敛。

## 为什么有这个模块（2026-12-10 线上：一条收益率 → 全市场 5,580 只）

`div_yield_spread_*` 的口径（`calculator._calc_treasury_spread`）只有一条对齐规则：

    对每只股票、每个关键期限，取 **不晚于该股价格日的最近一个曲线点**，
    陈旧（自然日）超过 `MAX_STALENESS_DAYS=5` 或曲线缺失 → 该列 NULL；
    利差 = TTM 股息率 − 该曲线点的 `yield_pct`。

所以"曲线变了"真正影响的**行**是"价格日落在某个被改动的曲线日之后、
且下一个未被改动的曲线日之前"的那些行 —— 不是"全市场每一只"，更不是
"每只的 149 列全历史"。修前有两条过度重算：

1. 全表 sha 一抖 → `treasury_curve_changed`（`indicator_scope`）——已由
   2026-11-23 的 `_full_reason` 修正挡掉（不再升级成全量 149 列）；
2. 秒级快路径 `refresh_treasury_spreads(None)` 仍然 **UPDATE 全市场 5,580 行**
   + 5,580 条衍生 lineage —— 而其中 1,853 行根本没有任何利差列可写
   （TTM 股息率为 NULL），另外 6 行价格日停在旧曲线上，数值一个都不变。

本模块把"变了哪些日期"算清楚，交给计算器只碰真正受影响的行。

## 指纹：按 `curve_date` 的增量摘要（不是整表 sha）

`CurveState.dates = {curve_date: (行数, Σhash, XOR hash) 摘要}`，摘要只覆盖
**关键期限**（`KEY_TENORS` 的 9 个）的 `(tenor_years, yield_pct)`：

* **行序无关**：物理行序变了、`INSERT ... SELECT ... ORDER BY` 重排 → 摘要逐日不变
  → `changed_dates` 为空 → 0 重算（修前整表 `(count, Σ, XOR)` 也无关行序，
  但换 key 时必须保住这条，见 `tests/regression/test_yield_spread_scope.py`）；
* **非关键期限不进指纹**：真库 111 个期限里只有 9 个喂 `div_yield_spread_*`，
  改 `0.0/5.25/29.5` 这些期限的收益率**不动任何快照列** → 不该重算
  （修前整表哈希会把它们算成"曲线变了"）；
* **按日可比**：整表 sha 只能回答"变了没有"，回答不了"哪一天变了"——
  而"哪一天"才是收敛的钥匙；真库 5,197 个曲线日 × 9 期限 = 46,773 行，
  逐日聚合实测 **18 ms**（整表三元聚合 3.4 ms，同一个量级）。

## 受影响价格日区间：只认**未被改动**的日期当边界

对某个被改动的曲线日 D，真正会被挪动的价格日 p 满足
`D <= p < next_t(D)`（`next_t(D)` = 该期限上严格大于 D 的最近曲线日）。
OLD/NEW 两版曲线里 D 之外的点可能同时变，所以边界**不能用"下一个任意曲线日"**
（它可能也是个改动日，会让区间过早截断 → 漏算），必须走到
`next_clean_t(D) = min{d > D : d 在全表现在全表旧表都一模一样}`：

* `next_clean_t(D) >= next_t(D)`（把改动日从候选里剔掉只会让最小值变大）
  → 区间 `[D, max_t next_clean_t(D))` 是真实受影响集合的**超集** → 只会多算；
* 全部 `end=None`（D 之后没有任何干净日期）→ 区间开到 `+∞`：
  "曲线新增最新一天"就是这一形态 → 只命中"价格日 >= 新曲线日"的那一天的行。

## 降级（判不准一律回落到"全市场扫描"，并 WARNING 说明原因）

* 表结构变了（列名/类型）、关键期限集合变了、上一轮水位读不出/解析失败、
  层级摘要对不上、指纹查询本身抛异常 → `CurveScope.applied=False`
  （覆盖全市场，不做日期收敛；只多算，不会漏）；
* **从 v1 整表摘要升级**（没有 v2 水位但有 v1 水位）见 :func:`legacy_curve_fingerprint`：
  v1 值与当前内容逐位相同 → 零重算采纳 v2 基线；不同 → 域级全市场扫描；
* **真正的首次建库**（两个水位都没有）→ 由 `indicator_scope` 判
  `input_fingerprint_bootstrap` → 一次全量重算（可解释、只发生一次）。
"""

from __future__ import annotations

import hashlib
import json
import logging
from bisect import bisect_right
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from app.core.adapters.czb_mof_adapter import KEY_TENORS

logger = logging.getLogger(__name__)

__all__ = [
    "LEGACY_TREASURY_CURVE_FP_KEY",
    "TREASURY_CURVE_STATE_KEY",
    "CurveDiff",
    "CurveScope",
    "CurveState",
    "affected_price_ranges",
    "curve_state",
    "decode_curve_state",
    "diff_curve_states",
    "encode_curve_state",
    "legacy_curve_fingerprint",
    "pending_curve_scope",
    "read_curve_state",
    "read_legacy_fingerprint",
]

#: 跨轮水位的 key（v2）。v1（`indicator_treasury_curve_fingerprint:v1`）只存
#: 一个整表摘要，回答不了"哪一天变了" → 换 key 让部署后第一轮走
#: `input_fingerprint_bootstrap` 全量建基线（可解释，不是悄悄发生）。
TREASURY_CURVE_STATE_KEY = "indicator_treasury_curve_state:v2"

#: 上一代 key（只读兼容：迁移诊断用，判定时**不**拿它当基线——它没有按日粒度）。
LEGACY_TREASURY_CURVE_FP_KEY = "indicator_treasury_curve_fingerprint:v1"

_STATE_VERSION = 2

#: 区间条数上限。超过就把整个并集塌成 `[最早日期, +∞)`（仍是超集 → 只多算），
#: 避免 500 个 OR 谓词进 SQL。
MAX_DATE_RANGES = 64


@dataclass(frozen=True)
class CurveState:
    """国债曲线的**按日**内容状态（跨轮水位/比较的唯一形状）。

    * `structure`：`curve_date/tenor_years/yield_pct` 所在表的列名+类型签名；
    * `tenors`：参与指纹的关键期限（`KEY_TENORS` 的字符串形式，有序）；
    * `dates`：`{curve_date: 该日关键期限内容的 16 位摘要}`。
    """

    structure: str
    tenors: tuple[str, ...]
    dates: Mapping[str, str]

    def fingerprint(self) -> str:
        """整份状态的稳定摘要（同样的内容 → 同样的串，与行序无关）。"""
        payload = json.dumps(
            {
                "v": _STATE_VERSION,
                "structure": self.structure,
                "tenors": list(self.tenors),
                "dates": dict(sorted(self.dates.items())),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.md5(payload.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class CurveDiff:
    """两版曲线状态之间的**按日**差异（`added/removed/modified` 互补且不重叠）。"""

    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    modified: tuple[str, ...] = ()
    requires_full: bool = False
    reason: str | None = None

    @property
    def changed_dates(self) -> tuple[str, ...]:
        return tuple(sorted({*self.added, *self.removed, *self.modified}))

    @property
    def changed(self) -> bool:
        return bool(self.added or self.removed or self.modified)

    def as_report(self) -> dict[str, Any]:
        return {
            "added_dates": len(self.added),
            "removed_dates": len(self.removed),
            "modified_dates": len(self.modified),
            "first_changed_date": self.changed_dates[0] if self.changed_dates else None,
            "last_changed_date": self.changed_dates[-1] if self.changed_dates else None,
            "requires_full": self.requires_full,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class CurveScope:
    """这次曲线变化**该重算哪些行**（半开区间，`None` 端 = 到无穷远）。

    `applied=False` 表示"没有可用粒度，按全市场扫描"（降级，`reason` 说明原因）。
    区间的语义是**价格日**（`indicator_snapshot.latest_price_date`），不是曲线日：
    一只股票只有在"它的价格日落在受影响区间里"时，利差才可能变。
    """

    applied: bool
    reason: str | None = None
    ranges: tuple[tuple[str, str | None], ...] = ()
    changed_dates: tuple[str, ...] = ()
    scanned_rows: int = 0  # 由调用方回填（实际进 SQL 的快照行数）

    def matches(self, price_date: str) -> bool:
        """价格日是否落在任意受影响区间内（供测试/离线核对用）。"""
        day = str(price_date)[:10]
        return any(
            day >= start and (end is None or day < end) for start, end in self.ranges
        )

    def as_report(self) -> dict[str, Any]:
        return {
            "applied": self.applied,
            "reason": self.reason,
            "range_count": len(self.ranges),
            "first_range_start": self.ranges[0][0] if self.ranges else None,
            "last_range_end": self.ranges[-1][1] if self.ranges else None,
            "changed_dates": len(self.changed_dates),
            "scanned_rows": self.scanned_rows,
        }


# ─── 读表：结构签名 + 按日摘要 ────────────────────────────────────────────


def curve_structure(duck: Any) -> str:
    """`treasury_yield_curve` 的列名+类型签名（结构变化 = 不做日期收敛）。

    只发 SELECT（`duck.read_query` 只收单条 SELECT，PRAGMA 会被拒）：
    `information_schema.columns` 真库实测 2.4 ms。列名/类型任一变化都会让签名变
    → 回落到全市场扫描，避免"列被改名后按日摘要照样相等"这类看不出来的错位。
    """
    rows = duck.read_query(
        """SELECT column_name, data_type FROM information_schema.columns
           WHERE table_name = 'treasury_yield_curve'
           ORDER BY ordinal_position"""
    )
    if not rows:
        raise RuntimeError("国债曲线表不存在：information_schema 里查不到 treasury_yield_curve")
    shape = ",".join(f"{row['column_name']}:{row['data_type']}" for row in rows)
    return hashlib.md5(shape.encode("utf-8")).hexdigest()[:16]


def _tenor_keys() -> tuple[str, ...]:
    return tuple(str(float(tenor)) for tenor in KEY_TENORS)


def curve_state(duck: Any) -> CurveState:
    """当前曲线的按日状态（只认 9 个关键期限的 `(tenor_years, yield_pct)`）。"""
    tenors = _tenor_keys()
    placeholders = ", ".join("?" for _ in tenors)
    rows = duck.read_query(
        f"""SELECT CAST(curve_date AS VARCHAR) AS curve_day,
                   count(*) AS n,
                   sum(hash(tenor_years, yield_pct)) AS s,
                   bit_xor(hash(tenor_years, yield_pct)) AS x
            FROM treasury_yield_curve
            WHERE tenor_years IN ({placeholders})
            GROUP BY 1
            ORDER BY 1""",
        [float(tenor) for tenor in KEY_TENORS],
    )
    dates: dict[str, str] = {}
    for row in rows:
        day = str(row["curve_day"])[:10]
        dates[day] = hashlib.md5(
            "{}:{}:{}".format(
                int(row["n"] or 0), int(row["s"] or 0), int(row["x"] or 0),
            ).encode("utf-8")
        ).hexdigest()[:16]
    return CurveState(structure=curve_structure(duck), tenors=tenors, dates=dates)


def encode_curve_state(state: CurveState) -> str:
    """状态 → 落盘字符串（`data_refresh_state` 的一行）。"""
    return json.dumps(
        {
            "v": _STATE_VERSION,
            "structure": state.structure,
            "tenors": list(state.tenors),
            "dates": dict(sorted(state.dates.items())),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def decode_curve_state(raw: Any) -> CurveState | None:
    """落盘字符串 → 状态；任何不合形状的输入都返回 None（调用方按"无基线"处理）。"""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict) or int(parsed.get("v") or 0) != _STATE_VERSION:
        return None
    structure = parsed.get("structure")
    tenors = parsed.get("tenors")
    dates = parsed.get("dates")
    if not isinstance(structure, str) or not isinstance(tenors, list) or not isinstance(dates, dict):
        return None
    try:
        return CurveState(
            structure=structure,
            tenors=tuple(str(tenor) for tenor in tenors),
            dates={str(day)[:10]: str(digest) for day, digest in dates.items()},
        )
    except (TypeError, ValueError):
        return None


def legacy_curve_fingerprint(duck: Any) -> str:
    """v1（整表 `(count, Σhash, XOR hash)` 三元聚合）的指纹算式。

    **只用于迁移**：v1 水位回答不了"哪一天变了"，所以升级到 v2 时不能拿它当
    基线做日期收敛；但如果它的值与**当前整表内容**逐位相同，就证明"曲线自上轮
    成功消费以来一个字节都没变"——此时可以零重算地把 v2 基线直接采纳下来，
    不必为了一次 key 升级白烧一轮全市场（真库 5,580 只 × 149 列 ≈ 2.4 小时）。
    值不同则说明"变了但说不出是哪天" → 降级成全市场扫描（域级全量，秒级）。
    """
    rows = duck.read_query(
        """SELECT count(*) AS n,
                  sum(hash(curve_date, tenor_years, yield_pct)) AS s,
                  bit_xor(hash(curve_date, tenor_years, yield_pct)) AS x
           FROM treasury_yield_curve"""
    )
    row = rows[0] if rows else {}
    payload = "{}:{}:{}".format(
        int(row.get("n") or 0), int(row.get("s") or 0), int(row.get("x") or 0),
    )
    return hashlib.md5(payload.encode("utf-8")).hexdigest()[:16]


def read_legacy_fingerprint(sqlite: Any) -> str | None:
    """上一代（v1）水位的原始值；没有就返回 None。"""
    try:
        rows = sqlite.query(
            "SELECT value FROM data_refresh_state WHERE key = ?",
            [LEGACY_TREASURY_CURVE_FP_KEY],
        )
    except Exception as error:  # noqa: BLE001 - 读不到就是没有，按首次部署处理
        logger.warning("读取国债曲线 v1 水位失败: %s", error)
        return None
    if not rows:
        return None
    value = str(rows[0].get("value") or "").strip()
    return value or None


def read_curve_state(sqlite: Any) -> CurveState | None:
    """从 `data_refresh_state` 读上一轮水位（不可用/读不到 → None）。

    直接读 SQLite 而不是经 owner 的 `_read_refresh_state`：本模块同时被
    `indicator_scope`（owner）与 `IndicatorCalculator`（只有 stores）调用，
    这里只依赖最窄接口 `sqlite.query(sql, params)`。
    """
    try:
        rows = sqlite.query(
            "SELECT value FROM data_refresh_state WHERE key = ?",
            [TREASURY_CURVE_STATE_KEY],
        )
    except Exception as error:  # noqa: BLE001 - 读不到水位 = 没有基线，不是致命错误
        logger.warning("读取国债曲线水位失败，按无基线处理: %s", error)
        return None
    if not rows:
        return None
    return decode_curve_state(rows[0].get("value"))


# ─── 差异：哪几天变了 ────────────────────────────────────────────────────


def diff_curve_states(previous: CurveState | None, current: CurveState) -> CurveDiff:
    """上一轮水位 vs 当前曲线的**按日**差异（结构/期限集合变化 → 要求全量）。"""
    if previous is None:
        return CurveDiff(requires_full=True, reason="no_baseline")
    if previous.structure != current.structure:
        return CurveDiff(requires_full=True, reason="structure_changed")
    if previous.tenors != current.tenors:
        return CurveDiff(requires_full=True, reason="key_tenor_set_changed")
    added = tuple(sorted(set(current.dates) - set(previous.dates)))
    removed = tuple(sorted(set(previous.dates) - set(current.dates)))
    modified = tuple(sorted(
        day for day, digest in current.dates.items()
        if day in previous.dates and previous.dates[day] != digest
    ))
    return CurveDiff(added=added, removed=removed, modified=modified)


# ─── 受影响价格日区间 ────────────────────────────────────────────────────


def _merge_ranges(
    ranges: Sequence[tuple[str, str | None]],
) -> tuple[tuple[str, str | None], ...]:
    """合并重叠/相邻的半开区间；条数超限或出现开区间尾巴 → 塌成 `[最早, +∞)`。"""
    ordered = sorted(ranges, key=lambda item: item[0])
    merged: list[tuple[str, str | None]] = []
    for start, end in ordered:
        if merged:
            last_start, last_end = merged[-1]
            if last_end is None:
                continue  # 已被 [last_start, +∞) 吸收
            if end is None or start <= last_end:
                merged[-1] = (last_start, None if end is None else max(last_end, end))
                continue
        merged.append((start, end))
    if not merged:
        return ()
    if len(merged) > MAX_DATE_RANGES or merged[-1][1] is None:
        # 开区间尾巴本身就覆盖了后面的一切 → 直接塌成一条，仍是超集。
        return ((merged[0][0], None),)
    return tuple(merged)


def tenor_curve_dates(duck: Any) -> dict[float, list[str]]:
    """关键期限 → 该期限有曲线的日期（升序）。区间边界只从这里取。"""
    tenors = list(KEY_TENORS)
    placeholders = ", ".join("?" for _ in tenors)
    rows = duck.read_query(
        f"""SELECT tenor_years, CAST(curve_date AS VARCHAR) AS curve_day
            FROM treasury_yield_curve
            WHERE tenor_years IN ({placeholders})
            GROUP BY 1, 2
            ORDER BY 1, 2""",
        tenors,
    )
    out: dict[float, list[str]] = {}
    for row in rows:
        out.setdefault(float(row["tenor_years"]), []).append(str(row["curve_day"])[:10])
    return out


def affected_price_ranges(
    changed_dates: Iterable[str],
    dates_by_tenor: Mapping[float, Sequence[str]],
) -> tuple[tuple[str, str | None], ...]:
    """被改动的曲线日 → 需要重算的**价格日**半开区间集合（超集，只多算）。

    边界只允许落在"这一轮没被改动过"的日期上：那样的日期新旧两版完全一致，
    任何价格日 `p >= 边界` 的对齐结果与原版相同 → 区间到此为止一定安全。
    多个期限取 `max`（最长的那个），因为少算一个期限 = 漏算。
    """
    changed = {str(day)[:10] for day in changed_dates}
    clean: list[list[str]] = [
        sorted(day for day in days if day not in changed)
        for days in dates_by_tenor.values()
        if days
    ]
    ranges: list[tuple[str, str | None]] = []
    for day in sorted(changed):
        ends: list[str] = []
        for days in clean:
            index = bisect_right(days, day)
            if index < len(days):
                ends.append(days[index])
        ranges.append((day, max(ends) if ends else None))
    return _merge_ranges(ranges)


# ─── 给计算器/报告用的"这次该算谁" ────────────────────────────────────────


def pending_curve_scope(duck: Any, sqlite: Any) -> CurveScope:
    """相对**上一轮成功水位**的、这次曲线变化的受影响价格日区间。

    计算器在 `refresh_treasury_spreads(None)`（全市场口径）里调它：水位在
    `settle_treasury_curve_fingerprint` 里推进，所以这一步读到的正是
    "本轮要处理的那次变化"。任何异常 / 无基线 → `applied=False`（全市场扫描）。
    """
    try:
        current = curve_state(duck)
    except Exception as error:  # noqa: BLE001 - 算不出就退回全市场
        logger.warning("国债曲线状态不可用，本次利差刷新退回全市场扫描: %s", error)
        return CurveScope(applied=False, reason=f"state_unavailable:{type(error).__name__}")
    previous = read_curve_state(sqlite)
    diff = diff_curve_states(previous, current)
    if diff.requires_full:
        logger.warning(
            "国债曲线无法按日收敛（%s），本次利差刷新按**全市场**扫描（宁可多算）",
            diff.reason,
        )
        return CurveScope(applied=False, reason=diff.reason)
    if not diff.changed:
        return CurveScope(
            applied=True, reason="curve_unchanged", changed_dates=(),
        )
    try:
        dates_by_tenor = tenor_curve_dates(duck)
    except Exception as error:  # noqa: BLE001 - 同上
        logger.warning("国债曲线日期索引不可用，本次利差刷新退回全市场扫描: %s", error)
        return CurveScope(applied=False, reason=f"dates_unavailable:{type(error).__name__}")
    ranges = affected_price_ranges(diff.changed_dates, dates_by_tenor)
    return CurveScope(
        applied=True,
        reason=None,
        ranges=ranges,
        changed_dates=diff.changed_dates,
    )


def describe_scope(scope: CurveScope, *, total_rows: int) -> dict[str, Any]:
    """报告用：这次收敛到底把多少行挡在门外（只放数字，不放日期大列表）。"""
    report = scope.as_report()
    report["scope_applied"] = bool(scope.applied)
    report["rows_considered"] = int(total_rows)
    return report
