"""修复科创板成交量被放大 100 倍（reports/131 §9.2 P0-1）。

问题
----
`app/core/adapters/tencent_adapter.py` 旧实现**无条件**把腾讯 K 线的
`bar[5] * 100`（注释假定腾讯成交量单位是「手」）。主板/创业板确实如此，
但腾讯对**科创板（688/689）直接返回股数**，于是科创板成交量被放大 100 倍：

- 688111 金山办公 2026-07-30 = 12,675,928 股（换手 2.7%）；
  2026-07-31 = 2,873,692,500 股（换手 619%），单日跳 227 倍；
- 2026-11-13 全市场横向：科创板 ``volume/circ_shares`` 中位 1.9396（194%），
  其他板块 0.0169（1.7%）——相差约 115 倍，物理上不可能；
- 影响 ``price_daily_raw`` / ``price_daily_qfq`` 各 4.5 万行 / 612 只，
  下游 ``indicator_snapshot.avg_volume`` 533 只偏大 100 倍。

断点在 **2026-07-31**：当天价格主链整体切到腾讯。适配器守卫已同步修好
（科创板不乘 100 + 换手 >500% 量级自检兜底），本脚本负责**修历史**。

判定（不是"按日期一刀切"，每只股票/每张表独立判）
--------------------------------------------------
对每只 688/689 股票、在 ``--since`` 之后：

1. **定位断点**：找 ``since`` 之后第一根"成交量 / 上一交易日成交量 > --row-jump(50)"
   的 bar（单位切换当天必然出现这种跳变）。找不到就把 ``since`` 当断点。
2. **确认是单位错而不是真实放量**（窗口中位数判据，四选一）：
   - 基线可信（断点前 20 行的 ``volume/circ_shares`` 中位数 ≤ ``--clean-baseline-turnover``(0.5)）
     → 要求 **后窗/前窗成交量中位数 > --ratio-threshold(10)**；
   - 基线自身就被放大（断点前中位换手 > 0.5）→ 该股该表已被证明有单位问题，
     只要求后窗中位换手 > ``--polluted-baseline-turnover``(0.2)；
   - 无基线（断点后才上市）→ 要求后窗中位换手 > ``--no-baseline-turnover``(3.0)；
   - 无流通股本且无基线 → 无法判定，跳过并在报告里列出。
3. **逐行护栏**：若该行 ``turnover/volume/close`` 落在 [0.5, 2]（成交量与成交额
   自洽），说明这一行单位是对的（例如当天来自别的源），**不除**。

通过 1+2 的股票，把断点之后（且 ≥ ``--since``）的 ``volume`` 除以 100。

幂等性（自证）
--------------
修复后同一套判据必须**再也找不到断点、也过不了中位数确认**：

- 第 1 步的 50 倍跳变随 ``/100`` 一起消失（688111 由 227 倍变成 2.27 倍）；
- 第 2 步的比值/换手中位数同步降 100 倍（>10 的比值 → ~1；
  0.2/0.5/3.0 的换手门槛 → 真实 1%~3%）；
- 第 3 步逐行护栏只会更安全（修复后 vwap/close ≈ 100，不再判"自洽"，
  但股票级判据已经不触发）。

因此**重复执行 --yes 的影响行数必然是 0**（脚本会把 0 行打印出来；``--report``
可对最近一次备份做一次真实值审计）。备份（parquet + plan.json）落在
``.planning/maintenance-backup-star-volume-<时间戳>-<attempt 唯一后缀>/``，
每次 apply/restore 尝试独占一个目录（绝不覆盖上一次的 plan/guard），
可用 ``--restore <目录>`` 回滚。

用法
----
    # 1) dry-run（默认，只读、不写库）
    python scripts/repair_star_volume_x100.py

    # 2) 正式修复（备份 + 单写者锁 + 单事务）
    python scripts/repair_star_volume_x100.py --yes

    # 3) 顺带重算 indicator_snapshot.avg_volume（见下）
    python scripts/repair_star_volume_x100.py --yes --recompute-avg-volume

    # 4) 回滚（把备份里的原始 volume 写回）
    python scripts/repair_star_volume_x100.py --restore .planning/maintenance-backup-star-volume-20261117_101500 --yes

``--since`` 接受 ``YYYY-MM-DD``，并兼容既有的紧凑 ``YYYYMMDD`` 写法：两者都会
canonicalize 成 ``YYYY-MM-DD`` 再参与边界比较/写进 plan.json，日期次序语义不变
（紧凑写法不再因为字符串序错位而静默 0 行）。它必须是字符串；``int``/``bool``/
``None`` 一律参数错误（exit 2），不允许 ``str()`` 后"巧合"变成日期。

恢复（--restore）的完整性保证
------------------------------
回滚必须与修复时的计划严格对账，任何一项不通过都**整体回滚、不写一行**：

- 备份目录里必须有**同目录** ``plan.json``，且计划表集恰好是
  ``price_daily_raw`` / ``price_daily_qfq`` 两张表；计划本身必须自洽：
  ``stock_code`` 唯一、``boundary`` 是真实日期、逐股 ``rows`` 之和等于
  ``row_count``、``items`` 数等于 ``stock_count``；
- ``plan.json`` 的 ``boundary`` 与备份的 ``MIN(trade_date)`` 共用**同一个**
  日期校验：只接受 ``YYYY-MM-DD`` 或紧凑 ``YYYYMMDD`` 字符串（内部统一
  canonicalize 成 ``YYYY-MM-DD`` 再比较）；``NULL`` / ``int`` / ``bool`` /
  ``datetime`` / 带时间的 timestamp 等一律 ``RestoreIntegrityError``（exit 4），
  绝不先 ``str(value)`` 后靠字符串巧合通过；备份里存在 ``trade_date IS NULL``
  的行同样直接拒绝；
- **逐股 items 真正参与校验**（不能只比总行数）：备份每只股票的行数必须等于
  plan.json 的 ``rows``（``rows == 0`` 的股票允许没有备份行），备份里的
  ``stock_code`` 不得越出计划，且每行 ``trade_date`` 不早于该股票的
  ``boundary``；
- 逐表校验 parquet 的 schema、重复键、volume 有限性（NaN/±Inf 在 UPDATE 前
  硬拒绝，零 volume 合法）、目标表键集与精确 JOIN 数，并核对计划总行数与
  备份实际行数；
- 校验、写前快照、更新、恢复后逐值/计数复查都在**同一把单写者锁 + 同一事务**
  内完成；缺件不再 warning 跳过后报成功；
- 修复路径同样在取锁后重验计划（逐股行数与备份内容），陈旧计划整体放弃；
- 每次 apply/restore 的备份目录都带唯一后缀：同一秒内多次尝试也不会覆盖
  ``plan.json`` / ``*.before-restore.parquet``，旧文件只增不删。

作用域诚实声明：plan.json 是**操作者授权**的 ``(stock_code, boundary, rows)``
范围（生成时 dry-run 的产物）。恢复只证明「备份 == 计划 == 当前库的键集」三者
一致，并保证非法/越界/缺件输入整体回滚、旧值一行不动；它**不是**密码学意义上的
防篡改——同时亲手改写 plan.json 与 parquet 的人可以构造彼此一致、但并非原始
事实的备份；它也**不承诺**恢复"完整事实交易日集合"，只恢复计划内且备份中实际
存在的行。不要把它宣传成 "fully guarded"。

退出码：0 = 成功（含 dry-run）；2 = 参数/路径错误；3 = 有别的写者持库
（``UpdateLockError`` 与 ``DuckDBWriteLockError`` 走同一条失败路径）；
4 = 恢复完整性校验失败（已回滚）；5 = 修复计划在取锁后已陈旧（已回滚）。

``avg_volume`` 说明：``indicator_snapshot.avg_volume`` 是行情主链"最近 20 个
连续交易日 raw volume 的均值"（``app/core/indicators/calculator.py``
``_calc_technical``）。2026-07-31 至今（≈71 个交易日）远多于 20 日，所以受影响
股票最近 20 行**全部**在被修区间内时，``avg_volume / 100`` 与重算结果等价——
脚本只对"最近 20 行都落在修复集里"的股票做这一步；不满足的股票不猜数，
在输出里列出并提示主控跑 ``vd data compute_indicators`` 走完整重算。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
import re
import statistics
import sys
import uuid
from collections.abc import Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.storage.duckdb_store import (  # noqa: E402
    DuckDBStore,
    DuckDBWriteLockError,
)
from app.core.storage.path_policy import (  # noqa: E402
    DatabasePathSet,
    PathIsolationError,
    resolve_and_validate_paths,
)
from app.core.storage.update_lock import (  # noqa: E402
    UpdateLockError,
    exclusive_update,
)
from scripts._maintenance_safety import (  # noqa: E402
    BackupCoverageError,
    require_update_backup_coverage,
    reserve_backup_attempt,
    resolve_backup_root,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("repair_star_volume_x100")

TABLES: tuple[str, ...] = ("price_daily_raw", "price_daily_qfq")
STAR_PREFIXES: tuple[str, ...] = ("688", "689")
DEFAULT_SINCE = "2026-07-31"
#: 放大倍数（腾讯 bar[5] 被多乘的那个 100）
INFLATION = 100.0

#: 断点前预读天数：只需覆盖 20 个交易日的基线窗口，多留余量以跨长假
LOOKBACK_DAYS = 400

#: 逐行成交额自洽区间：turnover/volume/close 落在此区间 → 该行单位正确
VWAP_LOW, VWAP_HIGH = 0.5, 2.0

#: 允许进入动态 SQL 的表（allowlist sink 的定义域，与修复范围同源）
_DML_TABLES: tuple[str, ...] = TABLES

#: 有别的写者持库时的退出码（UpdateLockError 与 DuckDBWriteLockError 共用）
_WRITE_LOCK_EXIT_CODE = 3

#: 备份目录名前缀（保持既有可识别约定；attempt 后缀保证每次尝试唯一）
_BACKUP_PREFIX = "maintenance-backup-star-volume-"


def _dml_table(table: str) -> str:
    """动态 SQL 表名的**唯一**出口（allowlist sink）。

    刻意写成「常量 return + 拒绝分支」：静态分析只需看这几行就能确认返回的
    永远是两个字面量之一，调用方传入的任何字符串都不可能进入 SQL。所有拼接
    表名/临时表名的语句都必须先经过本函数，别的写法一律视为违规。
    """
    if table == "price_daily_raw":
        return "price_daily_raw"
    if table == "price_daily_qfq":
        return "price_daily_qfq"
    raise ValueError(f"拒绝动态表名 {table!r}：DML 只允许 {_DML_TABLES}")


def _require_positive_finite(name: str, value: float) -> float:
    """参数必须有限且 > 0（NaN/Inf/0/负数一律拒绝，绝不带进 SQL 或窗口）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} 必须是数值，实际 {value!r}")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError(f"{name} 必须有限且 > 0，实际 {value!r}")
    return number


def _sql_literal(value: str) -> str:
    """把路径转成 DuckDB 字符串字面量（单引号翻倍）。

    ``COPY ... TO`` 的目标路径按字面量写入 SQL（不绑定参数），因此必须做完整
    转义；含 NUL 的路径 DuckDB 无法表示，直接拒绝。
    """
    if "\x00" in value:
        raise ValueError("路径不能包含 NUL 字符")
    return "'" + value.replace("'", "''") + "'"


class StalePlanError(RuntimeError):
    """dry-run 计划在取锁后已不再成立（数据被别的写者改过），必须整体放弃。"""


class RestoreIntegrityError(RuntimeError):
    """备份/计划/库三者不一致；恢复必须整体回滚，禁止跳过或降级成 warning。"""


class _InvalidRestoreDate(ValueError):
    """日期字段不是合法的 ``YYYY-MM-DD`` / 紧凑 ``YYYYMMDD`` 字符串。"""


_EXTENDED_OR_COMPACT_DATE = re.compile(r"\A(?:\d{4}-\d{2}-\d{2}|\d{8})\Z")


def _parse_iso_date(value: object, *, label: str) -> date:
    """全脚本唯一的日期解析出口（``Options.since`` / plan boundary / 备份 MIN）。

    - 只接受 ``YYYY-MM-DD`` 或既有紧凑写法 ``YYYYMMDD``（后者的字符串序与日期序
      不一致，所以必须 canonicalize 成 ``date`` 再比较）；week-date、带时间的
      timestamp、``'None'`` 等一律拒绝；
    - **不做** ``str(value)`` 兜底：``int``/``bool``/``None`` 不能因为字符串化
      "巧合"变成合法日期（Python 3.11+ 的 ``date.fromisoformat('20260731')``
      会接受，这正是旧实现的洞）；
    - ``datetime`` 是 ``date`` 的子类，必须显式拒绝，避免 timestamp 混进交易日。
    """
    if isinstance(value, datetime):
        raise _InvalidRestoreDate(
            f"{label} 不是日期（不接受 timestamp 类型）：{value!r}"
        )
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise _InvalidRestoreDate(
            f"{label} 不是日期字符串（实际类型 {type(value).__name__}）：{value!r}"
        )
    if _EXTENDED_OR_COMPACT_DATE.fullmatch(value) is None:
        raise _InvalidRestoreDate(f"{label} 不是合法 ISO 日期（YYYY-MM-DD）：{value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise _InvalidRestoreDate(
            f"{label} 不是合法 ISO 日期（YYYY-MM-DD）：{value!r}"
        ) from error


def _restore_date(value: object, *, label: str) -> date:
    """恢复侧日期入口：非法日期 = 备份/计划不一致（``RestoreIntegrityError``）。"""
    try:
        return _parse_iso_date(value, label=label)
    except _InvalidRestoreDate as error:
        raise RestoreIntegrityError(str(error)) from error


def _raise_write_lock_exit(error: UpdateLockError | DuckDBWriteLockError) -> NoReturn:
    """两种真实写锁异常的**唯一**出口：同一条日志形态 + 同一个退出码 3。

    旧实现只捕捉 UpdateLockError；DuckDBStore 自己的写锁超时抛的是
    DuckDBWriteLockError（app/core/storage/duckdb_store.py），于是 apply/restore
    两条路径都会裸 traceback。这里把两类锁异常统一成"可观测失败 + exit 3"，
    且只捕获锁异常（SQL/非法备份异常照旧向上抛）。
    """
    kind = "更新锁" if isinstance(error, UpdateLockError) else "DuckDB 写锁"
    logger.error("有别的写者正在持库（%s），稍后重试：%s", kind, error)
    raise SystemExit(_WRITE_LOCK_EXIT_CODE) from error


# ─── 数据结构 ──────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Bar:
    trade_date: str
    volume: float
    turnover: float | None
    close: float | None


@dataclass
class FixItem:
    """一只股票 + 一张表的修复计划。"""

    stock_code: str
    boundary: str
    rows: int
    reason: str
    ratio: float | None
    pre_median: float | None
    post_median: float
    pre_turnover: float | None
    post_turnover: float | None
    guarded_rows: int = 0

    def as_dict(self, table: str) -> dict[str, Any]:
        return {
            "table": table,
            "stock_code": self.stock_code,
            "boundary": self.boundary,
            "rows": self.rows,
            "reason": self.reason,
            "ratio_post_over_pre": self.ratio,
            "pre_median_volume": self.pre_median,
            "post_median_volume": self.post_median,
            "pre_median_turnover": self.pre_turnover,
            "post_median_turnover": self.post_turnover,
            "guarded_rows": self.guarded_rows,
        }


@dataclass
class TablePlan:
    table: str
    items: list[FixItem] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)

    @property
    def stock_count(self) -> int:
        return len(self.items)

    @property
    def row_count(self) -> int:
        return sum(item.rows for item in self.items)

    @property
    def guarded_rows(self) -> int:
        return sum(item.guarded_rows for item in self.items)


@dataclass
class Options:
    since: str = DEFAULT_SINCE
    row_jump: float = 50.0
    ratio_threshold: float = 10.0
    baseline_window: int = 20
    clean_baseline_turnover: float = 0.5
    polluted_baseline_turnover: float = 0.2
    no_baseline_turnover: float = 3.0

    def __post_init__(self) -> None:
        try:
            # 与恢复侧 plan boundary / 备份 MIN(trade_date) 共用同一个日期校验：
            # 只接受字符串（YYYY-MM-DD / 紧凑 YYYYMMDD），拒绝 int/bool/None 靠
            # str() 巧合"变成"日期；canonicalize 后参与边界比较并写进 plan.json。
            self.since = _parse_iso_date(self.since, label="since").isoformat()
        except _InvalidRestoreDate as error:
            raise ValueError(f"since 必须是 YYYY-MM-DD：{self.since!r}") from error
        self.row_jump = _require_positive_finite("row_jump", self.row_jump)
        self.ratio_threshold = _require_positive_finite(
            "ratio_threshold", self.ratio_threshold
        )
        self.clean_baseline_turnover = _require_positive_finite(
            "clean_baseline_turnover", self.clean_baseline_turnover
        )
        self.polluted_baseline_turnover = _require_positive_finite(
            "polluted_baseline_turnover", self.polluted_baseline_turnover
        )
        self.no_baseline_turnover = _require_positive_finite(
            "no_baseline_turnover", self.no_baseline_turnover
        )
        if isinstance(self.baseline_window, bool) or not isinstance(
            self.baseline_window, int
        ):
            raise ValueError(f"baseline_window 必须是整数，实际 {self.baseline_window!r}")
        if self.baseline_window <= 0:
            raise ValueError(f"baseline_window 必须 > 0，实际 {self.baseline_window!r}")


# ─── 读数 ──────────────────────────────────────────────────────────────


def _load_circ_shares(duck: DuckDBStore) -> dict[str, float]:
    rows = duck.read_query(
        "SELECT stock_code, circ_shares FROM stock_meta "
        "WHERE circ_shares IS NOT NULL AND circ_shares > 0"
    )
    return {str(row["stock_code"]): float(row["circ_shares"]) for row in rows}


def _load_series(duck: DuckDBStore, table: str, since: str) -> dict[str, list[Bar]]:
    """读 688/689 的日线序列（含 ``since`` 之前一个基线窗口）。

    只读 SELECT；表名经 ``_dml_table`` 白名单出口，值全部参数绑定。
    """
    name = _dml_table(table)
    start = (_parse_iso_date(since, label="since") - timedelta(days=LOOKBACK_DAYS)).isoformat()
    prefixes = " OR ".join(f"stock_code LIKE '{prefix}%'" for prefix in STAR_PREFIXES)
    rows = duck.read_query(
        f"""SELECT stock_code, trade_date, volume, turnover, close
            FROM {name}
            WHERE ({prefixes})
              AND trade_date >= CAST(? AS DATE)
              AND volume IS NOT NULL
            ORDER BY stock_code, trade_date""",
        [start],
    )
    series: dict[str, list[Bar]] = {}
    for row in rows:
        trade_date = row["trade_date"]
        series.setdefault(str(row["stock_code"]), []).append(
            Bar(
                trade_date=trade_date.isoformat() if isinstance(trade_date, date) else str(trade_date),
                volume=float(row["volume"]),
                turnover=float(row["turnover"]) if row["turnover"] is not None else None,
                close=float(row["close"]) if row["close"] is not None else None,
            )
        )
    return series


# ─── 判定 ──────────────────────────────────────────────────────────────


def _is_turnover_consistent(bar: Bar) -> bool:
    """该行成交量与成交额自洽（→ 单位正确，不许再除 100）。"""
    if not bar.turnover or not bar.close or bar.volume <= 0 or bar.close <= 0:
        return False
    implied_vwap = bar.turnover / bar.volume
    ratio = implied_vwap / bar.close
    return VWAP_LOW <= ratio <= VWAP_HIGH


def _locate_boundary(sequence: Sequence[Bar], since: str, row_jump: float) -> str:
    """``since`` 之后第一根"成交量 / 上一交易日成交量 > row_jump"的 bar 的日期。"""
    for index, bar in enumerate(sequence):
        if bar.trade_date < since or index == 0:
            continue
        previous = sequence[index - 1].volume
        if previous > 0 and bar.volume / previous > row_jump:
            return bar.trade_date
    return since


def _median(values: Sequence[float]) -> float | None:
    return statistics.median(values) if values else None


def _classify(
    *,
    pre_median: float | None,
    post_median: float,
    circ: float | None,
    options: Options,
) -> tuple[bool, str]:
    """窗口中位数判据：是不是单位错（而不是真实放量）。"""
    pre_turnover = (pre_median / circ) if (pre_median and circ) else None
    post_turnover = (post_median / circ) if circ else None
    if pre_median and (pre_turnover is None or pre_turnover <= options.clean_baseline_turnover):
        return post_median / pre_median > options.ratio_threshold, "ratio"
    if pre_median and post_turnover is not None:
        return post_turnover > options.polluted_baseline_turnover, "baseline-polluted"
    if post_turnover is not None:
        return post_turnover > options.no_baseline_turnover, "no-baseline"
    return False, "undecided"


def build_table_plan(
    table: str,
    series: dict[str, list[Bar]],
    circ_shares: dict[str, float],
    options: Options,
) -> TablePlan:
    plan = TablePlan(table=table)
    for stock_code in sorted(series):
        sequence = series[stock_code]
        pre = [bar for bar in sequence if bar.trade_date < options.since][-options.baseline_window:]
        post = [bar for bar in sequence if bar.trade_date >= options.since]
        if not post:
            continue
        boundary = _locate_boundary(sequence, options.since, options.row_jump)
        segment = [bar for bar in post if bar.trade_date >= boundary][: options.baseline_window]
        if not segment:
            continue
        pre_median = _median([bar.volume for bar in pre])
        post_median = statistics.median([bar.volume for bar in segment])
        circ = circ_shares.get(stock_code)
        hit, reason = _classify(
            pre_median=pre_median, post_median=post_median, circ=circ, options=options
        )
        pre_turnover = (pre_median / circ) if (pre_median and circ) else None
        post_turnover = (post_median / circ) if circ else None
        ratio = (post_median / pre_median) if pre_median else None
        if not hit:
            plan.skipped.append(
                {
                    "stock_code": stock_code,
                    "reason": reason,
                    "rows": len(post),
                    "boundary": boundary,
                    "ratio_post_over_pre": round(ratio, 3) if ratio else None,
                    "pre_median_turnover": round(pre_turnover, 4) if pre_turnover else None,
                    "post_median_turnover": round(post_turnover, 4) if post_turnover else None,
                }
            )
            continue
        target = [bar for bar in post if bar.trade_date >= boundary]
        guarded = sum(1 for bar in target if _is_turnover_consistent(bar))
        plan.items.append(
            FixItem(
                stock_code=stock_code,
                boundary=boundary,
                rows=len(target) - guarded,
                reason=reason,
                ratio=round(ratio, 3) if ratio else None,
                pre_median=pre_median,
                post_median=post_median,
                pre_turnover=pre_turnover,
                post_turnover=post_turnover,
                guarded_rows=guarded,
            )
        )
    return plan


def build_plan(duck: DuckDBStore, options: Options) -> list[TablePlan]:
    circ_shares = _load_circ_shares(duck)
    return [
        build_table_plan(table, _load_series(duck, table, options.since), circ_shares, options)
        for table in TABLES
    ]


# ─── 只读体检（修复前/后同一口径，用于验收对照）───────────────────────


def turnover_health(duck: DuckDBStore) -> list[dict[str, Any]]:
    """科创板 vs 其他板块的 ``volume/circ_shares`` 中位数（只读 SELECT）。"""
    rows = duck.read_query(
        """WITH latest AS (SELECT MAX(trade_date) AS d FROM price_daily_raw)
           SELECT CASE WHEN p.stock_code LIKE '688%' OR p.stock_code LIKE '689%'
                       THEN 'STAR' ELSE 'OTHER' END AS board,
                  COUNT(*) AS n_rows,
                  ROUND(MEDIAN(p.volume / m.circ_shares), 4) AS median_turnover_ratio
           FROM price_daily_raw p
           JOIN stock_meta m USING (stock_code)
           JOIN latest ON p.trade_date = latest.d
           WHERE m.circ_shares > 0 AND p.volume IS NOT NULL AND p.volume > 0
           GROUP BY 1 ORDER BY 1"""
    )
    return [dict(row) for row in rows]


# ─── 写库 ──────────────────────────────────────────────────────────────


def _backup_dir(root: Path, *, paths: DatabasePathSet | None = None) -> Path:
    """为**一次** apply/restore attempt 建独占备份目录（task-232 接入共享事实）。

    保留 ``maintenance-backup-star-volume-`` 前缀与随机后缀命名（同一秒/随机碰撞
    都会继续换后缀重试），但锚点校验与原子唯一分配统一走
    ``scripts._maintenance_safety.reserve_backup_attempt``：不覆盖、不删旧文件、
    不 sleep。

    task-236 安全契约（**公共 API 兼容性变化**）：旧签名 ``_backup_dir(root)``
    不再把 ``root`` 自授权成 ``run_root``/``project_root``。缺少经过
    ``DatabasePathSet.validate()`` 校验的真实 ``paths`` 时直接抛
    ``PathIsolationError``；缺省不会回退到正式 env，也不会重算 data 根。
    生产 ``apply_plan``/``restore_backup`` 均传入 ``resolve_and_validate_paths()``
    得到的真实 ``paths``；只读恢复来源 ``directory`` 与写靶 ``guard_root`` 的
    分离保持不变。
    """
    if paths is None:
        raise PathIsolationError(
            "备份目录缺少已验证路径上下文（paths）：拒绝把 root 自授权为 "
            "run_root/project_root；请传入经 DatabasePathSet.validate() 校验的 "
            "TEST/STAGING/正式 DatabasePathSet"
        )
    if not isinstance(paths, DatabasePathSet):
        raise PathIsolationError(
            f"备份目录的 paths 必须是已验证 DatabasePathSet，实际 {type(paths).__name__}"
        )
    paths.validate()
    env, run_root, project_root = paths.env, paths.run_root, PROJECT_ROOT
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")

    def _name(_ordinal: int) -> str:
        return f"{_BACKUP_PREFIX}{stamp}-{uuid.uuid4().hex[:12]}"

    return reserve_backup_attempt(
        root,
        env=env,
        run_root=run_root,
        project_root=project_root,
        name_factory=_name,
        max_attempts=64,
    )


def _create_keys_table(conn: Any, table: str, plan: TablePlan) -> None:
    name = _dml_table(table)
    conn.execute(
        f"CREATE OR REPLACE TEMP TABLE _star_fix_{name}(stock_code VARCHAR, boundary VARCHAR)"
    )
    if plan.items:
        conn.executemany(
            f"INSERT INTO _star_fix_{name} VALUES (?, ?)",
            [(item.stock_code, item.boundary) for item in plan.items],
        )


_VWAP_GUARD_SQL = (
    "NOT (t.turnover IS NOT NULL AND t.close IS NOT NULL AND t.close > 0 AND t.volume > 0 "
    "AND (t.turnover / t.volume) / t.close BETWEEN ? AND ?)"
)

#: 两条 UPDATE 都写成**字面量 SQL**：表名不进 f-string，静态扫描器能直接看到
#: 常量表名；_dml_table 只负责白名单分派与拒绝，两者合起来才允许执行。
_APPLY_SQL_RAW = (
    "UPDATE price_daily_raw AS t SET volume = t.volume / ? "
    "WHERE t.stock_code = ? AND t.trade_date >= CAST(? AS DATE) "
    "AND t.volume IS NOT NULL AND " + _VWAP_GUARD_SQL
)
_APPLY_SQL_QFQ = (
    "UPDATE price_daily_qfq AS t SET volume = t.volume / ? "
    "WHERE t.stock_code = ? AND t.trade_date >= CAST(? AS DATE) "
    "AND t.volume IS NOT NULL AND " + _VWAP_GUARD_SQL
)
_RESTORE_UPDATE_SQL_RAW = (
    "UPDATE price_daily_raw AS t SET volume = r.volume "
    "FROM read_parquet(?) r "
    "WHERE t.stock_code = r.stock_code AND t.trade_date = r.trade_date"
)
_RESTORE_UPDATE_SQL_QFQ = (
    "UPDATE price_daily_qfq AS t SET volume = r.volume "
    "FROM read_parquet(?) r "
    "WHERE t.stock_code = r.stock_code AND t.trade_date = r.trade_date"
)


def _backup_table(conn: Any, table: str, plan: TablePlan, target: Path) -> int:
    """``COPY`` 受影响行（与 UPDATE 完全同一谓词）到 parquet。"""
    name = _dml_table(table)
    copy_target = _sql_literal(str(target))
    if not plan.items:
        conn.execute(
            f"COPY (SELECT * FROM {name} WHERE FALSE) TO {copy_target} (FORMAT PARQUET)"
        )
        return 0
    conn.execute(
        f"""COPY (
                SELECT t.* FROM {name} t
                JOIN _star_fix_{name} k
                  ON k.stock_code = t.stock_code AND t.trade_date >= CAST(k.boundary AS DATE)
                WHERE t.volume IS NOT NULL AND {_VWAP_GUARD_SQL}
                ORDER BY t.stock_code, t.trade_date
            ) TO {copy_target} (FORMAT PARQUET, COMPRESSION ZSTD)""",
        [VWAP_LOW, VWAP_HIGH],
    )
    return int(
        conn.execute(
            f"""SELECT COUNT(*) FROM {name} t
                JOIN _star_fix_{name} k
                  ON k.stock_code = t.stock_code AND t.trade_date >= CAST(k.boundary AS DATE)
                WHERE t.volume IS NOT NULL AND {_VWAP_GUARD_SQL}""",
            [VWAP_LOW, VWAP_HIGH],
        ).fetchone()[0]
    )


def _assert_backup_matches_plan(conn: Any, table: str, plan: TablePlan, target: Path) -> None:
    """取锁后重验：备份里的逐股行数必须与计划一一对应。

    ``plan`` 是 dry-run 时算出来的；拿到写锁之前别的写者可能改过库。行数不等
    就说明计划已陈旧，必须整体放弃，绝不能"照着旧计划改"。
    """
    name = _dml_table(table)
    rows = conn.execute(
        "SELECT stock_code, COUNT(*) FROM read_parquet(?) GROUP BY stock_code",
        [str(target)],
    ).fetchall()
    actual = {str(row[0]): int(row[1]) for row in rows}
    # 全被成交额自检保护（rows == 0）的股票不会出现在备份里，不能算作缺失。
    expected = {item.stock_code: item.rows for item in plan.items if item.rows > 0}
    if actual != expected:
        raise StalePlanError(
            f"{name}: 取锁后备份内容与计划不一致"
            f"（计划 {len(expected)} 只 / {plan.row_count} 行；"
            f"实际 {len(actual)} 只 / {sum(actual.values())} 行）"
            " —— 计划已陈旧，本次未写入任何行"
        )


_indicator_coverage_binding: ContextVar[
    tuple[object, Path, Path, DatabasePathSet] | None
] = ContextVar("vd_x100_indicator_coverage_binding", default=None)


def _bind_indicator_coverage(
    conn: Any,
    *,
    backup_dir: Path,
    backup_path: Path,
    paths: DatabasePathSet,
) -> Token:
    """锁内把本次 apply_plan 真实创建的 indicator artifact 绑定给 helper。

    返回 ContextVar Token；调用方必须在 finally 中
    _reset_indicator_coverage(token)，不能跨 invocation 覆盖或泄漏。绑定值
    含本次真实 conn、真实 backup_dir、exact Parquet 路径与已验证 paths。
    """
    return _indicator_coverage_binding.set(
        (conn, backup_dir, backup_path, paths)
    )


def _reset_indicator_coverage(token: Token) -> None:
    """按 Token 复位 ContextVar（必须在设置它的同一上下文/调用方 finally）。"""
    _indicator_coverage_binding.reset(token)


@contextlib.contextmanager
def _indicator_coverage_scope(
    conn: Any,
    *,
    backup_dir: Path,
    backup_path: Path,
    paths: DatabasePathSet,
):
    """调用方 with-binding：同一 conn + 真实 backup_dir + exact Parquet 路径

    作用于原 _recompute_avg_volume；成功/异常/连续调用退出时按 Token 恢复绑定
    前的 ContextVar 值，不跨 invocation 泄漏。
    """
    token = _bind_indicator_coverage(
        conn,
        backup_dir=backup_dir,
        backup_path=backup_path,
        paths=paths,
    )
    try:
        yield
    finally:
        _reset_indicator_coverage(token)


def _apply_table(
    conn: Any,
    table: str,
    plan: TablePlan,
    multiplier: float,
    *,
    backup_dir: Path | None = None,
    paths: DatabasePathSet | None = None,
) -> int:
    """把受影响行的 volume 除以倍率（同一事务内，逐股一次）。返回实际更新行数。

    task-259：每组 (table, plan.item) 的真实 UPDATE SQL + 同参数 cohort 在执行
    前都必须证明其将触及的旧主键全部存在于本次 backup_dir 中对应表的 parquet；
    先对所有 item 完成覆盖证明，再执行任何 UPDATE（失败时不发生 DML）。
    """
    name = _dml_table(table)
    if name == "price_daily_raw":
        sql = _APPLY_SQL_RAW
    elif name == "price_daily_qfq":
        sql = _APPLY_SQL_QFQ
    else:  # pragma: no cover - _dml_table 已经拒绝其它表名
        raise ValueError(f"拒绝动态表名 {name!r}")
    if backup_dir is None or paths is None:
        raise BackupCoverageError(
            "_apply_table 必须提供已验证的 backup_dir/paths 才能执行写前主键覆盖校验"
        )
    guarded: list[tuple[str, list[Any]]] = []
    for item in plan.items:
        params = [multiplier, item.stock_code, item.boundary, VWAP_LOW, VWAP_HIGH]
        coverage = require_update_backup_coverage(
            conn,
            table=name,
            update_sql=sql,
            params=params,
            primary_key=("stock_code", "trade_date"),
            backup_path=backup_dir / f"{name}.parquet",
            backup_dir=backup_dir,
            paths=paths,
        )
        logger.info(
            "[COVERAGE] %s stock_code=%s：写前目标 %d 行全部命中备份 %s",
            name,
            item.stock_code,
            coverage.target_row_count,
            coverage.backup_path.name,
        )
        guarded.append((sql, params))
    total = 0
    for sql, params in guarded:
        changed = conn.execute(sql, params).fetchall()
        total += int(changed[0][0]) if changed else 0
    return total


def _recompute_avg_volume(
    conn: Any,
    stock_codes: Sequence[str],
    window: int,
    clean_turnover: float,
) -> tuple[int, list[str]]:
    """对"最近 window 行均已不再异常"的股票，把 avg_volume 除以 100。

    ``indicator_snapshot.avg_volume`` 是"最近 20 个连续交易日 raw volume 均值"。
    只有当最近 window 行的 ``volume/circ_shares`` 全部回到物理上可能的区间
    （≤ clean_turnover）时，``avg_volume / 100`` 才与该窗口全部被修等价；
    否则不猜数，交给 ``vd data compute_indicators`` 完整重算。

    返回 (已处理股票数, 需要完整重算的股票列表)。

    task-259：每次 avg_volume UPDATE 前都必须证明其将触及的旧 (stock_code,
    report_date) 主键全部存在于本次 indicator_snapshot.parquet；artifact 来自
    apply_plan 锁内 ContextVar 绑定（真实 directory/_INDICATOR_ARTIFACT）或
    调用方以 _indicator_coverage_scope/_bind_indicator_coverage 的 Token 绑定。
    未绑定时绝不 warning 后裸写：先按原 UPDATE 谓词 count 证明确实没有目标行
    才安全跳过；只要会写任何行，就在 UPDATE 前抛 BackupCoverageError。
    绑定 conn 与本次调用 conn 不一致时显式拒绝（不静默忽略或改用他人 artifact）。
    """
    binding = _indicator_coverage_binding.get()
    if binding is not None and binding[0] is not conn:
        raise BackupCoverageError(
            "ContextVar 绑定的事务 conn 与本次调用 conn 不一致；拒绝使用其他调用的备份 artifact"
        )
    handled = 0
    needs_full: list[str] = []
    multiplier = _require_positive_finite("INFLATION", INFLATION)
    coverage_args: tuple[Path, Path, DatabasePathSet] | None = (
        (binding[1], binding[2], binding[3]) if binding is not None else None
    )
    for stock_code in stock_codes:
        row = conn.execute(
            """SELECT COUNT(*), COUNT(*) FILTER (WHERE turn > ?)
               FROM (
                   SELECT p.volume / m.circ_shares AS turn
                   FROM price_daily_raw p
                   JOIN stock_meta m USING (stock_code)
                   WHERE p.stock_code = ? AND p.volume IS NOT NULL AND m.circ_shares > 0
                   ORDER BY p.trade_date DESC
                   LIMIT ?
               ) AS recent""",
            [clean_turnover, stock_code, window],
        ).fetchone()
        total, abnormal = int(row[0]), int(row[1])
        if total == 0 or abnormal > 0:
            needs_full.append(stock_code)
            continue
        if coverage_args is not None:
            coverage = require_update_backup_coverage(
                conn,
                table="indicator_snapshot",
                update_sql=(
                    "UPDATE indicator_snapshot SET avg_volume = avg_volume / ? "
                    "WHERE stock_code = ? AND avg_volume IS NOT NULL"
                ),
                params=[multiplier, stock_code],
                primary_key=("stock_code", "report_date"),
                backup_path=coverage_args[1],
                backup_dir=coverage_args[0],
                paths=coverage_args[2],
            )
            logger.info(
                "[COVERAGE] indicator_snapshot stock_code=%s：写前目标 %d 行全部命中备份 %s",
                stock_code,
                coverage.target_row_count,
                coverage.backup_path.name,
            )
        else:
            target_count = int(
                conn.execute(
                    "SELECT COUNT(*) FROM indicator_snapshot "
                    "WHERE stock_code = ? AND avg_volume IS NOT NULL",
                    [stock_code],
                ).fetchone()[0]
                or 0
            )
            if target_count == 0:
                logger.info(
                    "[COVERAGE] indicator_snapshot stock_code=%s：未提供备份 artifact "
                    "binding；原 count=0，安全 noop",
                    stock_code,
                )
                handled += 1
                continue
            raise BackupCoverageError(
                "indicator_snapshot: 未提供写前备份 artifact binding，但 "
                f"stock_code={stock_code} 的 avg_volume UPDATE 将写 {target_count} 行；拒绝写入"
            )
        # 表名是字面量 indicator_snapshot（非动态标识符），不需要经过 _dml_table；
        # 倍率与 stock_code 全部参数绑定。
        conn.execute(
            """UPDATE indicator_snapshot SET avg_volume = avg_volume / ?
               WHERE stock_code = ? AND avg_volume IS NOT NULL""",
            [multiplier, stock_code],
        )
        handled += 1
    return handled, needs_full


#: 第三个备份产物：``_recompute_avg_volume`` 唯一会写的表（raw/qfq 的 parquet
#: 覆盖不到它，旧实现只备份两张价格表，avg_volume 的写前旧值没有任何文件桥）。
_INDICATOR_ARTIFACT = "indicator_snapshot.parquet"

#: 进入 indicator 备份的 code 必须是 6 位数字（科创板 688/689 只是其中的子集），
#: 且 cohort 大小有界：绝不因为计划外数据把 COPY 的范围放大。
_STOCK_CODE = re.compile(r"\A\d{6}\Z")
_MAX_INDICATOR_COHORT = 4096


def _indicator_cohort_codes(raw_plan: TablePlan) -> list[str]:
    """将**全部**传给 ``_recompute_avg_volume`` 的 code（去重、保序、有界）。

    含``需要完整重算``与 ``rows == 0`` 的股票：helper 是否真的 UPDATE 取决于
    锁内实查的最近窗口，锁外无法判定，所以备份必须覆盖整个 cohort，而不是只
    覆盖"看起来会被处理"的那部分。
    """
    codes = list(dict.fromkeys(item.stock_code for item in raw_plan.items))
    for code in codes:
        if not isinstance(code, str) or _STOCK_CODE.fullmatch(code) is None:
            raise ValueError(f"拒绝把非法 stock_code 纳入 indicator 备份 cohort：{code!r}")
    if len(codes) > _MAX_INDICATOR_COHORT:
        raise ValueError(
            f"indicator 备份 cohort 过大（{len(codes)} > {_MAX_INDICATOR_COHORT}），"
            "拒绝无界占位符"
        )
    return codes


def _backup_indicator_snapshot(conn: Any, stock_codes: Sequence[str], target: Path) -> int:
    """同一把锁 + 同一事务内，把将被 avg_volume UPDATE 覆盖的行 COPY 到 parquet。

    谓词与写入同界：同一 code cohort + ``avg_volume IS NOT NULL``，占位符按 code
    有界生成。目标存在但 avg 全 NULL 时仍生成**真实的 0 行** parquet（0 行 ≠ 有
    值），并用同一谓词在库内与 ``read_parquet`` 两侧各数一遍；不一致即整体放弃。
    """
    copy_target = _sql_literal(str(target))
    slots = ", ".join("?" for _ in stock_codes)
    conn.execute(
        f"""COPY (
                SELECT * FROM indicator_snapshot
                WHERE stock_code IN ({slots}) AND avg_volume IS NOT NULL
                ORDER BY stock_code, report_date
            ) TO {copy_target} (FORMAT PARQUET, COMPRESSION ZSTD)""",
        # 逐股展开的有界参数：与 helper 里逐股 UPDATE 的 stock_code 是同一个 cohort
        # 名字，静态证明（写侧 cohort ↔ 备份 cohort）才对得上。
        [stock_code for stock_code in stock_codes],
    )
    expected = int(
        conn.execute(
            f"""SELECT COUNT(*) FROM indicator_snapshot
                WHERE stock_code IN ({slots}) AND avg_volume IS NOT NULL""",
            list(stock_codes),
        ).fetchone()[0]
    )
    copied = _parquet_row_count(conn, target)
    if copied != expected:
        raise StalePlanError(
            f"indicator_snapshot: 备份 {copied} 行与同谓词库内 {expected} 行不一致"
            " —— 本次未写入任何行"
        )
    return copied


def _write_plan_file(directory: Path, plans: Sequence[TablePlan], options: Options, env: str) -> Path:
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "env": env,
        "options": options.__dict__,
        "tables": {
            plan.table: {
                "stock_count": plan.stock_count,
                "row_count": plan.row_count,
                "guarded_rows": plan.guarded_rows,
                "items": [item.as_dict(plan.table) for item in plan.items],
                "skipped": plan.skipped,
            }
            for plan in plans
        },
    }
    path = directory / "plan.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _print_plan(plans: Sequence[TablePlan], *, preview: int = 5) -> None:
    for plan in plans:
        guarded = f"（另有 {plan.guarded_rows} 行被成交额自检保护，不除）" if plan.guarded_rows else ""
        logger.info(
            "%s：待修 %d 只 / %d 行%s；跳过 %d 只",
            plan.table, plan.stock_count, plan.row_count, guarded, len(plan.skipped),
        )
        for item in plan.items[:preview]:
            logger.info(
                "    %s 断点 %s 起 %d 行（%s，后/前中位比 %s，后窗中位换手 %s）",
                item.stock_code,
                item.boundary,
                item.rows,
                item.reason,
                f"{item.ratio:.1f}" if item.ratio else "-",
                f"{item.post_turnover * 100:.1f}%" if item.post_turnover else "-",
            )
        if plan.skipped:
            codes = ", ".join(f"{row['stock_code']}({row['reason']})" for row in plan.skipped[:preview])
            logger.info("    跳过样本：%s", codes)


def _log_health(duck: DuckDBStore, title: str) -> None:
    for row in turnover_health(duck):
        logger.info(
            "[%s] %s：%s 只，volume/circ_shares 中位 %s",
            title,
            row["board"],
            f"{row['n_rows']:,}",
            f"{float(row['median_turnover_ratio']):.4f}",
        )


def apply_plan(
    duck: DuckDBStore,
    paths: DatabasePathSet,
    plans: Sequence[TablePlan],
    *,
    options: Options,
    backup_root: Path,
    recompute_avg_volume: bool,
) -> Path:
    _indicator_token: Token | None = None
    guard_root = resolve_backup_root(
        backup_root,
        env=paths.env,
        run_root=paths.run_root,
        project_root=PROJECT_ROOT,
    )
    multiplier = _require_positive_finite("INFLATION", INFLATION)
    try:
        with exclusive_update(paths.duckdb_path), duck.transaction() as conn:
            directory = _backup_dir(guard_root, paths=paths)
            backed_up: dict[str, int] = {}
            for plan in plans:
                _create_keys_table(conn, plan.table, plan)
            for plan in plans:
                target = directory / f"{_dml_table(plan.table)}.parquet"
                backed_up[plan.table] = _backup_table(conn, plan.table, plan, target)
                # 取锁后重验：dry-run 计划可能与真实数据脱节（别的写者改过库）。
                # 备份行数 ≠ 计划行数就整体放弃；备份逐股内容也必须对得上计划。
                if backed_up[plan.table] != plan.row_count:
                    raise StalePlanError(
                        f"{_dml_table(plan.table)}: 计划 {plan.row_count} 行，"
                        f"取锁后实际 {backed_up[plan.table]} 行 —— "
                        "计划已陈旧，本次未写入任何行"
                    )
                _assert_backup_matches_plan(conn, plan.table, plan, target)
            _write_plan_file(directory, plans, options, paths.env.value)
            # 第三份备份：indicator_snapshot 的写前值。必须在**任何** UPDATE
            # （raw / qfq / avg_volume）之前、在同一把锁 + 同一事务连接上 COPY，
            # 且覆盖将传给 _recompute_avg_volume 的全部 code（含 needs_full 与
            # rows == 0 的股票）；备份与写入共用同一个 cohort 列表。
            indicator_codes: list[str] = []
            if recompute_avg_volume:
                raw_plan = next(plan for plan in plans if plan.table == "price_daily_raw")
                indicator_codes = _indicator_cohort_codes(raw_plan)
                if indicator_codes:
                    indicator_rows = _backup_indicator_snapshot(
                        conn, indicator_codes, directory / _INDICATOR_ARTIFACT
                    )
                    logger.info(
                        "[BACKUP] indicator_snapshot：%d 行 avg_volume 写前值 → %s"
                        "（cohort %d 只，与 raw 计划同界）",
                        indicator_rows, _INDICATOR_ARTIFACT, len(indicator_codes),
                    )
                else:
                    logger.info(
                        "[BACKUP] indicator_snapshot：raw 计划为空，helper 为 no-op，"
                        "跳过 COPY（不造 0 行假文件）"
                    )
            for plan in plans:
                written = _apply_table(
                    conn,
                    plan.table,
                    plan,
                    multiplier,
                    backup_dir=directory,
                    paths=paths,
                )
                if written != backed_up[plan.table]:
                    raise StalePlanError(
                        f"{_dml_table(plan.table)}: 更新 {written} 行，"
                        f"备份 {backed_up[plan.table]} 行 —— 写入不完整，事务回滚"
                    )
                logger.info(
                    "[WRITE] %s：%d 行 volume / %g（备份 %d 行 → %s.parquet）",
                    plan.table, written, INFLATION, backed_up[plan.table], plan.table,
                )
            if recompute_avg_volume:
                _indicator_token = _bind_indicator_coverage(
                    conn,
                    backup_dir=directory,
                    backup_path=directory / _INDICATOR_ARTIFACT,
                    paths=paths,
                )
                handled, needs_full = _recompute_avg_volume(
                    conn,
                    indicator_codes,
                    options.baseline_window,
                    options.clean_baseline_turnover,
                )
                logger.info(
                    "[WRITE] indicator_snapshot.avg_volume：%d 只已除以 %g；%d 只需完整重算"
                    "（跑 `vd data compute_indicators`）",
                    handled, INFLATION, len(needs_full),
                )
                if needs_full:
                    logger.info("    需完整重算的股票：%s", ", ".join(needs_full[:20]))
    except (UpdateLockError, DuckDBWriteLockError) as error:
        _raise_write_lock_exit(error)
    finally:
        if _indicator_token is not None:
            _reset_indicator_coverage(_indicator_token)
    return directory


# ─── 恢复完整性校验（备份 ↔ 计划 ↔ 库三方对账）────────────────────────

_RESTORE_SCHEMA: dict[str, str] = {
    "stock_code": "VARCHAR",
    "trade_date": "DATE",
    "volume": "DOUBLE",
}


@dataclass(frozen=True)
class RestoreItem:
    """plan.json 里一只股票的恢复边界。

    备份里该股票必须**恰好**有 ``rows`` 行，且每行都不早于 ``boundary``。
    ``rows == 0``（全部被成交额自检保护）的股票允许没有备份行。
    """

    stock_code: str
    boundary: date
    rows: int


@dataclass(frozen=True)
class RestoreTablePlan:
    """一张表的恢复计划：由同目录 plan.json 的 items 逐项校验后得到。"""

    table: str
    stock_count: int
    row_count: int
    items: tuple[RestoreItem, ...]


def _plan_int(entry: dict[str, Any], key: str, label: str) -> int:
    value = entry.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RestoreIntegrityError(
            f"{label}: plan.json 的 {key} 必须是非负整数，实际 {value!r}"
        )
    return value


def _load_backup_plan(directory: Path) -> dict[str, RestoreTablePlan]:
    """读**同目录** plan.json 并做结构校验；缺失/多余/漂移一律硬失败。

    返回值必须保留每只股票的 ``(stock_code, boundary, rows)``：旧实现只返回
    ``dict[str, int]`` 并丢弃 items，于是恢复只能比总行数和"目标表里有这些键"，
    无法发现"换了一只股票 / 某只股票行数被挪走 / 有行早于断点"的备份。
    """
    path = directory / "plan.json"
    if not path.is_file():
        raise RestoreIntegrityError(f"备份缺少同目录 plan.json：{path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RestoreIntegrityError(f"plan.json 无法解析：{path}: {error}") from error
    tables = payload.get("tables") if isinstance(payload, dict) else None
    if not isinstance(tables, dict):
        raise RestoreIntegrityError(f"plan.json 结构非法（缺少 tables 字典）：{path}")
    expected_tables = set(TABLES)
    actual_tables = set(tables)
    if actual_tables != expected_tables:
        raise RestoreIntegrityError(
            f"计划表集不匹配：预期 {sorted(expected_tables)}，"
            f"实际 {sorted(actual_tables)}"
        )
    plans: dict[str, RestoreTablePlan] = {}
    for table in TABLES:
        entry = tables[table]
        if not isinstance(entry, dict):
            raise RestoreIntegrityError(f"{table}: plan.json 的表项不是对象")
        row_count = _plan_int(entry, "row_count", table)
        stock_count = _plan_int(entry, "stock_count", table)
        items = entry.get("items")
        if not isinstance(items, list):
            raise RestoreIntegrityError(f"{table}: plan.json 的 items 必须是列表")
        if len(items) != stock_count:
            raise RestoreIntegrityError(
                f"{table}: stock_count={stock_count} 与 items 数 {len(items)} 不一致"
            )
        parsed: list[RestoreItem] = []
        seen: set[str] = set()
        total_rows = 0
        for item in items:
            if not isinstance(item, dict):
                raise RestoreIntegrityError(f"{table}: plan.json 的 items 元素不是对象")
            code = item.get("stock_code")
            if not isinstance(code, str) or not code:
                raise RestoreIntegrityError(
                    f"{table}: plan.json 的 stock_code 非法：{code!r}"
                )
            if code in seen:
                raise RestoreIntegrityError(
                    f"{table}: plan.json 的 stock_code 重复（{code}），"
                    "计划 codes 必须唯一"
                )
            seen.add(code)
            # 与备份 MIN(trade_date) 共用同一个日期校验；不接受 str() 兜底。
            boundary = _restore_date(
                item.get("boundary"),
                label=f"{table}:{code}: plan.json 的 boundary",
            )
            rows = _plan_int(item, "rows", f"{table}:{code}")
            parsed.append(RestoreItem(stock_code=code, boundary=boundary, rows=rows))
            total_rows += rows
        if total_rows != row_count:
            raise RestoreIntegrityError(
                f"{table}: row_count={row_count} 与 items 行数和 {total_rows} 不一致"
            )
        plans[table] = RestoreTablePlan(
            table=table,
            stock_count=stock_count,
            row_count=row_count,
            items=tuple(parsed),
        )
    return plans


def _parquet_schema(conn: Any, source: Path) -> dict[str, str]:
    try:
        rows = conn.execute(
            "DESCRIBE SELECT * FROM read_parquet(?)", [str(source)]
        ).fetchall()
    except Exception as error:  # noqa: BLE001 - 备份损坏必须显式失败，不能放过
        raise RestoreIntegrityError(f"备份 {source.name} 无法读取：{error}") from error
    return {str(row[0]): str(row[1]).upper() for row in rows}


def _require_restore_schema(conn: Any, source: Path) -> None:
    schema = _parquet_schema(conn, source)
    for column, expected_type in _RESTORE_SCHEMA.items():
        actual_type = schema.get(column)
        if actual_type is None:
            raise RestoreIntegrityError(f"备份 {source.name} 缺少列 {column}")
        if actual_type != expected_type:
            raise RestoreIntegrityError(
                f"备份 {source.name} 列 {column} 类型是 {actual_type}，"
                f"预期 {expected_type}"
            )


def _parquet_row_count(conn: Any, source: Path) -> int:
    return int(
        conn.execute("SELECT COUNT(*) FROM read_parquet(?)", [str(source)]).fetchone()[0]
    )


def _duplicate_key_count(conn: Any, source: Path) -> int:
    return int(
        conn.execute(
            """SELECT COUNT(*) FROM (
                   SELECT stock_code, trade_date, COUNT(*) AS n
                   FROM read_parquet(?)
                   GROUP BY stock_code, trade_date
                   HAVING n > 1
               )""",
            [str(source)],
        ).fetchone()[0]
    )


def _null_volume_count(conn: Any, source: Path) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM read_parquet(?) WHERE volume IS NULL",
            [str(source)],
        ).fetchone()[0]
    )


def _null_trade_date_count(conn: Any, source: Path) -> int:
    """备份里 ``trade_date`` 为 NULL 的行数（真实 DuckDB SQL）。

    计划里的 boundary 是真实交易日；NULL 既无法证明"不早于 boundary"，也无法
    参与目标键精确 JOIN，必须在任何 UPDATE 之前硬拒绝（旧实现会在 MIN 上得到
    ``'None'`` 后裸 ValueError 穿出 main，而不是 exit 4）。
    """
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM read_parquet(?) WHERE trade_date IS NULL",
            [str(source)],
        ).fetchone()[0]
    )


def _non_finite_volume_count(conn: Any, source: Path) -> int:
    """备份里 volume 为 NaN / +Inf / -Inf 的行数（必须在任何 UPDATE 之前硬拒绝）。

    为什么不能只靠恢复后的逐值复查：DuckDB 里 ``NaN = NaN`` 为真、
    ``IS DISTINCT FROM`` 也不会判成不一致（实测 1.5.5），写回 NaN/±Inf 后
    行数、键集、JOIN 与逐值复查都能"通过"。这里用真实 DuckDB SQL
    （``isnan`` / ``isinf``）在写前识别；零 volume 是合法数据，不在拒绝范围。
    """
    return int(
        conn.execute(
            """SELECT COUNT(*) FROM read_parquet(?)
               WHERE volume IS NOT NULL AND (isnan(volume) OR isinf(volume))""",
            [str(source)],
        ).fetchone()[0]
    )


def _missing_target_key_count(conn: Any, table: str, source: Path) -> int:
    name = _dml_table(table)
    return int(
        conn.execute(
            f"""SELECT COUNT(*) FROM read_parquet(?) r
                WHERE NOT EXISTS (
                    SELECT 1 FROM {name} t
                    WHERE t.stock_code = r.stock_code AND t.trade_date = r.trade_date
                )""",
            [str(source)],
        ).fetchone()[0]
    )


def _target_join_count(conn: Any, table: str, source: Path) -> int:
    name = _dml_table(table)
    return int(
        conn.execute(
            f"""SELECT COUNT(*) FROM {name} t
                JOIN read_parquet(?) r
                  ON t.stock_code = r.stock_code AND t.trade_date = r.trade_date""",
            [str(source)],
        ).fetchone()[0]
    )


def _backup_code_stats(conn: Any, source: Path) -> dict[str, tuple[int, Any]]:
    """备份的逐股事实：``{stock_code: (行数, 最早 trade_date 原值)}``。

    最早日期**不在这里** ``str()``：``MIN(trade_date)`` 对全 NULL 的分组返回
    NULL，旧实现 ``str(None) == 'None'`` 再交给 ``date.fromisoformat``，裸
    ValueError 穿出 main（exit 1 而不是 4）。这里保留 ``date`` / ``None`` 原值，
    由共享的 ``_restore_date`` 统一分类成 ``RestoreIntegrityError``。
    """
    rows = conn.execute(
        """SELECT stock_code, COUNT(*) AS n_rows, MIN(trade_date) AS first_date
           FROM read_parquet(?)
           GROUP BY stock_code""",
        [str(source)],
    ).fetchall()
    return {str(row[0]): (int(row[1]), row[2]) for row in rows}


def _assert_backup_matches_restore_plan(
    conn: Any, table: str, source: Path, plan: RestoreTablePlan
) -> None:
    """备份必须逐股对得上 plan.json 的 ``(stock_code, boundary, rows)``。

    旧实现只比总行数 + "目标表里是否存在这些键"：只要总数一样，备份里换成别的
    股票、把某只股票的行挪给另一只、或塞进早于断点的行，都会被当成合法备份写回
    （目标表本来就有这些真实键，所以"目标表已有键"绝不等于"计划内键"）。
    这里把计划的三项真正用起来；``rows == 0`` 的股票允许没有备份行。
    """
    name = _dml_table(table)
    stats = _backup_code_stats(conn, source)
    planned = {item.stock_code: item for item in plan.items}
    outside = sorted(code for code in stats if code not in planned)
    if outside:
        raise RestoreIntegrityError(
            f"{name}: 备份有 {len(outside)} 只 stock_code 不在 plan.json 的 items 里"
            f"（计划 {len(planned)} 只/{plan.row_count} 行，越界示例 {outside[:5]}）"
        )
    row_drift = [
        f"{code} 计划 {item.rows} 行/备份 {stats.get(code, (0, None))[0]} 行"
        for code, item in planned.items()
        if stats.get(code, (0, None))[0] != item.rows
    ]
    if row_drift:
        raise RestoreIntegrityError(
            f"{name}: 备份逐股行数与 plan.json 的 items 不一致"
            f"（{len(row_drift)} 只）：" + "；".join(row_drift[:5])
        )
    early: list[str] = []
    for code, (_n_rows, first_date) in stats.items():
        item = planned[code]
        # 两个日期来源共用 _restore_date：boundary 在 _load_backup_plan 已解析成
        # date，这里再校验备份 MIN(trade_date)。NULL/int/bool/timestamp 都会变成
        # RestoreIntegrityError（exit 4），不再是裸 ValueError。
        first = _restore_date(first_date, label=f"{name}:{code}: 备份最早 trade_date")
        if first < item.boundary:
            early.append(
                f"{code} 最早 {first.isoformat()} < boundary {item.boundary.isoformat()}"
            )
    if early:
        raise RestoreIntegrityError(
            f"{name}: 备份有 {len(early)} 只出现早于计划 boundary 的行："
            + "；".join(early[:5])
        )


def _validate_restore_table(
    conn: Any, table: str, source: Path, plan: RestoreTablePlan
) -> None:
    """恢复前逐项对账：schema / 行数 / 重复键 / trade_date+volume 空值 / 有限值 /
    逐股计划 / 目标键集 / JOIN。"""
    name = _dml_table(table)
    if not source.is_file():
        raise RestoreIntegrityError(f"{name}: 备份缺少 {source}（禁止跳过后报成功）")
    _require_restore_schema(conn, source)
    actual_rows = _parquet_row_count(conn, source)
    if actual_rows != plan.row_count:
        raise RestoreIntegrityError(
            f"{name}: 计划行数 {plan.row_count} 与备份实际 {actual_rows} 行不一致"
        )
    duplicates = _duplicate_key_count(conn, source)
    if duplicates:
        raise RestoreIntegrityError(
            f"{name}: 备份里有 {duplicates} 个重复的 (stock_code, trade_date) 键"
        )
    null_dates = _null_trade_date_count(conn, source)
    if null_dates:
        raise RestoreIntegrityError(
            f"{name}: 备份里有 {null_dates} 行 trade_date 为空；"
            "无法证明备份只覆盖计划内的交易日（旧值一行不动）"
        )
    nulls = _null_volume_count(conn, source)
    if nulls:
        raise RestoreIntegrityError(f"{name}: 备份里有 {nulls} 行 volume 为空")
    non_finite = _non_finite_volume_count(conn, source)
    if non_finite:
        raise RestoreIntegrityError(
            f"{name}: 备份里有 {non_finite} 行 volume 是 NaN/±Inf，"
            "必须在 UPDATE 前拒绝（旧值一行不动）"
        )
    _assert_backup_matches_restore_plan(conn, table, source, plan)
    missing = _missing_target_key_count(conn, table, source)
    if missing:
        raise RestoreIntegrityError(
            f"{name}: 备份里有 {missing} 个键在目标表中不存在"
        )
    joined = _target_join_count(conn, table, source)
    if joined != plan.row_count:
        raise RestoreIntegrityError(
            f"{name}: 目标表精确 JOIN 命中 {joined} 行，预期 {plan.row_count} 行"
        )
    logger.info(
        "[RESTORE][CHECK] %s：schema/行数/日期与空值/逐股计划/键集/JOIN 全部通过"
        "（%d 只 / %d 行）",
        name, plan.stock_count, plan.row_count,
    )


def _copy_current_values(
    conn: Any, table: str, source: Path, target: Path, expected_rows: int
) -> None:
    """把将被覆盖的当前值另存一份（同一事务内，写失败即随事务回滚）。"""
    name = _dml_table(table)
    conn.execute(
        f"""COPY (
                SELECT t.* FROM {name} t
                JOIN read_parquet(?) r
                  ON t.stock_code = r.stock_code AND t.trade_date = r.trade_date
                ORDER BY t.stock_code, t.trade_date
            ) TO {_sql_literal(str(target))} (FORMAT PARQUET, COMPRESSION ZSTD)""",
        [str(source)],
    )
    copied = _parquet_row_count(conn, target)
    if copied != expected_rows:
        raise RestoreIntegrityError(
            f"{name}: 回滚前当前值快照 {copied} 行，预期 {expected_rows} 行"
        )


def _apply_restore_table(
    conn: Any, table: str, source: Path, expected_rows: int
) -> int:
    name = _dml_table(table)
    if name == "price_daily_raw":
        sql = _RESTORE_UPDATE_SQL_RAW
    elif name == "price_daily_qfq":
        sql = _RESTORE_UPDATE_SQL_QFQ
    else:  # pragma: no cover - _dml_table 已经拒绝其它表名
        raise ValueError(f"拒绝动态表名 {name!r}")
    changed = int(
        conn.execute(sql, [str(source)]).fetchall()[0][0]
    )
    if changed != expected_rows:
        raise RestoreIntegrityError(
            f"{name}: UPDATE 命中 {changed} 行，预期 {expected_rows} 行"
        )
    return changed


def _verify_restore_table(
    conn: Any, table: str, source: Path, expected_rows: int
) -> None:
    """恢复后逐值复查 + 精确 JOIN 数复查。"""
    name = _dml_table(table)
    mismatched = int(
        conn.execute(
            f"""SELECT COUNT(*) FROM {name} t
                JOIN read_parquet(?) r
                  ON t.stock_code = r.stock_code AND t.trade_date = r.trade_date
                WHERE t.volume IS DISTINCT FROM r.volume""",
            [str(source)],
        ).fetchone()[0]
    )
    joined = _target_join_count(conn, table, source)
    if mismatched or joined != expected_rows:
        raise RestoreIntegrityError(
            f"{name}: 恢复后复查失败（值不一致 {mismatched} 行，"
            f"JOIN {joined} 行，预期 {expected_rows} 行）"
        )


def restore_backup(
    duck: DuckDBStore,
    paths: DatabasePathSet,
    directory: Path,
    *,
    backup_root: Path | None = None,
) -> None:
    """用同目录 plan.json + parquet 把 volume 逐值写回原值。

    校验、写前快照、更新、恢复后复查都在**同一把单写者锁 + 同一事务**内；
    任何一项不通过都抛 RestoreIntegrityError 并整体回滚，库里旧值一行不动。
    绝不允许"缺件跳过 + warning + 报成功"；plan.json 的逐股
    ``(stock_code, boundary, rows)`` 是恢复校验的一部分，不是注释。
    """
    # 只读恢复来源（directory）与写前快照输出（guard_dir）分开：
    # restore 来源可以是受信任根之外的合法快照证据（只读、不改、不在其父目录写）；
    # 写前当前值快照只能落到可信备份根内的新建唯一目录。
    if backup_root is not None:
        guard_root = resolve_backup_root(
            backup_root,
            env=paths.env,
            run_root=paths.run_root,
            project_root=PROJECT_ROOT,
        )
    else:
        try:
            guard_root = resolve_backup_root(
                directory.parent,
                env=paths.env,
                run_root=paths.run_root,
                project_root=PROJECT_ROOT,
            )
        except PathIsolationError:
            guard_root = resolve_backup_root(
                PROJECT_ROOT / ".planning",
                env=paths.env,
                run_root=paths.run_root,
                project_root=PROJECT_ROOT,
            )
    guard_dir: Path | None = None
    try:
        with exclusive_update(paths.duckdb_path), duck.transaction() as conn:
            plans = _load_backup_plan(directory)
            sources: dict[str, Path] = {}
            for table in TABLES:
                source = directory / f"{_dml_table(table)}.parquet"
                _validate_restore_table(conn, table, source, plans[table])
                sources[table] = source
            guard_dir = _backup_dir(guard_root, paths=paths)
            for table in TABLES:
                _copy_current_values(
                    conn,
                    table,
                    sources[table],
                    guard_dir / f"{_dml_table(table)}.before-restore.parquet",
                    plans[table].row_count,
                )
            for table in TABLES:
                written = _apply_restore_table(
                    conn, table, sources[table], plans[table].row_count
                )
                logger.info(
                    "[RESTORE] %s：%d 行 volume 复原（回滚前当前值 → %s.before-restore.parquet）",
                    table, written, table,
                )
            for table in TABLES:
                _verify_restore_table(conn, table, sources[table], plans[table].row_count)
    except (UpdateLockError, DuckDBWriteLockError) as error:
        _raise_write_lock_exit(error)
    logger.info("回滚前当前值备份目录：%s", guard_dir)
    logger.warning(
        "注意：备份只含 price_daily_* 的 volume。若当初跑过 --recompute-avg-volume，"
        "回滚后请执行 `vd data compute_indicators` 重算 indicator_snapshot.avg_volume。"
    )


# ─── CLI ───────────────────────────────────────────────────────────────


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="修复科创板（688/689）成交量被腾讯适配器放大 100 倍的问题（reports/131 §9.2）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--yes", action="store_true", help="确认写库（默认 dry-run）")
    parser.add_argument("--since", default=DEFAULT_SINCE, help="断点日期：只修这一天及之后的行")
    parser.add_argument("--row-jump", type=float, default=50.0,
                        help="断点定位：相对上一交易日成交量 > 该倍数视为单位切换")
    parser.add_argument("--ratio-threshold", type=float, default=10.0,
                        help="基线可信时：后窗/前窗成交量中位数 > 该倍数判为 ×100")
    parser.add_argument("--baseline-window", type=int, default=20, help="窗口行数（前/后各取多少行）")
    parser.add_argument("--clean-baseline-turnover", type=float, default=0.5,
                        help="断点前中位换手 <= 该值视为基线可信")
    parser.add_argument("--polluted-baseline-turnover", type=float, default=0.2,
                        help="基线自身已被放大时：后窗中位换手 > 该值判为 ×100")
    parser.add_argument("--no-baseline-turnover", type=float, default=3.0,
                        help="断点后才上市（无基线）：后窗中位换手 > 该值判为 ×100")
    parser.add_argument("--recompute-avg-volume", action="store_true",
                        help="顺带重算 indicator_snapshot.avg_volume（仅整窗污染时精确）")
    parser.add_argument("--restore", metavar="DIR", default=None,
                        help="用指定备份目录把 volume 复原（同样需要 --yes）")
    parser.add_argument("--backup-root", default=None,
                        help="备份根目录（缺省 <project>/.planning）")
    parser.add_argument("--json-out", default=None, help="将判定结果另存为 JSON（只读）")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        paths = resolve_and_validate_paths()
    except PathIsolationError as error:
        logger.error("档位路径校验失败：%s", error)
        return 2
    try:
        options = Options(
            since=args.since,
            row_jump=args.row_jump,
            ratio_threshold=args.ratio_threshold,
            baseline_window=args.baseline_window,
            clean_baseline_turnover=args.clean_baseline_turnover,
            polluted_baseline_turnover=args.polluted_baseline_turnover,
            no_baseline_turnover=args.no_baseline_turnover,
        )
    except ValueError as error:
        logger.error("参数非法（必须有限正数）：%s", error)
        return 2

    duck = DuckDBStore(paths=paths)
    logger.info("档位 %s / 库 %s", paths.env.value, paths.duckdb_path)

    if args.restore:
        directory = Path(args.restore).expanduser()
        if not directory.is_dir():
            logger.error("备份目录不存在：%s", directory)
            return 2
        if not args.yes:
            logger.info("[DRY RUN] 将从 %s 回滚 volume；加 --yes 执行", directory)
            return 0
        explicit_backup_root = Path(args.backup_root) if args.backup_root else None
        try:
            restore_backup(duck, paths, directory, backup_root=explicit_backup_root)
        except RestoreIntegrityError as error:
            logger.error(
                "[RESTORE][ABORT] 备份/计划/库不一致，已整体回滚、未写入任何行：%s",
                error,
            )
            return 4
        except PathIsolationError as error:
            logger.error("[ERROR] 备份路径校验失败: %s", error)
            return 2
        _log_health(duck, "回滚后")
        return 0

    _log_health(duck, "修复前")
    plans = build_plan(duck, options)
    _print_plan(plans)
    total_rows = sum(plan.row_count for plan in plans)
    if args.json_out:
        payload = {
            plan.table: {
                "stock_count": plan.stock_count,
                "row_count": plan.row_count,
                "items": [item.as_dict(plan.table) for item in plan.items],
                "skipped": plan.skipped,
            }
            for plan in plans
        }
        Path(args.json_out).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        logger.info("判定结果已写入 %s", args.json_out)
    if total_rows == 0:
        logger.info("没有需要修复的行（幂等：已修复过或本库无该问题）")
        return 0
    backup_root = Path(args.backup_root) if args.backup_root else PROJECT_ROOT / ".planning"
    if not args.yes:
        logger.info("[DRY RUN] 未写库；加 --yes 执行（写前会 COPY 备份受影响行到 %s/）", backup_root)
        return 0

    try:
        directory = apply_plan(
            duck,
            paths,
            plans,
            options=options,
            backup_root=backup_root,
            recompute_avg_volume=args.recompute_avg_volume,
        )
    except PathIsolationError as error:
        logger.error("[ERROR] 备份路径校验失败: %s", error)
        return 2
    except StalePlanError as error:
        logger.error(
            "[WRITE][ABORT] 取锁后重验失败，未写入任何行（事务已回滚）：%s", error
        )
        return 5
    _log_health(duck, "修复后")
    logger.info("完成。备份与判定明细：%s", directory)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
