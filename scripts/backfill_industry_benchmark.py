"""行业/基准历史回补：CSMAR Indcd1 staging、baostock 指数日线、历史成分、行业截面。

边界
----
- 只写 ``.planning/2026-12-17-backtest-completion/industry-benchmark-staging/`` 下的
  Parquet/JSON/JSONL；**不打开正式库、不改 schema、不改共享代码/docs**。
- 解析/区间重建逻辑在 ``app/core/industry_observations.py`` 与 ``app/core/index_history.py``
  的可复用纯函数里；本脚本只负责抓取、重试/续跑、落盘与摘要。

任务（--task）
--------------
``industry-capco``
    流式读本地 CSMAR ``FI_T1.dta``，导出协会口径 ``Indcd1`` 全史（302,936 行 / 5,827 只）
    与 2023Q2–2025Q1 新口径（43,901 行 / 5,568 只）；同时导出 ``Indcd`` vs ``Indcd1``
    映射审计（pair 表 + summary）。
``index-price``
    baostock 5 个基准指数全历史日线（000300/000905/000852/000016/399006）。
``index-members``
    baostock HS300/ZZ500 历史成分：按月 + 6/12 月换样窗口探测，校验 300/500 行，逐行
    JSONL checkpoint 可续跑；结束时重建成员快照、换样事件、in/out 区间。注意 `updateDate`
    是厂商名单快照更新标记日（多为周一/查询日），不是官方换样生效日，in/out 为近似边界。
``industry-crosssection``
    baostock 行业截面 2025-03-31 / 2024-06-30 / 2025-06-30 / 2025-12-31 / 2026-06-30 /
    2026-12-01；与 CSMAR 2025Q1 ``Indcd1`` 对账并产出差异清单。

用法
----
    python scripts/backfill_industry_benchmark.py --task industry-capco
    python scripts/backfill_industry_benchmark.py --task index-price
    python scripts/backfill_industry_benchmark.py --task index-members --index both
    python scripts/backfill_industry_benchmark.py --task index-members --plan-only
    python scripts/backfill_industry_benchmark.py --task index-members --index hs300 --max-probes 3
    python scripts/backfill_industry_benchmark.py --task industry-crosssection

可加 ``--staging-dir`` 改落盘目录、``--dta`` 指定 FI_T1.dta、``--end-date`` 改截止日。
Windows 中文路径不要靠 argv 传递（会按控制台代码页失真）：默认会自动在仓库与主检出
里找 ``FI_T1.dta``，一般无需传 ``--dta``。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import sys
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core import index_history as idxh  # noqa: E402
from app.core import industry_observations as io  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger("backfill_industry_benchmark")

DEFAULT_STAGING_DIR = (
    PROJECT_ROOT / ".planning" / "2026-12-17-backtest-completion" / "industry-benchmark-staging"
)
DEFAULT_END_DATE = "2026-12-14"
DEFAULT_PRICE_END_DATE = "2026-12-16"
DEFAULT_CROSSSECTION_DATES: tuple[str, ...] = (
    "2025-03-31",
    "2024-06-30",
    "2025-06-30",
    "2025-12-31",
    "2026-06-30",
    "2026-12-01",
)
CSMAR_FI_T1_REL = Path("额外资料") / "C17 a股上市公司财务数据合集（90-25年）" / "原始数据（dta格式）" / "偿债能力" / "FI_T1.dta"


# ─── 通用工具 ──────────────────────────────────────────────────────


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _resolve_dta(explicit: str | None) -> Path:
    """定位本地 CSMAR FI_T1.dta（不依赖 argv 传中文；自动找主检出）。"""
    if explicit:
        path = Path(explicit)
        if path.exists():
            return path
        raise FileNotFoundError(f"--dta 指定文件不存在: {path}")
    env = os.environ.get("VD_CSMAR_FI_T1_DTA")
    if env and Path(env).exists():
        return Path(env)
    candidate_roots: list[Path] = []
    for parent_index in (0, 2):
        if parent_index == 0:
            candidate_roots.append(PROJECT_ROOT)
        elif len(PROJECT_ROOT.parents) > parent_index:
            candidate_roots.append(PROJECT_ROOT.parents[parent_index])
    skip_names = {"data", ".venv", ".git", "node_modules", ".planning", "tests", "frontend", "docs"}
    for base in candidate_roots:
        direct = base / CSMAR_FI_T1_REL
        if direct.exists():
            return direct
        if not base.exists():
            continue
        for child in base.iterdir():
            if not child.is_dir() or child.name in skip_names:
                continue
            hit = next(child.glob("**/FI_T1.dta"), None)
            if hit is not None:
                return hit
    raise FileNotFoundError(
        "找不到 FI_T1.dta：请设置 --dta 或 VD_CSMAR_FI_T1_DTA（Windows 下建议用环境变量避免中文 argv 失真）"
    )


def _write_parquet(frame: pd.DataFrame, path: Path) -> None:
    """原子写 Parquet（先写 .tmp 再替换），避免中断留下半个文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    frame.to_parquet(tmp, index=False)
    tmp.replace(path)


def _write_json(payload: dict[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    tmp.replace(path)


def _staging(args: argparse.Namespace) -> Path:
    path = Path(args.staging_dir) if args.staging_dir else DEFAULT_STAGING_DIR
    (path / "raw").mkdir(parents=True, exist_ok=True)
    return path


# ─── baostock 客户端（重登 + 重试）────────────────────────────────


class BaostockClient:
    """单进程 baostock 抓取器：每 N 次查询重登；错误/行数不符即重登重试。"""

    def __init__(
        self,
        *,
        queries_per_login: int = 4,
        max_attempts: int = 5,
        retry_sleep: float = 1.0,
    ) -> None:
        self._bs: Any = None
        self._queries_left = 0
        self.queries_per_login = queries_per_login
        self.max_attempts = max_attempts
        self.retry_sleep = retry_sleep

    def _ensure_login(self) -> None:
        if self._bs is not None and self._queries_left > 0:
            return
        if self._bs is not None:
            with contextlib.suppress(Exception):
                self._bs.logout()
        import baostock as bs

        login = bs.login()
        if str(login.error_code) != "0":
            self._bs = None
            self._queries_left = 0
            raise RuntimeError(f"baostock login 失败: {login.error_code} {login.error_msg}")
        self._bs = bs
        self._queries_left = self.queries_per_login

    def close(self) -> None:
        if self._bs is not None:
            with contextlib.suppress(Exception):
                self._bs.logout()
        self._bs = None
        self._queries_left = 0

    def fetch(
        self, name: str, fn: str, *args: Any, validate: Any = None, **kwargs: Any
    ) -> list[list[str]]:
        """调用 baostock 查询函数并取全部行；validate(rows) 为假时重登重试。"""
        last_reason = "unknown"
        for attempt in range(1, self.max_attempts + 1):
            try:
                self._ensure_login()
                result = getattr(self._bs, fn)(*args, **kwargs)
                rows: list[list[str]] = []
                while str(result.error_code) == "0" and result.next():
                    rows.append(result.get_row_data())
                self._queries_left -= 1
                if str(result.error_code) == "0" and (validate is None or validate(rows)):
                    return rows
                last_reason = f"code={result.error_code} msg={result.error_msg} rows={len(rows)}"
            except Exception as error:  # noqa: BLE001 - 网络/会话异常统一重试
                last_reason = f"{type(error).__name__}: {error}"
            self._queries_left = 0
            logger.warning("%s 第 %d/%d 次失败: %s", name, attempt, self.max_attempts, last_reason)
            if attempt < self.max_attempts:
                time.sleep(self.retry_sleep * attempt)
        raise RuntimeError(f"{name} 重试 {self.max_attempts} 次仍失败: {last_reason}")


# ─── (a) CSMAR Indcd1 → staging ────────────────────────────────────


def run_industry_capco(args: argparse.Namespace) -> dict[str, Any]:
    started = time.time()
    staging = _staging(args)
    dta_path = _resolve_dta(args.dta)
    logger.info("industry-capco: 读取 %s", dta_path)
    counters: Counter[str] = Counter()
    observations: list[dict[str, Any]] = []
    for chunk_count, chunk in enumerate(io.iter_csmar_indcd1_chunks(dta_path, chunk_size=args.chunk_size), start=1):
        observations.extend(io.parse_csmar_indcd1_rows(chunk, counters))
        logger.info("chunk %d 累计 %d 行（%.1fs）", chunk_count, len(observations), time.time() - started)
    if not observations:
        raise RuntimeError("industry-capco: 解析结果为空，检查 FI_T1.dta 是否含 Indcd1 列")

    frame = io.observations_frame(observations)
    new_scope = frame[frame["in_new_scope"].fillna(False).astype(bool)].copy()
    pairs, mapping_summary = io.mapping_audit(observations)
    pairs_frame = pd.DataFrame(
        pairs,
        columns=[
            "legacy_indcd", "legacy_indcd_name", "capco_code", "capco_name", "same_code",
            "same_l1_letter", "same_name", "rows", "stocks", "first_period", "last_period",
        ],
    )
    for column in ("legacy_indcd_name", "capco_name"):
        pairs_frame[column] = pairs_frame[column].map(lambda values: "|".join(values or []))

    all_path = staging / "industry_capco_all.parquet"
    new_path = staging / "industry_capco_new_scope.parquet"
    pairs_path = staging / "industry_capco_mapping_pairs.parquet"
    _write_parquet(frame, all_path)
    _write_parquet(new_scope.reset_index(drop=True), new_path)
    _write_parquet(pairs_frame, pairs_path)

    quarter_counts = (
        frame[frame["in_new_scope"].fillna(False).astype(bool)]["report_date"]
        .dt.strftime("%Y-%m-%d").value_counts().sort_index().to_dict()
    )
    new_stocks = int(new_scope["stock_code"].nunique())
    summary = {
        "task": "industry-capco",
        "generated_at": _now_iso(),
        "source_dta": str(dta_path),
        "rows_emitted": int(len(frame)),
        "stocks": int(frame["stock_code"].nunique()),
        "periods": int(frame["report_date"].nunique()),
        "first_report_date": frame["report_date"].min().strftime("%Y-%m-%d"),
        "last_report_date": frame["report_date"].max().strftime("%Y-%m-%d"),
        "taxonomy": io.TAXONOMY_CAPCO_ASSOCIATION,
        "new_scope": {
            "rows": int(len(new_scope)),
            "stocks": new_stocks,
            "first_report_date": new_scope["report_date"].min().strftime("%Y-%m-%d"),
            "last_report_date": new_scope["report_date"].max().strftime("%Y-%m-%d"),
            "quarter_counts": {str(k): int(v) for k, v in quarter_counts.items()},
        },
        "overlap_with_legacy_indcd_rows": int(frame["legacy_indcd"].notna().sum()),
        "mapping": mapping_summary,
        "counters": dict(counters),
        "artifacts": {
            "all": str(all_path),
            "new_scope": str(new_path),
            "mapping_pairs": str(pairs_path),
        },
        "elapsed_seconds": round(time.time() - started, 1),
        "environment": {"python": sys.version.split()[0], "pandas": pd.__version__},
    }
    _write_json(summary, staging / "industry_capco_summary.json")
    logger.info(
        "industry-capco 完成: 全史 %d 行/%d 只；新口径 %d 行/%d 只；映射异码 %d",
        len(frame), summary["stocks"], len(new_scope), new_stocks, mapping_summary["different_code_rows"],
    )
    return summary


# ─── (b) baostock 基准指数日线 ─────────────────────────────────────


def run_index_price(args: argparse.Namespace) -> dict[str, Any]:
    started = time.time()
    staging = _staging(args)
    end_date = args.end_date or DEFAULT_PRICE_END_DATE
    client = BaostockClient()
    frames: list[pd.DataFrame] = []
    index_summaries: dict[str, Any] = {}
    try:
        for index_code, spec in idxh.BENCHMARK_INDEX_SPECS.items():
            logger.info("index-price: %s (%s) %s..%s", index_code, spec.baostock_code, spec.price_start_date, end_date)
            rows = client.fetch(
                f"kline {index_code}",
                "query_history_k_data_plus",
                spec.baostock_code,
                ",".join(idxh.KLINE_FIELDS),
                start_date=spec.price_start_date.isoformat(),
                end_date=end_date,
                frequency="d",
                adjustflag="3",
                validate=lambda value: len(value) > 0,
            )
            parsed = idxh.parse_index_kline_rows(rows, index_code=index_code)
            frame = pd.DataFrame(parsed)
            frames.append(frame)
            first = frame["trade_date"].min()
            last = frame["trade_date"].max()
            index_summaries[index_code] = {
                "name": spec.name,
                "baostock_code": spec.baostock_code,
                "expected_start_date": spec.price_start_date.isoformat(),
                "first_trade_date": first.isoformat(),
                "last_trade_date": last.isoformat(),
                "rows": int(len(frame)),
                "start_matches_expected": first <= spec.price_start_date,
                "missing_trading_days_not_checked": True,
            }
            logger.info("index-price %s: %d 行 %s..%s", index_code, len(frame), first, last)
    finally:
        client.close()

    if not frames:
        raise RuntimeError("index-price: 无任何指数数据")
    all_frame = pd.concat(frames, ignore_index=True)
    path = staging / "benchmark_price_daily.parquet"
    _write_parquet(all_frame, path)
    summary = {
        "task": "index-price",
        "generated_at": _now_iso(),
        "end_date_requested": end_date,
        "total_rows": int(len(all_frame)),
        "indices": index_summaries,
        "price_semantics": "baostock price index, adjustflag=3; no total-return, no turnover; pct_chg in percent",
        "artifacts": {"price_daily": str(path)},
        "elapsed_seconds": round(time.time() - started, 1),
    }
    _write_json(summary, staging / "benchmark_price_summary.json")
    logger.info("index-price 完成: 合计 %d 行（%.1fs）", len(all_frame), time.time() - started)
    return summary


# ─── (c) baostock 历史成分（checkpoint 可续跑）────────────────────


def _load_membership_checkpoint(path: Path, index_code: str) -> dict[str, dict[str, Any]]:
    """读 JSONL checkpoint：as_of_date → 原始行；坏尾行忽略。"""
    records: dict[str, dict[str, Any]] = {}
    if not path.exists():
        return records
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            logger.warning("忽略 %s 中损坏行（可能是中断残行）", path.name)
            continue
        if item.get("index_code") == index_code and item.get("query_date"):
            records[item["query_date"]] = item
    return records


def _append_checkpoint(path: Path, item: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(item, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _membership_trade_calendar(
    client: BaostockClient,
    start: date,
    end: date,
    *,
    cache_dir: Path | None = None,
) -> list[date]:
    """取交易日历（带 JSON 缓存；续跑/重建时不必再打 baostock）。"""
    cache_path = cache_dir / f"trade_dates_{start.isoformat()}_{end.isoformat()}.json" if cache_dir else None
    if cache_dir is not None:
        for candidate in sorted(cache_dir.glob("trade_dates_*.json")):
            try:
                cached = json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            cached_days = idxh.parse_trade_dates(cached.get("rows") or [])
            if cached_days and cached_days[0] <= start + timedelta(days=10) and cached_days[-1] >= end - timedelta(days=10):
                logger.info("交易日历缓存命中 %s（%d 交易日）", candidate.name, len(cached_days))
                return cached_days
    rows = client.fetch(
        "trade_dates",
        "query_trade_dates",
        start_date=start.isoformat(),
        end_date=end.isoformat(),
        validate=lambda value: len(value) > 4500,
    )
    days = idxh.parse_trade_dates(rows)
    if not days or days[0] > start + timedelta(days=10) or days[-1] < end - timedelta(days=10):
        raise RuntimeError(
            f"交易日历覆盖异常: {days[0] if days else None}..{days[-1] if days else None} 期望 {start}..{end}"
        )
    if cache_path is not None:
        _write_json({"start": start.isoformat(), "end": end.isoformat(), "rows": rows}, cache_path)
    return days


def _membership_outputs(
    staging: Path,
    snapshots: list[dict[str, Any]],
    *,
    generated_at: str,
) -> dict[str, Any]:
    """由快照构建并落盘：成员长表、换样事件、in/out 区间、summary。"""
    snapshot_rows: list[dict[str, Any]] = []
    for snap in snapshots:
        for member in snap["members"]:
            snapshot_rows.append(
                {
                    "index_code": snap["index_code"],
                    "as_of_date": snap["as_of_date"],
                    "update_date": snap["update_date"],
                    "stock_code": member["stock_code"],
                    "exchange": member["exchange"],
                    "name": member["name"],
                    "source_update_date": member["update_date"],
                    "source": "baostock",
                }
            )
    snapshots_frame = pd.DataFrame(snapshot_rows)
    for column in ("as_of_date", "update_date", "source_update_date"):
        snapshots_frame[column] = pd.to_datetime(snapshots_frame[column])
    intervals = idxh.membership_intervals(snapshots)
    events = idxh.membership_change_events(snapshots)
    intervals_frame = pd.DataFrame(intervals)
    if not intervals_frame.empty:
        for column in ("in_date", "out_date", "first_seen_as_of", "last_seen_as_of"):
            intervals_frame[column] = pd.to_datetime(intervals_frame[column])
    events_frame = pd.DataFrame(
        events,
        columns=[
            "index_code", "stock_code", "event_type", "change_date", "name",
            "prev_as_of_date", "curr_as_of_date",
        ],
    )
    if not events_frame.empty:
        for column in ("change_date", "prev_as_of_date", "curr_as_of_date"):
            events_frame[column] = pd.to_datetime(events_frame[column])

    paths = {
        "snapshots": staging / "index_member_snapshots.parquet",
        "intervals": staging / "index_membership_intervals.parquet",
        "changes": staging / "index_membership_changes.parquet",
    }
    _write_parquet(snapshots_frame, paths["snapshots"])
    _write_parquet(intervals_frame, paths["intervals"])
    _write_parquet(events_frame, paths["changes"])

    per_index: dict[str, Any] = {}
    for index_code in sorted({snap["index_code"] for snap in snapshots}):
        subset = [snap for snap in snapshots if snap["index_code"] == index_code]
        sub_intervals = [row for row in intervals if row["index_code"] == index_code]
        sub_events = [row for row in events if row["index_code"] == index_code]
        per_index[index_code] = idxh.membership_summary(subset, sub_intervals, sub_events)
        per_index[index_code]["snapshot_rows"] = sum(len(snap["members"]) for snap in subset)
    summary = {
        "task": "index-members",
        "generated_at": generated_at,
        "indices": per_index,
        "intervals_total": len(intervals),
        "change_events_total": len(events),
        "artifacts": {key: str(value) for key, value in paths.items()},
        "limitations": [
            "baostock 仅为第三方历史快照，不是交易所换样公告原文",
            "updateDate 实测是厂商名单快照更新标记日（多为该周周一/查询日），不是官方换样生效日；in/out_date 是首次观察到名单变化的快照日近似，6/12 月用 10/20 日探测压缩误差，其他月份临时调整误差可达约一月",
            "HS300 实测最早 2006-01-04、ZZ500 自 2007-01-15；首快照成员 in_date 是下界",
            "同月多次临时调整只能按首次观察到变化的快照近似归因；官方换样日需公告核验",
            "权重不在本数据源内；当前名单不得回填历史",
        ],
    }
    _write_json(summary, staging / "index_membership_summary.json")
    return summary


def run_index_members(args: argparse.Namespace) -> dict[str, Any]:
    started = time.time()
    staging = _staging(args)
    raw_dir = staging / "raw"
    end_date = date.fromisoformat(args.end_date or DEFAULT_END_DATE)
    wanted = ["000300", "000905"] if args.index == "both" else [args.index]

    client = BaostockClient()
    snapshots: list[dict[str, Any]] = []
    plans: dict[str, list[date]] = {}
    try:
        for index_code in wanted:
            spec = idxh.BENCHMARK_INDEX_SPECS[index_code]
            assert spec.membership_start_date is not None and spec.membership_expected is not None
            raw_path = raw_dir / f"index_members_{index_code}.jsonl"
            done = _load_membership_checkpoint(raw_path, index_code)
            calendar_start = spec.membership_start_date - timedelta(days=7)
            logger.info("%s: 取交易日历 %s..%s", index_code, calendar_start, end_date)
            trading_days = _membership_trade_calendar(client, calendar_start, end_date + timedelta(days=1), cache_dir=raw_dir)
            plan = idxh.plan_membership_query_dates(trading_days, spec.membership_start_date, end_date)
            plans[index_code] = plan
            logger.info(
                "%s: 探测计划 %d 日（%s..%s），已有 checkpoint %d 日，%s",
                index_code, len(plan), plan[0], plan[-1], len(done),
                "plan-only" if args.plan_only else ("build-only" if getattr(args, "build_only", False) else "开始抓取"),
            )
            if args.plan_only or getattr(args, "build_only", False):
                logger.info(
                    "%s: 探测日计划 %d 个（前 8 个: %s；末 3 个: %s）%s",
                    index_code, len(plan), [d.isoformat() for d in plan[:8]], [d.isoformat() for d in plan[-3:]],
                    "；plan-only 不写盘" if args.plan_only else "；build-only 只重建已有 checkpoint",
                )
                if getattr(args, "build_only", False) and not args.plan_only:
                    for key in sorted(done):
                        item = done[key]
                        snapshots.append(
                            idxh.parse_constituent_snapshot(
                                index_code, key, item["rows"], expected_count=spec.membership_expected
                            )
                        )
                    logger.info("%s: 从 checkpoint 载入 %d 个快照用于重建", index_code, len(done))
                continue

            fetched_now = 0
            for position, query_date in enumerate(plan, start=1):
                key = query_date.isoformat()
                if key in done:
                    continue
                if args.max_probes and fetched_now >= args.max_probes:
                    logger.info("%s: 达到 --max-probes=%d，提前停止（可再次运行续跑）", index_code, args.max_probes)
                    break
                expected = spec.membership_expected
                rows = client.fetch(
                    f"{index_code} {key}",
                    "query_hs300_stocks" if index_code == "000300" else "query_zz500_stocks",
                    date=key,
                    validate=lambda value, exp=expected: len(value) == exp,
                )
                # 解析同时做重复代码校验；失败交由上层重跑（留待下次续跑）。
                idxh.parse_constituent_snapshot(index_code, key, rows, expected_count=expected)
                _append_checkpoint(raw_path, {"index_code": index_code, "query_date": key, "rows": rows})
                done[key] = {"index_code": index_code, "query_date": key, "rows": rows}
                fetched_now += 1
                if fetched_now % 10 == 0 or fetched_now <= 3 or key in {plan[-1].isoformat()}:
                    logger.info(
                        "%s %d/%d %s rows=%d（新抓 %d，累计 checkpoint %d，%.1fs）",
                        index_code, position, len(plan), key, len(rows), fetched_now, len(done), time.time() - started,
                    )

            for key in sorted(done):
                item = done[key]
                snapshots.append(
                    idxh.parse_constituent_snapshot(index_code, key, item["rows"], expected_count=spec.membership_expected)
                )

        if args.plan_only:
            logger.info("plan-only 完成，未写盘")
            return {"task": "index-members", "plan_only": True, "started_at": _now_iso()}

        # 若只完成部分探测，仍落盘当前快照/区间，并标记 incomplete，便于续跑。
        missing: dict[str, list[str]] = {}
        for index_code in wanted:
            todo = _load_membership_checkpoint(raw_dir / f"index_members_{index_code}.jsonl", index_code)
            target = plans.get(index_code)
            if target is None:
                spec = idxh.BENCHMARK_INDEX_SPECS[index_code]
                target = idxh.plan_membership_query_dates(
                    _membership_trade_calendar(client, spec.membership_start_date - timedelta(days=7), end_date + timedelta(days=1), cache_dir=raw_dir),
                    spec.membership_start_date,
                    end_date,
                )
            missing[index_code] = [d.isoformat() for d in target if d.isoformat() not in todo]
        summary = _membership_outputs(staging, snapshots, generated_at=_now_iso())
        summary["incomplete"] = any(bool(value) for value in missing.values())
        summary["missing_query_dates"] = {key: {"count": len(value), "first": value[:3], "last": value[-3:]} for key, value in missing.items()}
        summary["elapsed_seconds"] = round(time.time() - started, 1)
        _write_json(summary, staging / "index_membership_summary.json")
        logger.info(
            "index-members 完成: 快照 %d 个；缺失探测日 %s",
            len(snapshots), {k: len(v) for k, v in missing.items()},
        )
        return summary
    finally:
        client.close()


# ─── (d) baostock 行业截面 + 2025Q1 对账 ──────────────────────────


def run_industry_crosssection(args: argparse.Namespace) -> dict[str, Any]:
    started = time.time()
    staging = _staging(args)
    raw_dir = staging / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    dates = [d.strip() for d in (args.dates or ",".join(DEFAULT_CROSSSECTION_DATES)).split(",") if d.strip()]
    client = BaostockClient()
    raw_by_date: dict[str, list[list[str]]] = {}
    try:
        for query_date in dates:
            raw_path = raw_dir / f"industry_baostock_{query_date}.json"
            if raw_path.exists():
                cached = json.loads(raw_path.read_text(encoding="utf-8"))
                if len(cached.get("rows") or []) >= 5000:
                    raw_by_date[query_date] = cached["rows"]
                    logger.info("crosssection %s: 复用缓存 %d 行", query_date, len(cached["rows"]))
                    continue
            rows = client.fetch(
                f"industry {query_date}",
                "query_stock_industry",
                code="",
                date=query_date,
                validate=lambda value: len(value) >= 5000,
            )
            raw_by_date[query_date] = rows
            _write_json({"date": query_date, "rows": rows, "fields": ["updateDate", "code", "code_name", "industry", "industryClassification"]}, raw_path)
            logger.info("crosssection %s: %d 行（%.1fs）", query_date, len(rows), time.time() - started)
    finally:
        client.close()

    frames: list[pd.DataFrame] = []
    per_date: dict[str, Any] = {}
    snapshot_rows_by_date: dict[str, list[dict[str, Any]]] = {}
    for query_date in dates:
        rows = raw_by_date.get(query_date) or []
        if not rows:
            continue
        counters: Counter[str] = Counter()
        parsed = io.parse_baostock_industry_rows(rows, as_of_date=query_date, counters=counters)
        snapshot_rows_by_date[query_date] = parsed
        frame = pd.DataFrame(parsed)
        frames.append(frame)
        per_date[query_date] = {
            "rows_raw": len(rows),
            "rows_with_industry": len(parsed),
            "rows_blank_industry": counters.get("skipped_empty_industry", 0),
            "rows_unparsed_industry": counters.get("skipped_unparsed_industry", 0),
            "stocks_with_industry": int(frame["stock_code"].nunique()) if not frame.empty else 0,
            "update_dates": sorted({str(v) for v in frame["update_date"].dropna().unique()}) if not frame.empty else [],
        }
    if not frames:
        raise RuntimeError("industry-crosssection: 无任何截面数据")
    all_frame = pd.concat(frames, ignore_index=True)
    snapshots_path = staging / "industry_baostock_snapshots.parquet"
    _write_parquet(all_frame, snapshots_path)

    # 与 CSMAR 2025Q1 Indcd1 对账（主：baostock 2025-03-31 截面；辅：2025-06-30 截面同对 2025Q1）。
    reconcile: dict[str, Any] = {"task": "industry-crosssection.reconcile", "generated_at": _now_iso()}
    diffs_path = staging / "industry_baostock_reconcile_2025Q1_diffs.parquet"
    capco_path = staging / "industry_capco_all.parquet"
    if capco_path.exists():
        capco = pd.read_parquet(capco_path)
        csmar_q1 = capco[capco["report_date"] == pd.Timestamp("2025-03-31")].to_dict("records")
        csmar_q1_codes = {row["stock_code"] for row in csmar_q1}
        reconcile["csmar_report_date"] = "2025-03-31"
        reconcile["csmar_rows"] = len(csmar_q1)
        reconcile["csmar_stocks"] = len(csmar_q1_codes)
        reconcile["snapshots"] = {}
        primary_diffs: list[dict[str, Any]] = []
        for query_date in dates:
            parsed = snapshot_rows_by_date.get(query_date) or []
            if not parsed:
                continue
            diffs, summary = io.reconcile_snapshot_against_csmar(parsed, csmar_q1)
            summary["snapshot_date"] = query_date
            reconcile["snapshots"][query_date] = summary
            if query_date == "2025-03-31":
                primary_diffs = [dict(row, snapshot_date=query_date) for row in diffs]
        if primary_diffs:
            _write_parquet(pd.DataFrame(primary_diffs), diffs_path)
            reconcile["primary_snapshot"] = "2025-03-31"
            reconcile["primary_diff_samples"] = [
                row for row in primary_diffs if row["status"] != "same"
            ][:30]
        reconcile["artifacts"] = {"diffs": str(diffs_path)}
    else:
        reconcile["error"] = f"缺少 {capco_path}，先跑 --task industry-capco 才能对账"

    summary = {
        "task": "industry-crosssection",
        "generated_at": _now_iso(),
        "dates": dates,
        "dates_fetched": sorted(raw_by_date),
        "per_date": per_date,
        "total_rows": int(len(all_frame)),
        "total_stocks": int(all_frame["stock_code"].nunique()),
        "reconcile": reconcile,
        "artifacts": {"snapshots": str(snapshots_path), "reconcile_diffs": str(diffs_path)},
        "limitations": [
            "baostock 行业标注为证监会行业分类，是厂商延续口径，不是官方协会分类公告",
            "空行业行（退市/无分类/部分新股）不伪造；覆盖缺口见 per_date rows_blank_industry",
            "截面为 as-of 快照；updateDate 不是公告日",
        ],
        "elapsed_seconds": round(time.time() - started, 1),
    }
    _write_json(summary, staging / "industry_baostock_summary.json")
    logger.info(
        "industry-crosssection 完成: %d 个截面/%d 行；对账见 industry_baostock_summary.json",
        len(dates), len(all_frame),
    )
    return summary


# ─── CLI ───────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(description="行业/基准历史回补 staging（不写正式库）")
    parser.add_argument(
        "--task",
        required=True,
        choices=("industry-capco", "index-price", "index-members", "industry-crosssection"),
    )
    parser.add_argument("--staging-dir", default=None, help=f"默认 {DEFAULT_STAGING_DIR}")
    parser.add_argument("--dta", default=None, help="FI_T1.dta 路径（中文路径建议用 VD_CSMAR_FI_T1_DTA）")
    parser.add_argument("--chunk-size", type=int, default=50_000)
    parser.add_argument("--end-date", default=None, help="index-price 默认 2026-12-16；index-members 默认 2026-12-14")
    parser.add_argument("--index", choices=("hs300", "zz500", "both"), default="both", help="index-members 抓哪个指数")
    parser.add_argument("--max-probes", type=int, default=0, help="index-members 本次最多新抓 N 个探测日（0=不限）")
    parser.add_argument("--plan-only", action="store_true", help="index-members 只算探测日计划")
    parser.add_argument("--build-only", action="store_true", help="index-members 不抓网络，仅从已有 JSONL checkpoint 重建快照/事件/区间")
    parser.add_argument("--dates", default=None, help="industry-crosssection 逗号分隔日期列表")
    args = parser.parse_args()
    # --index 用 000300/000905 还是 hs300/zz500？
    if args.index == "hs300":
        args.index = "000300"
    elif args.index == "zz500":
        args.index = "000905"

    handlers = {
        "industry-capco": run_industry_capco,
        "index-price": run_index_price,
        "index-members": run_index_members,
        "industry-crosssection": run_industry_crosssection,
    }
    try:
        report = handlers[args.task](args)
    except Exception as error:  # noqa: BLE001 - CLI 顶层把失败如实打印并返回非零
        logger.exception("任务 %s 失败: %s: %s", args.task, type(error).__name__, error)
        raise SystemExit(1) from error
    logger.info("DONE %s: %s", args.task, json.dumps(report, ensure_ascii=False, default=str)[:800])


if __name__ == "__main__":
    main()
