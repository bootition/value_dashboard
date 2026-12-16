"""按**逐行硬证据**修复科创板成交量量纲（reports/135 §P0-1 收尾，2026-11-17）。

为什么需要第二个脚本
--------------------
`repair_star_volume_x100.py` 用「断点前后 20 行成交量中位数之比」判定单位错。
这个判据在**前窗已被污染**时失效（实测 688565–688569：前 20 行里 10 行已 ×100，
中位数被拉低，`post/pre` 只有 2–4，两个分支都不触发 → 被跳过）。
它也只能处理"某日之后整段"，处理不了"只有某几天错"和"整段历史错"。

本脚本改用**逐行硬证据**，不再依赖任何滑动窗口：

判据 A（成交额恒等式，只对 `price_daily_raw` 有效）
    单行满足 ``turnover / (volume * close) ∈ [0.005, 0.05]``
    ⇒ 该行 volume 是真实股数的约 100 倍。
    原理：成交额是真的（钱不会撒谎），``成交额 ≈ 成交量 × 成交均价``；
    若 volume 被放大 100 倍而 turnover 没被放大，比值就会掉到约 0.01。
    实测正常行为 0.98–1.02，污染行为 0.0097–0.0105，中间**没有任何观测值**。

判据 B（双表比值，只对 `price_daily_qfq` 有效）
    ``qfq.volume / raw.volume ≈ 100`` ⇒ qfq 侧 ×100；
    ``≈ 0.01``                          ⇒ qfq 侧被误除过 100。
    前置事实（本脚本 `--audit` 会重新验证）：全库 qfq/raw 成交量比值只落在
    1.00（664,040 行）与 ~100（87,336 行）两簇，**5–59 区间一行都没有** ——
    即 qfq 从不按复权因子缩放成交量。因此 ~100 只能是单位错，不会是"10 送 1"。

为什么必须跑两遍
----------------
688139 是 raw 与 qfq **同时** ×100（两表彼此一致、都与成交额矛盾）。
第一遍（判据 A）只修 raw，修完 raw/qfq 变成 100 → 第二遍（判据 B）才修到 qfq。
脚本按「修 raw → 重算比值 → 修 qfq → 终检」单次执行完成这两遍。

终检（不通过就以退出码 4 失败）
------------------------------
修完后逐股复查：raw 侧不允许再有成交额比值落在污染区间；
raw 与 qfq 的成交量比值不允许再有 >50 或 <0.02 的行。
"修完还留不一致却报成功"是本项目反复出现过的事故形态，故此处硬失败。
终检与全部 UPDATE（raw / qfq / 可选 avg_volume）在同一把单写者锁、同一个
真实数据库事务里执行，且在 COMMIT 之前完成；终检失败或中途任一 UPDATE
失败都会整体 ROLLBACK（含 indicator_snapshot.avg_volume）。备份是写前文件
artifact：锁内按 `affected ∪ raw_target_codes ∪ qfq_target_codes` 确定唯一
`target_codes`（计划 cohort 只用于展示，不参与锁内写入/备份决策），用有界
SELECT COPY 落 parquet；`--recompute-avg-volume` 时第三张目标表
indicator_snapshot 与 helper 同一 cohort/同一 `avg_volume IS NOT NULL` 谓词
备份与更新；未勾选该参数时不写该表也不生成其 artifact；目标为空时 helper 为
no-op，跳过 indicator COPY 并如实报 0 行；备份日志同时记录 target 数与各文件
实际 COPY 行数。

用法
----
    python scripts/repair_star_volume_rows.py              # dry-run + 审计
    python scripts/repair_star_volume_rows.py --audit       # 只看分布，不给修复计划
    python scripts/repair_star_volume_rows.py --yes         # 写库（备份 + 写锁 + 单事务）
    python scripts/repair_star_volume_rows.py --yes --recompute-avg-volume
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import sys
from contextvars import ContextVar, Token
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402
from app.core.storage.path_policy import (  # noqa: E402
    DatabasePathSet,
    PathIsolationError,
    require_formal_maintenance_paths,
)
from app.core.storage.update_lock import (  # noqa: E402
    UpdateLockError,
    exclusive_update,
)
from scripts._maintenance_safety import (  # noqa: E402
    BackupCoverageError,
    require_update_backup_coverage,
    reserve_backup_cohort,
    resolve_backup_root,
)

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S"
)
logger = logging.getLogger(__name__)

STAR_PREFIXES = ("688", "689")

# 判据 A：成交额恒等式比值落在这些区间即判定 volume ×100 / ÷100。
# 区间刻意留得窄：实测正常 0.92–1.09，污染 0.0097–0.0105，中间无观测。
VWAP_POLLUTED = (0.005, 0.05)
VWAP_CLEAN = (0.5, 2.0)

# 判据 B：qfq 与 raw 的成交量比值。
CROSS_X100 = (50.0, 200.0)
CROSS_DIV100 = (0.005, 0.02)

STAR_FILTER = " AND ".join(f"stock_code LIKE '{p}%'" for p in STAR_PREFIXES)


def _star_where(alias: str) -> str:
    return "(" + " OR ".join(f"{alias}.stock_code LIKE '{p}%'" for p in STAR_PREFIXES) + ")"


#: 判据 B 的两条 qfq 更新 SQL（谓词/字段/时间键与原实现逐字一致）；提取为模块常量
#: 只为回归测试能注入"第二条 qfq UPDATE 失败"并验证事务整体回滚。仍由下方
#: `qfq_join` 用完全相同的谓词先计数，不用 UPDATE rowcount。
_QFQ_DIV100_UPDATE_SQL = (
    "UPDATE price_daily_qfq AS q SET volume = q.volume / 100.0 "
    "FROM price_daily_raw AS r "
    "WHERE q.stock_code = r.stock_code AND q.trade_date = r.trade_date "
    f"AND {_star_where('r')} AND r.volume > 0 AND q.volume > 0 "
    "AND q.volume / r.volume BETWEEN ? AND ?"
)
_QFQ_X100_UPDATE_SQL = (
    "UPDATE price_daily_qfq AS q SET volume = q.volume * 100.0 "
    "FROM price_daily_raw AS r "
    "WHERE q.stock_code = r.stock_code AND q.trade_date = r.trade_date "
    f"AND {_star_where('r')} AND r.volume > 0 AND q.volume > 0 "
    "AND q.volume / r.volume BETWEEN ? AND ?"
)


def audit(duck: DuckDBStore) -> None:
    """打印两侧量纲证据分布（判据本身的现场验证）。"""
    logger.info("=== 判据 A：raw 成交额恒等式比值分布 ===")
    for row in duck.read_query(
        f"""
        SELECT CASE
                 WHEN turnover/(volume*close) BETWEEN 0.005 AND 0.05 THEN '~0.01 (raw x100)'
                 WHEN turnover/(volume*close) BETWEEN 0.5   AND 2.0  THEN '~1.00 (正常)'
                 ELSE '其他' END AS bucket,
               COUNT(*) AS n
        FROM price_daily_raw
        WHERE {_star_where('price_daily_raw')}
          AND turnover IS NOT NULL AND volume > 0 AND close > 0
        GROUP BY 1 ORDER BY n DESC
        """
    ):
        logger.info("  %-22s %8d", row["bucket"], row["n"])

    logger.info("=== 判据 B：qfq/raw 成交量比值分布 ===")
    for row in duck.read_query(
        f"""
        WITH x AS (
            SELECT q.volume / r.volume AS ratio
            FROM price_daily_raw r JOIN price_daily_qfq q USING(stock_code, trade_date)
            WHERE {_star_where('r')} AND r.volume > 0 AND q.volume > 0
        )
        SELECT CASE
                 WHEN ratio BETWEEN 0.995 AND 1.005 THEN '~1.00 (一致)'
                 WHEN ratio BETWEEN 90    AND 110   THEN '~100 (qfq x100)'
                 WHEN ratio BETWEEN 0.009 AND 0.011 THEN '~0.01 (qfq /100)'
                 ELSE '其他' END AS bucket,
               COUNT(*) AS n
        FROM x GROUP BY 1 ORDER BY n DESC
        """
    ):
        logger.info("  %-22s %8d", row["bucket"], row["n"])


def plan_raw(duck: DuckDBStore) -> list[dict]:
    """判据 A：成交额证伪的 raw 行。"""
    return duck.read_query(
        f"""
        SELECT stock_code,
               COUNT(*) AS rows,
               MIN(trade_date) AS first_date,
               MAX(trade_date) AS last_date
        FROM price_daily_raw
        WHERE {_star_where('price_daily_raw')}
          AND turnover IS NOT NULL AND volume > 0 AND close > 0
          AND turnover/(volume*close) BETWEEN ? AND ?
        GROUP BY 1 ORDER BY rows DESC
        """,
        list(VWAP_POLLUTED),
    )


def plan_qfq(duck: DuckDBStore) -> list[dict]:
    """判据 B：与 raw 相差约 100 倍的 qfq 行（在 raw 修完之后计算）。"""
    return duck.read_query(
        f"""
        SELECT r.stock_code,
               COUNT(*) FILTER (WHERE q.volume/r.volume BETWEEN ? AND ?) AS x100_rows,
               COUNT(*) FILTER (WHERE q.volume/r.volume BETWEEN ? AND ?) AS div100_rows,
               MIN(r.trade_date) AS first_date,
               MAX(r.trade_date) AS last_date
        FROM price_daily_raw r JOIN price_daily_qfq q USING(stock_code, trade_date)
        WHERE {_star_where('r')} AND r.volume > 0 AND q.volume > 0
        GROUP BY 1
        HAVING x100_rows > 0 OR div100_rows > 0
        ORDER BY x100_rows DESC, div100_rows DESC
        """,
        [*CROSS_X100, *CROSS_DIV100],
    )


class TerminalCheckFailed(RuntimeError):
    """终检未通过：携带事务内终检结果与统计，供回滚后如实报错（仍退出码 4）。"""

    def __init__(self, post: dict, stats: dict[str, int]) -> None:
        super().__init__("terminal check failed")
        self.post = post
        self.stats = stats


def terminal_check(duck: DuckDBStore, conn=None) -> dict:
    """终检：两侧都不允许再有量纲离群行；原判据/阈值/字段不变。

    ``conn`` 可选：传入时在**同一个写事务连接**上执行（COMMIT 前终检）；
    不传时保持原有只读调用方式（``duck.read_query``），供 dry-run/修复前审计
    与既有调用方兼容。
    """
    raw_sql = f"""
        SELECT COUNT(*) AS n FROM price_daily_raw
        WHERE {_star_where('price_daily_raw')}
          AND turnover IS NOT NULL AND volume > 0 AND close > 0
          AND turnover/(volume*close) BETWEEN ? AND ?
    """
    cross_sql = f"""
        SELECT COUNT(*) AS n
        FROM price_daily_raw r JOIN price_daily_qfq q USING(stock_code, trade_date)
        WHERE {_star_where('r')} AND r.volume > 0 AND q.volume > 0
          AND (q.volume/r.volume > 50 OR q.volume/r.volume < 0.02)
    """
    if conn is None:
        raw_bad = duck.read_query(raw_sql, list(VWAP_POLLUTED))[0]["n"]
        cross_bad = duck.read_query(cross_sql)[0]["n"]
    else:
        raw_bad = conn.execute(raw_sql, list(VWAP_POLLUTED)).fetchone()[0]
        cross_bad = conn.execute(cross_sql).fetchone()[0]
    return {"raw_vwap_outliers": int(raw_bad), "cross_unit_outliers": int(cross_bad)}


_recompute_coverage_binding: ContextVar[
    tuple[object, Path, Path, DatabasePathSet] | None
] = ContextVar("vd_rows_recompute_coverage_binding", default=None)


def _bind_recompute_coverage(
    conn,
    *,
    backup_dir: Path,
    backup_path: Path,
    paths: DatabasePathSet,
) -> Token:
    """锁内把本次 main 真实创建的 indicator artifact 绑定给 recompute helper。

    返回 ContextVar Token；调用方必须在 finally 中
    _reset_recompute_coverage(token)，不能跨 invocation 覆盖或泄漏
    （连续调用/失败路径都复位到绑定前的值）。绑定值包含本次真实 conn、
    真实 backup_dir、exact Parquet 路径与已验证 paths。
    """
    return _recompute_coverage_binding.set(
        (conn, backup_dir, backup_path, paths)
    )


def _reset_recompute_coverage(token: Token) -> None:
    """按 Token 复位 ContextVar（必须在设置它的同一上下文/调用方 finally）。"""
    _recompute_coverage_binding.reset(token)


@contextlib.contextmanager
def _recompute_coverage_scope(
    conn,
    *,
    backup_dir: Path,
    backup_path: Path,
    paths: DatabasePathSet,
):
    """调用方 with-binding：把同一 conn + 真实 backup_dir + exact Parquet 路径

    作用于原 recompute_avg_volume；无论成功、异常还是连续调用，退出时按
    Token 恢复绑定前的 ContextVar 值。
    """
    token = _bind_recompute_coverage(
        conn,
        backup_dir=backup_dir,
        backup_path=backup_path,
        paths=paths,
    )
    try:
        yield
    finally:
        _reset_recompute_coverage(token)


def recompute_avg_volume(
    conn,
    codes: list[str],
    *,
    backup_indicator_path: Path | None = None,
    backup_dir: Path | None = None,
    paths: DatabasePathSet | None = None,
) -> int:
    """受影响股票的 20 日均量重算（更换量纲后必须同步，否则快照仍带旧量纲）。

    task-259：写前主键覆盖证明来自显式 backup_indicator_path（必须同时给
    paths）或调用方以 ContextVar Token/with-scope 绑定的真实 artifact
    （同一 conn + 真实 backup_dir + exact Parquet 路径）。两者都没有时：
    先按原 count 证明确实没有目标行才安全返回 0；只要原 count > 0、会写
    任何行，就在 UPDATE 前抛 BackupCoverageError，绝不 warning 后裸写。
    绝不从 PROJECT_ROOT/.planning 自授权任何路径。
    """
    binding = _recompute_coverage_binding.get()
    if binding is not None and binding[0] is not conn:
        raise BackupCoverageError(
            "ContextVar 绑定的事务 conn 与本次调用 conn 不一致；拒绝使用其他调用的备份 artifact"
        )
    if not codes:
        return 0
    slots = ", ".join("?" for _ in codes)
    # DuckDB UPDATE 不给 rowcount；用同一谓词先数目标行数。
    updated = int(
        conn.execute(
            f"SELECT COUNT(*) FROM indicator_snapshot "
            f"WHERE stock_code IN ({slots}) AND avg_volume IS NOT NULL",
            codes,
        ).fetchone()[0]
        or 0
    )
    update_sql = f"""
        WITH w AS (
            SELECT p.stock_code, AVG(p.volume) AS avg_v
            FROM (
                SELECT stock_code, volume,
                       ROW_NUMBER() OVER (PARTITION BY stock_code ORDER BY trade_date DESC) AS rn
                FROM price_daily_raw
                WHERE stock_code IN ({slots})
            ) p
            WHERE p.rn <= 20
            GROUP BY p.stock_code
        )
        UPDATE indicator_snapshot AS s SET avg_volume = w.avg_v
        FROM w WHERE s.stock_code = w.stock_code AND s.avg_volume IS NOT NULL
        """
    coverage_args: tuple[Path, Path, DatabasePathSet] | None = None
    if backup_indicator_path is not None:
        if paths is None:
            raise BackupCoverageError(
                "提供 backup_indicator_path 时必须同时提供已验证的 paths"
            )
        resolved_dir = (
            Path(backup_dir)
            if backup_dir is not None
            else Path(backup_indicator_path).parent
        )
        coverage_args = (resolved_dir, Path(backup_indicator_path), paths)
    elif binding is not None:
        coverage_args = (binding[1], binding[2], binding[3])
    if coverage_args is None:
        if updated == 0:
            logger.info(
                "[COVERAGE] indicator_snapshot：未提供写前备份 artifact 路径/binding；"
                "原 count=0，安全 noop"
            )
            return 0
        raise BackupCoverageError(
            "indicator_snapshot: 未提供写前备份 artifact 路径/binding，但原 count="
            f"{updated} 行将被 UPDATE；拒绝写入"
        )
    coverage = require_update_backup_coverage(
        conn,
        table="indicator_snapshot",
        update_sql=update_sql,
        params=list(codes),
        primary_key=("stock_code", "report_date"),
        backup_path=coverage_args[1],
        backup_dir=coverage_args[0],
        paths=coverage_args[2],
    )
    logger.info(
        "[COVERAGE] indicator_snapshot：写前目标 %d 行全部命中备份 %s",
        coverage.target_row_count,
        coverage.backup_path.name,
    )
    conn.execute(update_sql, codes)
    return updated


def main() -> None:
    ap = argparse.ArgumentParser(description="按逐行硬证据修复科创板成交量量纲")
    ap.add_argument("--yes", action="store_true", help="确认写库（默认 dry-run）")
    ap.add_argument("--audit", action="store_true", help="只打印量纲分布，不给修复计划")
    ap.add_argument(
        "--recompute-avg-volume",
        action="store_true",
        help="同时重算受影响股票的 indicator_snapshot.avg_volume",
    )
    args = ap.parse_args()

    try:
        paths = require_formal_maintenance_paths()
    except PathIsolationError as error:
        ap.error(str(error))

    duck = DuckDBStore(paths=paths)
    audit(duck)
    if args.audit:
        return

    raw_plan = plan_raw(duck)
    logger.info("=== raw 侧待修：%d 只 / %d 行（成交额证伪）===",
                len(raw_plan), sum(int(r["rows"]) for r in raw_plan))
    for row in raw_plan:
        logger.info("  %s  %5d 行  %s ~ %s",
                    row["stock_code"], row["rows"], row["first_date"], row["last_date"])

    qfq_plan = plan_qfq(duck)
    logger.info("=== qfq 侧待修（按修复前比值预估）：%d 只 / %d 行 ===",
                len(qfq_plan),
                sum(int(r["x100_rows"]) + int(r["div100_rows"]) for r in qfq_plan))
    for row in qfq_plan[:10]:
        logger.info("  %s  x100=%d  div100=%d",
                    row["stock_code"], row["x100_rows"], row["div100_rows"])
    if len(qfq_plan) > 10:
        logger.info("  …… 其余 %d 只略", len(qfq_plan) - 10)

    pre = terminal_check(duck)
    logger.info("修复前终检：%s", pre)

    if not args.yes:
        logger.info("[DRY RUN] 未写库；加 --yes 执行")
        return

    # 固定备份根：仍是 <project>/.planning，但走共享锚点事实（task-232）。
    # 纯校验在拿锁/建目录/COPY/UPDATE 之前完成；非法根有界 exit 2。
    backup_root = PROJECT_ROOT / ".planning"
    try:
        resolve_backup_root(
            backup_root,
            env=paths.env,
            run_root=paths.run_root,
            project_root=PROJECT_ROOT,
        )
    except PathIsolationError as error:
        logger.error("[ERROR] 备份路径校验失败: %s", error)
        raise SystemExit(2) from error
    affected: set[str] = {str(r["stock_code"]) for r in raw_plan}
    affected.update(str(r["stock_code"]) for r in qfq_plan)
    stats: dict[str, int] = {}

    try:
        # 外层单写者锁 + 真 store.transaction()：备份、raw/qfq 联动、可选 avg_volume
        # 与提交前终检全部属于同一个 cohort / 同一个 BEGIN…COMMIT（或 ROLLBACK）。
        with exclusive_update(paths.duckdb_path), duck.transaction() as conn:
            try:
                backup_dir = reserve_backup_cohort(
                    backup_root,
                    env=paths.env,
                    run_root=paths.run_root,
                    project_root=PROJECT_ROOT,
                    stem=(
                        "maintenance-backup-star-volume-rows-"
                        f"{datetime.now():%Y%m%d_%H%M%S}"
                    ),
                )
            except PathIsolationError as error:
                logger.error("[ERROR] 备份目录校验/创建失败: %s", error)
                raise SystemExit(2) from error
            raw_where = f"""
                {_star_where('price_daily_raw')}
                  AND turnover IS NOT NULL AND volume > 0 AND close > 0
                  AND turnover/(volume*close) BETWEEN ? AND ?
            """
            qfq_join = f"""
                FROM price_daily_raw AS r
                JOIN price_daily_qfq AS q
                  ON q.stock_code = r.stock_code AND q.trade_date = r.trade_date
                WHERE {_star_where('r')} AND r.volume > 0 AND q.volume > 0
                  AND q.volume / r.volume BETWEEN ? AND ?
            """

            # 写前备份使用「受验证 code cohort」：计划 cohort ∪ 事务内按与 UPDATE 完全
            # 相同谓词重新查出的实际目标代码；按代码有界 SELECT COPY，绝不整表无界 COPY。
            # raw 目标代码 + 修复前 qfq 目标代码覆盖 raw 修复后新进入判据 B 的联动目标。
            raw_target_codes = {
                str(row[0])
                for row in conn.execute(
                    f"SELECT DISTINCT stock_code FROM price_daily_raw WHERE {raw_where}",
                    list(VWAP_POLLUTED),
                ).fetchall()
            }
            qfq_target_codes: set[str] = set()
            for cross_params in (CROSS_X100, CROSS_DIV100):
                qfq_target_codes.update(
                    str(row[0])
                    for row in conn.execute(
                        "SELECT DISTINCT r.stock_code " + qfq_join,
                        list(cross_params),
                    ).fetchall()
                )
            # 锁内唯一 target cohort：计划 cohort ∪ raw 实查目标 ∪ 修复前 qfq 实查目标。
            # raw/qfq 备份、可选 indicator_snapshot 备份、avg_volume 重算参数与统计
            # 全部共用这一集合；计划期列表不参与锁内写入/备份/统计决策，也不允许
            # 在锁内按计划期重选第二份 target 列表。
            target_codes = sorted(affected | raw_target_codes | qfq_target_codes)
            if any(not code.startswith(STAR_PREFIXES) for code in target_codes):
                raise ValueError(f"拒绝把非科创板代码纳入目标 cohort：{target_codes!r}")
            raw_qfq_backup_rows: dict[str, int] = {}
            for table in ("price_daily_raw", "price_daily_qfq"):
                target = str(backup_dir / f"{table}.parquet").replace("'", "''")
                if target_codes:
                    slots = ", ".join("?" for _ in target_codes)
                    copied = conn.execute(
                        f"COPY (SELECT * FROM {table} WHERE stock_code IN ({slots}) "
                        f"ORDER BY stock_code, trade_date) TO '{target}' "
                        "(FORMAT PARQUET, COMPRESSION ZSTD)",
                        target_codes,
                    ).fetchone()
                else:
                    copied = conn.execute(
                        f"COPY (SELECT * FROM {table} WHERE FALSE) TO '{target}' "
                        "(FORMAT PARQUET, COMPRESSION ZSTD)"
                    ).fetchone()
                raw_qfq_backup_rows[table] = int(copied[0] or 0)
            indicator_backup_rows = 0
            indicator_backup_status = "untouched"
            if args.recompute_avg_volume:
                # 第三 target（indicator_snapshot）只在显式 --recompute-avg-volume 时由
                # helper 写入，且只更新 target_codes 中 avg_volume IS NOT NULL 的行；
                # 备份与写入谓词同界（同一目标 code 集、非空 avg_volume）。目标存在但
                # avg 全 NULL 时仍生成 0 行真实 parquet 并明确报 rows=0；目标为空时
                # helper 为 no-op，跳过实际 indicator COPY 并如实报 0 行（不造空文件）。
                if target_codes:
                    target = str(backup_dir / "indicator_snapshot.parquet").replace("'", "''")
                    slots = ", ".join("?" for _ in target_codes)
                    copied = conn.execute(
                        f"COPY (SELECT * FROM indicator_snapshot WHERE stock_code IN ({slots}) "
                        "AND avg_volume IS NOT NULL ORDER BY stock_code, report_date) "
                        f"TO '{target}' (FORMAT PARQUET, COMPRESSION ZSTD)",
                        target_codes,
                    ).fetchone()
                    indicator_backup_rows = int(copied[0] or 0)
                    indicator_backup_status = f"rows={indicator_backup_rows}"
                else:
                    indicator_backup_status = "skipped:target_codes=0;rows=0"
            logger.info(
                "[BACKUP] %s (target_codes=%d; raw_rows=%d; qfq_rows=%d; "
                "indicator_snapshot=%s)",
                backup_dir,
                len(target_codes),
                raw_qfq_backup_rows["price_daily_raw"],
                raw_qfq_backup_rows["price_daily_qfq"],
                indicator_backup_status,
            )

            def _count(sql: str, params: list) -> int:
                """DuckDB 的 UPDATE 不返回 rowcount（实测 -1），只能先按同一谓词数一遍。"""
                return int(conn.execute(sql, params).fetchone()[0] or 0)

            # —— 第一遍：判据 A 修 raw ——
            stats["raw_rows_fixed"] = _count(
                f"SELECT COUNT(*) FROM price_daily_raw WHERE {raw_where}",
                list(VWAP_POLLUTED),
            )
            raw_coverage = require_update_backup_coverage(
                conn,
                table="price_daily_raw",
                update_sql=f"UPDATE price_daily_raw SET volume = volume / 100.0 WHERE {raw_where}",
                params=list(VWAP_POLLUTED),
                primary_key=("stock_code", "trade_date"),
                backup_path=backup_dir / "price_daily_raw.parquet",
                backup_dir=backup_dir,
                paths=paths,
            )
            logger.info(
                "[COVERAGE] price_daily_raw：写前目标 %d 行全部命中备份 %s",
                raw_coverage.target_row_count,
                raw_coverage.backup_path.name,
            )
            conn.execute(
                f"UPDATE price_daily_raw SET volume = volume / 100.0 WHERE {raw_where}",
                list(VWAP_POLLUTED),
            )

            # —— 第二遍：判据 B 修 qfq（此时 raw 已正确，比值才有意义）——
            stats["qfq_rows_div100"] = _count("SELECT COUNT(*) " + qfq_join, list(CROSS_X100))
            qfq_div100_coverage = require_update_backup_coverage(
                conn,
                table="price_daily_qfq",
                update_sql=_QFQ_DIV100_UPDATE_SQL,
                params=list(CROSS_X100),
                primary_key=("stock_code", "trade_date"),
                backup_path=backup_dir / "price_daily_qfq.parquet",
                backup_dir=backup_dir,
                paths=paths,
            )
            logger.info(
                "[COVERAGE] price_daily_qfq(div100)：写前目标 %d 行全部命中备份 %s",
                qfq_div100_coverage.target_row_count,
                qfq_div100_coverage.backup_path.name,
            )
            conn.execute(_QFQ_DIV100_UPDATE_SQL, list(CROSS_X100))
            stats["qfq_rows_x100"] = _count("SELECT COUNT(*) " + qfq_join, list(CROSS_DIV100))
            qfq_x100_coverage = require_update_backup_coverage(
                conn,
                table="price_daily_qfq",
                update_sql=_QFQ_X100_UPDATE_SQL,
                params=list(CROSS_DIV100),
                primary_key=("stock_code", "trade_date"),
                backup_path=backup_dir / "price_daily_qfq.parquet",
                backup_dir=backup_dir,
                paths=paths,
            )
            logger.info(
                "[COVERAGE] price_daily_qfq(x100)：写前目标 %d 行全部命中备份 %s",
                qfq_x100_coverage.target_row_count,
                qfq_x100_coverage.backup_path.name,
            )
            conn.execute(_QFQ_X100_UPDATE_SQL, list(CROSS_DIV100))

            if args.recompute_avg_volume:
                stats["avg_volume_targets"] = len(target_codes)
                with _recompute_coverage_scope(
                    conn,
                    backup_dir=backup_dir,
                    backup_path=backup_dir / "indicator_snapshot.parquet",
                    paths=paths,
                ):
                    stats["avg_volume_rows"] = recompute_avg_volume(conn, target_codes)

            # —— 终检：必须在同一写事务连接上、COMMIT 之前执行（raw/qfq 与可选
            # avg_volume 都已写入）；任一离群 → 抛异常让 duck.transaction() 整体回滚。
            post = terminal_check(duck, conn=conn)
            if post["raw_vwap_outliers"] or post["cross_unit_outliers"]:
                raise TerminalCheckFailed(post=post, stats=stats)

        logger.info("修复结果：%s", stats)
        logger.info("修复后终检：%s", post)
        logger.info("终检通过：raw 与 qfq 量纲一致，且与成交额自洽。")
    except TerminalCheckFailed as failure:
        logger.error("修复结果（事务内，已回滚未提交）：%s", failure.stats)
        logger.error("修复后终检（事务内，已回滚未提交）：%s", failure.post)
        logger.error(
            "终检未通过：仍有 raw 成交额离群 %d 行、双表量纲离群 %d 行。"
            "事务已整体回滚，raw/qfq/indicator_snapshot 保持修复前状态；"
            "不报成功——请检查判据区间或是否存在第三种错法。",
            failure.post["raw_vwap_outliers"], failure.post["cross_unit_outliers"],
        )
        raise SystemExit(4) from failure
    except UpdateLockError as error:
        logger.error("自动更新正在持锁，稍后重试：%s", error)
        raise SystemExit(3) from error


if __name__ == "__main__":
    main()
