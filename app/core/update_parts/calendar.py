"""目标交易日 / 本地价格水位的**唯一实现**（2026-12-10 P0 增量检查误判）。

## 事故

`IncrementalUpdater._check_new_trading_days()` 旧实现是::

    remote_dates = {远端日历}
    local_dates  = {本地 trading_dates 表}
    return sorted(remote_dates - local_dates)

即"远端日历 − **本地日历表**"。可 12-09/12-10 早就由 `_update_trading_dates()`
写进本地日历了，差集恒为空 → `new_trading_days=0` → `needs_update=False`，
而真正的缺口在**价格水位**上（本地 `MAX(price_daily_raw)=2026-12-08`，缺两天）。
同一时刻 Web 侧 `auto_update_due_reason()` 算的是"目标交易日的 raw 覆盖率"
（`到期(raw)：2026-12-10 覆盖率 raw=0.0%`），两边口径打架。

## 本模块钉住的几件事

1. `latest_expected_trading_date()` —— **目标交易日**只有这一份算法（收盘 15:30
   前用上一交易日，之后用当日，再取日历里 ≤ 该日的 MAX）。`IncrementalUpdater`
   与 `app/web/main.py::auto_update_due_reason()` 都调它，禁止各写一份字面量。
2. `trading_days_after_local_price()` —— `new_trading_days` 的唯一实现：
   "本地 `MAX(price_daily_raw)` 之后、且 ≤ 目标交易日"的交易日。
3. `latest_raw_trade_date()` —— `MAX(price_daily_raw)` 的唯一 SQL 与回落语义。
4. `calendar_needs_refresh()` —— 改了 `new_trading_days` 口径后，"远端新增未来
   交易日"不再体现为价格缺口，日历刷新需要独立判据（否则日历会停摆）。

边界：
* 日历读不出来 / 日历里没有 ≤ cutoff 的交易日 → **返回 ``None``**。调用方必须
  区分"没数据"与"目标日 = 今天"：空日历不许被当成"缺到今天"（那会把空库误判成
  需要更新，且 Web 侧同样返回 ``""``）。
* 只读，不写库、不抓网络。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from app.core.financial_period import cn_now

__all__ = [
    "PRICE_TARGET_CUTOFF_HHMM",
    "calendar_needs_refresh",
    "latest_expected_trading_date",
    "latest_raw_trade_date",
    "trading_days_after_local_price",
]

#: 收盘判定时刻（本地时间）：之前目标日 = 上一交易日，之后 = 当日。
#: `IncrementalUpdater` 与 Web 到期门禁共用这一个常量（不许再抄字面量）。
PRICE_TARGET_CUTOFF_HHMM = "15:30"


def latest_expected_trading_date(
    sqlite: Any,
    *,
    today: str | None = None,
    now: datetime | None = None,
    logger: logging.Logger | None = None,
) -> str | None:
    """目标交易日：日历里 ``<= cutoff`` 的最大交易日；``None`` = 算不出来。

    ``cutoff``：（本地时区）今天 15:30 前 = 昨天，之后 = 今天。日历为空 / 查询
    失败一律返回 ``None`` —— "不知道"绝不能伪装成"今天"（2026-12-10 P0：
    假目标日会把空库判成需要更新，也会让 Web 与核心算出不同结论）。
    """
    local_now = now or cn_now()
    today = today or local_now.strftime("%Y-%m-%d")
    cutoff = today
    if (
        local_now.strftime("%Y-%m-%d") == today
        and local_now.strftime("%H:%M") < PRICE_TARGET_CUTOFF_HHMM
    ):
        cutoff = (
            datetime.strptime(today, "%Y-%m-%d") - timedelta(days=1)
        ).strftime("%Y-%m-%d")
    try:
        rows = sqlite.query(
            """SELECT MAX(trade_date) AS trade_date FROM trading_dates
               WHERE trade_date <= ?""",
            [cutoff],
        )
    except Exception as error:  # noqa: BLE001 - 判不出来就返回 None，由调用方回落
        if logger is not None:
            logger.warning("读取交易日历目标日期失败: %s", error)
        return None
    if not rows:
        return None
    row = rows[0]
    # 兼容两处历史别名的既有调用点/测试桩（`trade_date` / `target_date`）。
    value = row.get("trade_date") or row.get("target_date")
    return str(value)[:10] if value else None


def trading_days_after_local_price(
    sqlite: Any,
    latest_local_price_date: str | None,
    *,
    now: datetime | None = None,
    logger: logging.Logger | None = None,
) -> list[str]:
    """`new_trading_days` 的唯一实现（2026-12-10 P0）。

    = 本地 ``MAX(price_daily_raw)`` **之后**、且 **≤ 目标交易日** 的交易日，
    升序、去重。本地没有价格（``None``）时就是"日历里 ≤ 目标日的全部交易日"。

    目标日算不出来（空日历 / 读取失败）→ ``[]``：不许把"日历没数据"报成
    "缺 N 天"（测试 #4：日历为空 / 最大日期早于本地 → 不误报）。
    """
    target_date = latest_expected_trading_date(sqlite, now=now, logger=logger)
    if target_date is None:
        return []
    floor = str(latest_local_price_date)[:10] if latest_local_price_date else ""
    try:
        rows = sqlite.query(
            """SELECT DISTINCT trade_date FROM trading_dates
               WHERE trade_date > ? AND trade_date <= ?
               ORDER BY trade_date""",
            [floor, target_date],
        )
    except Exception as error:  # noqa: BLE001 - 读不出缺口就报空，由"缺数据"其它信号兜底
        if logger is not None:
            logger.warning("读取本地价格缺口交易日失败: %s", error)
        return []
    return sorted({str(row["trade_date"])[:10] for row in rows if row.get("trade_date")})


def latest_raw_trade_date(
    duck: Any,
    *,
    logger: logging.Logger | None = None,
    strict: bool = False,
) -> str | None:
    """本地 ``MAX(price_daily_raw)``（唯一 SQL）。空库 → ``None``。

    ``strict=True``：查询异常**向上抛**（Web 到期门禁的契约是"判据自身出错 →
    不跑"，与"空库 → 按旧判据"必须区分）；默认吞掉异常返回 ``None``
    （核心侧"不知道"继续走其它信号）。
    """
    read_query = getattr(duck, "read_query", None)
    if not callable(read_query):
        return None
    try:
        rows = read_query("SELECT MAX(trade_date) AS latest FROM price_daily_raw")
    except Exception as error:  # noqa: BLE001 - 默认吞掉，strict 由调用方决定
        if strict:
            raise
        if logger is not None:
            logger.warning("获取最新价格日期失败: %s", error)
        return None
    if not rows:
        return None
    value = rows[0].get("latest")
    return str(value)[:10] if value else None


def calendar_needs_refresh(
    sqlite: Any,
    target_trade_date: str | None,
    *,
    include_target: bool = True,
    logger: logging.Logger | None = None,
) -> bool:
    """本地日历是否需要向源侧刷新一次。

    为什么需要它：`new_trading_days` 改成"本地价格水位之后的交易日"以后，
    "远端日历新增了未来的交易日（如 12-31）"不再体现为缺口。若不再单独判断，
    日历会永远停在旧年份、未来交易日永远进不来。

    两个调用点、两种严格度（同一个实现，不复制 SQL）：

    * ``include_target=True``（每日完整流程）：本地 MAX **<=** 目标交易日就刷
      （日历只到今天/更旧/为空 → 刷一次才能拿到未来交易日）。每天最多一次，
      `_update_trading_dates()` 是幂等 INSERT OR REPLACE。
    * ``include_target=False``（retry-only 快路径的前置闸）：只有本地 MAX
      **<** 目标交易日（连目标日都没有）才拒绝快路径。本地 MAX == 目标日属正常，
      不能被当成"日历坏了"而把每一轮重试都拖成整轮 40+ 分钟。
    """
    if target_trade_date is None:
        return True
    try:
        rows = sqlite.query("SELECT MAX(trade_date) AS trade_date FROM trading_dates")
    except Exception as error:  # noqa: BLE001 - 读不出来就按"需要刷"处理
        if logger is not None:
            logger.warning("读取本地交易日历水位失败: %s", error)
        return True
    value = (rows[0].get("trade_date") if rows else None) or None
    if not value:
        return True
    latest = str(value)[:10]
    target = str(target_trade_date)[:10]
    return latest <= target if include_target else latest < target
