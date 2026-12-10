"""补采失败冷却策略：**真的到期** + 逐次退避 + 连续失败降级（2026-12-05 P0）。

线上症状（`18:22:39` 实测两行）
--------------------------------
    补采 balance_sheet_ext：102 只待补全部处于失败冷却，本轮跳过（不计为已追平）
    补采步骤 balance_sheet_ext: status=deferred targeted=0 updated=0 failed=0
                             deferred=0 remaining=102

`remaining=102` 与 `targeted=0` 同时成立 = **冷却把整个域锁死**，每轮空转。

根因（旧 `app/core/supplement.py` 的三处，行号见下方）：
1. **自我续期**：冷却态只存"最后一次尝试时刻"一个字段
   （`_record_attempts` 里 `attempts[code] = now.isoformat()`），**没有失败次数**。
   于是源侧确实没有该期数据的股票每 `retry_days` 到期后被重抓一次、再被
   覆盖成 `now` → `last_attempt + retry_days` 永远落在"将来"。冷却从"窗口"
   退化成"每 7 天无限重试"，`pending` 永远排不空、`remaining_pending` 恒为 102。
2. **边界差一**：`_filter_cooldown` 用 `moment >= now - retry_days` 判"仍在冷却"，
   到期**那一刻**（`last_attempt + retry_days == now`）仍被挡住，等于窗口被
   悄悄拉长一个时间刻度。
3. **没有出口**：没有"连续失败 N 次 → 永久不可得"的降级分支。抓 5 次、50 次
   都一样排队，于是"永远补不上"这件事既不会收敛、也**不可解释**
   （日志只有一句"全部处于失败冷却"，看不出每只失败几次、下次何时可试）。

本模块只做**纯策略**（无 DB / 无网络 / 无日志），由 `supplement.py` 负责
读写 `data_refresh_state` 与打日志。这样冷却判定只有一份实现，测试可以直接
喂时间。

三个不变量（`tests/regression/test_supplement_cooldown_revive.py` 钉死）
-----------------------------------------------------------------------
* **到期 = 真的到期**：`last_attempt + cooldown <= now` 就重新进队（含边界，
  `<=` 而非 `<`）。
* **不退化为自我续期**：写入的永远是**真实尝试时刻**，绝不写 `now + 冷却`；
  且 `cooldown_days(n) <= retry_days` —— 所以 `next_attempt_at - last_attempt`
  恒 `<= retry_days`，反复失败不会把窗口越推越远。
* **有上限**：同一股票连续失败 `degrade_after`（默认 5）次 → 标记
  `degraded_at`，**不再进队**、也不再算 `remaining`；且降级只对**当前目标
  报告期**有效 —— 目标期推进（新季报）后自动复活，否则会造出第二个
  "永久补不上的域"。

退避计划：第 n 次失败后等 `min(retry_days, backoff_base_days * 2**(n-1))` 天
（默认基数 1 天、`retry_days` 封顶）→ `1, 2, 4, 7, 7…`。配合"5 次降级"，
每只股票在**一个报告期内最多发 5 次请求**，比旧实现"每 7 天永久重试"总量更小
（这也是本模块不放大请求量的依据）。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

#: 连续失败多少次后降级为 `permanently_unavailable`（配置键
#: `update.supplement_degrade_after_failures`，缺键/非法值一律用本默认值）。
DEFAULT_DEGRADE_AFTER = 5

#: 第 1 次失败后的冷却基数（天）；之后逐次翻倍，用 `retry_days` 封顶。
DEFAULT_BACKOFF_BASE_DAYS = 1

#: 指数退避的指数上限（纯防御：`2**64` 这种值不该出现在排期里）。
_MAX_BACKOFF_STEPS = 16

#: `pending` 的基本单位：(stock_code, exchange)。
PendingItem = tuple[str, str]


def parse_iso(value: Any) -> datetime | None:
    """解析 `data_refresh_state` 里的 ISO 时间戳（统一成 **aware UTC**）。

    无法解析返回 `None`。历史行里既有 `+00:00` 时区后缀（旧实现
    `datetime.now(UTC).isoformat()`），也可能是无时区的裸时间戳 —— 后者按 UTC
    解释，避免"naive 与 aware 相减"抛 `TypeError` 把整轮补采炸掉。
    """
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass(frozen=True)
class AttemptRecord:
    """一只股票在某**目标报告期**上的尝试账本。

    字段刻意保持"一条记录装完"：`data_refresh_state` 只有一个 `value` 列，
    存的是整张 `{code: record}` 的 JSON，不改 schema。
    """

    #: 连续失败次数（成功的记录会被整条删除，见 `CooldownPolicy.outcome`）。
    failures: int = 0
    #: 上一次**真实**尝试时刻（失败写"现在"，永远不写"现在 + 冷却"）。
    last_attempt: datetime | None = None
    #: 这条账本对应的目标报告期（`2026-09-30`）。期次一变即视为新问题，
    #: 失败次数与降级标记都不再沿用。
    period: str | None = None
    #: 降级（永久不可得）时刻；非空 = 不再进队。
    degraded_at: datetime | None = None

    def in_scope(self, period: str | None) -> bool:
        """账本是否属于目标期 `period`。

        `period=None`（调用方不关心期次）或账本没记期次（旧格式）都算"同一作用域"
        —— 旧格式只有时间戳，若当成"另一个期次"就等于把生产里的冷却态一次清空。
        """
        return period is None or self.period is None or self.period == period

    def is_degraded(self, period: str | None = None) -> bool:
        """该股在 `period` 期是否已降级（`period=None` 表示"不问期次"）。"""
        return self.degraded_at is not None and self.in_scope(period)


@dataclass(frozen=True)
class CooldownPolicy:
    """冷却/退避/降级参数（全部来自 `update.*` 配置，调用方可逐轮覆盖）。"""

    #: 冷却窗口上限（天）。`0` = 关闭冷却（脚本/测试的显式语义）。
    retry_days: int = 0
    #: 连续失败多少次后降级；`<=0` 时退回"永不降级"（旧行为，仅排障用）。
    degrade_after: int = DEFAULT_DEGRADE_AFTER
    #: 逐次退避的基数（天）。
    backoff_base_days: int = DEFAULT_BACKOFF_BASE_DAYS

    @property
    def backoff_enabled(self) -> bool:
        return self.retry_days > 0 and self.degrade_after > 0

    def cooldown_days(self, failures: int) -> float:
        """第 `failures` 次失败后的冷却天数（`<= retry_days`，自我续期防线）。"""
        if self.retry_days <= 0:
            return 0.0
        if not self.backoff_enabled:
            # 关闭退避：固定窗口，与旧实现同宽（但判定边界已修，见 `is_due`）。
            return float(self.retry_days)
        steps = max(0, min(int(failures) - 1, _MAX_BACKOFF_STEPS))
        base = max(1, int(self.backoff_base_days))
        return float(min(self.retry_days, base * (2 ** steps)))

    def next_attempt_at(self, record: AttemptRecord) -> datetime | None:
        """下次可试时刻 = **真实尝试时刻** + 该次失败对应的冷却（不含降级）。"""
        if record.last_attempt is None:
            return None
        return record.last_attempt + timedelta(days=self.cooldown_days(record.failures))

    def is_due(self, record: AttemptRecord, now: datetime, period: str | None = None) -> bool:
        """是否应重新进队。

        * 已降级（且是同一报告期）→ 永不进队；
        * 账本期次与目标期不同 → 视为全新问题，直接进队；
        * 否则 `last_attempt + cooldown <= now` → 进队（**边界当天即进队**）。
        """
        if record.is_degraded(period):
            return False
        if not record.in_scope(period):
            return True
        nxt = self.next_attempt_at(record)
        return nxt is None or nxt <= now

    def outcome(
        self,
        record: AttemptRecord,
        *,
        ok: bool,
        now: datetime,
        period: str | None = None,
    ) -> AttemptRecord:
        """结算一次尝试：成功 → 失败次数清零（仍留一次冷却）；失败 → 累加并按需降级。

        成功为什么**不**删掉整条账本：`latest_period` 判据下"抓到了行"不等于
        "追平了目标期"（源可能只回更老的期）。若成功即删，这类股票会变成
        "每轮无冷却重抓" —— 那是反向的请求量放大。保留一条 `failures=0` 的
        冷却记录：失败次数归零（偶发失败不会攒成误降级），下一轮也不会热重抓；
        降级标记同时被清掉 —— `force_codes` 手动重抓成功即复活。
        """
        scope = period if period is not None else record.period
        if ok:
            return AttemptRecord(failures=0, last_attempt=now, period=scope)
        carried_over = record.in_scope(scope)
        previous = record.failures if carried_over else 0
        failures = max(0, int(previous)) + 1
        # 期次变了 = 新问题：旧降级标记不得沿用（否则永远复活不了）。
        degraded_at = record.degraded_at if carried_over else None
        if self.degrade_after > 0 and failures >= self.degrade_after:
            degraded_at = degraded_at or now
        return AttemptRecord(
            failures=failures,
            last_attempt=now,
            period=scope,
            degraded_at=degraded_at,
        )


@dataclass(frozen=True)
class CooldownPlan:
    """一轮补采的冷却分账（`ready/blocked/degraded` 三者互斥且覆盖全集）。"""

    ready: tuple[PendingItem, ...] = ()
    blocked: tuple[PendingItem, ...] = ()
    degraded: tuple[PendingItem, ...] = ()
    #: code → 该目标期内的连续失败次数（仅含失败过的）。
    failures: Mapping[str, int] = field(default_factory=dict)
    #: code → 下次可试时刻（仅 `blocked` 里的）。
    next_attempt: Mapping[str, datetime] = field(default_factory=dict)

    @property
    def total(self) -> int:
        """判据认为需要补的总数（本轮开始时的完整口径，未截断、未过滤）。"""
        return len(self.ready) + len(self.blocked) + len(self.degraded)

    @property
    def actionable(self) -> int:
        """还要算进 `remaining` 的数量：已降级的**不算**。"""
        return len(self.ready) + len(self.blocked)

    def capped(self, limit: int) -> int:
        """`limit>0` 时本轮被每轮上限挡在门外（下一轮继续）的数量。"""
        if limit <= 0:
            return 0
        return max(0, len(self.ready) - limit)

    def histogram(self) -> dict[int, int]:
        """失败次数分布 `{1: 30, 2: 12, …}`（0 次 = 从未失败，不计入）。"""
        counts: dict[int, int] = {}
        for _code, failures in self.failures.items():
            counts[int(failures)] = counts.get(int(failures), 0) + 1
        return dict(sorted(counts.items()))

    def sample(self, limit: int = 5) -> list[dict[str, Any]]:
        """前 `limit` 只"冷却中/已降级"股票的明细（失败次数 + 下次可试时刻）。"""
        degraded_codes = {item[0] for item in self.degraded}
        rows: list[dict[str, Any]] = []
        for code, _exchange in (*self.blocked, *self.degraded):
            rows.append({
                "code": code,
                "failures": int(self.failures.get(code, 0)),
                "next_attempt_at": _iso(self.next_attempt.get(code)),
                "degraded": code in degraded_codes,
            })
            if len(rows) >= limit:
                break
        return rows


def plan_cooldown(
    pending: Sequence[PendingItem],
    records: Mapping[str, AttemptRecord],
    *,
    now: datetime,
    policy: CooldownPolicy,
    period: str | None = None,
) -> CooldownPlan:
    """把"判据待补全集"切成 `ready / blocked / degraded` 三堆（唯一判定入口）。"""
    ready: list[PendingItem] = []
    blocked: list[PendingItem] = []
    degraded: list[PendingItem] = []
    failures: dict[str, int] = {}
    next_attempt: dict[str, datetime] = {}
    for item in pending:
        code = str(item[0])
        record = records.get(code) or AttemptRecord()
        scoped_failures = int(record.failures) if record.in_scope(period) else 0
        if scoped_failures:
            failures[code] = scoped_failures
        if record.is_degraded(period):
            degraded.append((code, str(item[1])))
            continue
        if policy.is_due(record, now, period):
            ready.append((code, str(item[1])))
            continue
        blocked.append((code, str(item[1])))
        moment = policy.next_attempt_at(record)
        if moment is not None:
            next_attempt[code] = moment
    return CooldownPlan(
        ready=tuple(ready),
        blocked=tuple(blocked),
        degraded=tuple(degraded),
        failures=failures,
        next_attempt=next_attempt,
    )


def dump_records(records: Mapping[str, AttemptRecord]) -> dict[str, dict[str, Any]]:
    """`{code: AttemptRecord}` → 可直接 `json.dumps` 的 `data_refresh_state` 值。"""
    payload: dict[str, dict[str, Any]] = {}
    for code, record in records.items():
        payload[str(code)] = {
            "failures": int(record.failures),
            "last_attempt": _iso(record.last_attempt),
            "period": record.period,
            "degraded_at": _iso(record.degraded_at),
        }
    return payload


def parse_records(payload: Any) -> dict[str, AttemptRecord]:
    """`data_refresh_state` 值 → `{code: AttemptRecord}`（兼容旧格式）。

    旧格式是 `{code: "2026-11-21T18:22:39+00:00"}`（只有时间戳、没有次数）——
    按"已失败 1 次、从未降级"读入。**不做猜测**：认不出的值直接丢掉
    （宁可让它重排一次队，也不能凭空持久化一个降级标记）。
    """
    if not isinstance(payload, Mapping):
        return {}
    records: dict[str, AttemptRecord] = {}
    for code, raw in payload.items():
        record = _parse_record(raw)
        if record is not None:
            records[str(code)] = record
    return records


def prune_records(
    records: Mapping[str, AttemptRecord],
    *,
    now: datetime,
    keep_days: int,
    period: str | None = None,
) -> dict[str, AttemptRecord]:
    """丢掉过老账本。

    **降级记录只要还是当前报告期就永不清理** —— 清掉 = 复活，会再造一个
    "永久补不上"的域；期次变了之后它与普通老账本一起过期。
    """
    cutoff = now - timedelta(days=max(0, int(keep_days)))
    kept: dict[str, AttemptRecord] = {}
    for code, record in records.items():
        if record.is_degraded(period):
            kept[str(code)] = record
            continue
        if record.last_attempt is not None and record.last_attempt >= cutoff:
            kept[str(code)] = record
    return kept


def describe_plan(plan: CooldownPlan, *, policy: CooldownPolicy) -> str:
    """一行日志用的窗口描述："失败分布 + 下次可试区间"（`remaining` 可解释化）。

    线上事故里日志只有一句"全部处于失败冷却"，看不出**失败几次、何时可试**；
    这一行补上这两个数，`remaining=102 & targeted=0` 才能自证。
    """
    parts = [
        f"ready={len(plan.ready)}",
        f"cooling={len(plan.blocked)}",
        f"degraded={len(plan.degraded)}",
    ]
    histogram = plan.histogram()
    if histogram:
        parts.append(
            "失败次数分布="
            + ",".join(f"{times}次×{count}" for times, count in histogram.items())
        )
    if plan.next_attempt:
        moments = sorted(plan.next_attempt.values())
        parts.append(
            f"下次可试 {_iso(moments[0])} ~ {_iso(moments[-1])}"
        )
    sample = plan.sample()
    if sample:
        parts.append(
            "样本="
            + ",".join(
                f"{row['code']}({row['failures']}次,"
                f"{'已降级' if row['degraded'] else row['next_attempt_at']})"
                for row in sample
            )
        )
    parts.append(f"阈值=连续失败≥{policy.degrade_after}次降级")
    return "；".join(parts)


def _parse_record(raw: Any) -> AttemptRecord | None:
    if isinstance(raw, str):
        moment = parse_iso(raw)
        if moment is None:
            return None
        return AttemptRecord(failures=1, last_attempt=moment)
    if not isinstance(raw, Mapping):
        return None
    last_attempt = parse_iso(raw.get("last_attempt"))
    degraded_at = parse_iso(raw.get("degraded_at"))
    if last_attempt is None and degraded_at is None:
        return None
    try:
        failures = int(raw.get("failures") or 0)
    except (TypeError, ValueError):
        failures = 0
    raw_period = raw.get("period")
    period = str(raw_period)[:10] if raw_period else None
    return AttemptRecord(
        failures=max(0, failures),
        last_attempt=last_attempt,
        period=period,
        degraded_at=degraded_at,
    )


def _iso(moment: datetime | None) -> str | None:
    return moment.isoformat() if moment is not None else None
