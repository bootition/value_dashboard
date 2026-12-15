"""清理 `balance_sheet` 补采科目的两类脏值（一次性维护脚本，可重复跑）。

背景（`reports/139` 第二轮对抗性验收 P1 + 第三轮复核）
------------------------------------------------------
`scripts/fetch_balance_sheet_subjects.py` 第一版有两个问题，留下了一批脏值：

1. **推导累计折旧**：**银行**模板没有「累计折旧」列时，脚本用 `原值 − 净值` 填充。
   但那个差里混着**固定资产减值准备**（库内没有该科目），不是会计数。
   ⚠️ 注意范围修正（第三轮复核）：只清 **银行**，**非银金融（券商）不要清** ——
   券商模板有真实的「累计折旧」列，实测 667 行值满足 `原值 − 折旧 − 净值 ≈ 0`
   （无减值时精确闭合），清掉它们等于删真数据。
2. **原值 < 净值**：少数行 `fixed_assets_gross < fixed_assets − 1 元`，
   说明该股的 `fixed_assets` 与新浪「固定资产原值」不是同一口径
   （实测 15 行全是非金融，如 000722 FY2025：原值 28.11 亿 / 折旧 13.71 亿 / 库内净值 41.38 亿）。
   这类行两列都不可信 → 一并置 NULL，并记 `indicator_null_reason`

写库纪律
--------
- 默认 dry-run；`--yes` 才写，且走 `exclusive_update` 单写者锁；
- 写前把**受影响行**（含 7 个补采列）导出成 Parquet 备份到 `.planning/maintenance-backup-*`，
  备份路径写进证据 JSON（第二轮验收指出「备份里没有这 7 列、无法回滚」）；
- 改前/改后用**同一谓词**各数一遍，不采信驱动返回值（AGENTS R2）。
- 2026-12-16（task-205）：备份 COPY 与两条目标 UPDATE 收进同一个真实
  `store.transaction()`（BEGIN/COMMIT；第一或第二条 UPDATE 失败、或写后
  复核非零时整体 ROLLBACK，不再让第一条 UPDATE 单独提交）。只有提交成功
  后才输出证据/成功；失败输出有界错误且不打印完成。
- 2026-12-16（task-227）：`--backup-root` 与 `fix_core_tier1_misfill.py`、
  canonical `backup_tables` 共用同一纯路径解析事实：锚点 raw 绝对路径必须
  等于 resolve（根或祖先 junction/symlink/大小写重定向一律拒绝），目标必须
  解析在该可信锚点内、无 `..` 段、父链全为目录，正式 data 根永远保留；
  缺失锚点允许随后创建。可写模式（--yes）即使在候选查询/拿锁前也先校验
  根，非法根有界 exit 2 且不建目录/不写库；合法零候选仍不备份、不拿锁。
  dry-run 预览不要求备份根可用。相对路径按正式档项目根（`.planning`）
  或测试/暂存档 `run_root` 解析；COPY 路径中的单引号仍按 SQL 字面量转义。
  失败输出不含 `[BACKUP]`，只在提交成功后输出证据 JSON。

用法
----
    python scripts/repair_bs_subjects_implausible.py                 # dry-run
    python scripts/repair_bs_subjects_implausible.py --yes --json-out evidence.json
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.financial_period import cn_today  # noqa: E402
from app.core.storage.duckdb_store import DuckDBStore, DuckDBWriteLockError  # noqa: E402
from app.core.storage.path_policy import (  # noqa: E402
    DatabasePathSet,
    PathIsolationError,
    project_root,
)
from app.core.storage.update_lock import UpdateLockError, exclusive_update  # noqa: E402
from scripts._maintenance_safety import (  # noqa: E402
    reserve_backup_cohort,
    resolve_backup_destination,
    resolve_backup_root,
)

#: 1) 银行模板无「累计折旧」列 → 该列一律不可信（**只针对银行**，券商有真值）
SQL_BANK_ACCUM_COUNT = """
SELECT COUNT(*) AS n
FROM balance_sheet b
JOIN stock_meta m USING (stock_code)
WHERE b.accumulated_depreciation IS NOT NULL
  AND COALESCE(m.sw_level1, '') = '银行'
"""

SQL_BANK_ACCUM_APPLY = """
UPDATE balance_sheet AS b
SET accumulated_depreciation = NULL
FROM stock_meta m
WHERE m.stock_code = b.stock_code
  AND b.accumulated_depreciation IS NOT NULL
  AND COALESCE(m.sw_level1, '') = '银行'
"""

#: 2) 原值 < 净值 − 1 元：两列口径不可信 → 一并置 NULL（不限行业）
SQL_IMPLAUSIBLE_COUNT = """
SELECT COUNT(*) AS n
FROM balance_sheet
WHERE fixed_assets_gross IS NOT NULL
  AND fixed_assets IS NOT NULL
  AND fixed_assets_gross < fixed_assets - 1.0
"""

SQL_IMPLAUSIBLE_APPLY = """
UPDATE balance_sheet
SET fixed_assets_gross = NULL,
    accumulated_depreciation = NULL
WHERE fixed_assets_gross IS NOT NULL
  AND fixed_assets IS NOT NULL
  AND fixed_assets_gross < fixed_assets - 1.0
"""

#: 受影响行（备份用，含 7 个补采列）
SQL_AFFECTED_ROWS = """
SELECT b.stock_code, b.report_date, b.fixed_assets, b.fixed_assets_gross,
       b.accumulated_depreciation, b.other_current_assets, b.receivables_financing,
       b.long_term_payables, b.investment_property, b.development_expenditure
FROM balance_sheet b
LEFT JOIN stock_meta m USING (stock_code)
WHERE (b.accumulated_depreciation IS NOT NULL AND COALESCE(m.sw_level1, '') = '银行')
   OR (b.fixed_assets_gross IS NOT NULL AND b.fixed_assets IS NOT NULL
       AND b.fixed_assets_gross < b.fixed_assets - 1.0)
"""


def _sql_literal(value: str | Path) -> str:
    """Escape a filesystem path for a single-quoted SQL string literal."""
    text = value.as_posix() if isinstance(value, Path) else value
    return text.replace("'", "''")


def _resolve_backup_root(raw_root: str, paths: DatabasePathSet) -> Path:
    """Resolve --backup-root through the shared trusted-anchor policy."""
    try:
        return resolve_backup_root(
            raw_root,
            env=paths.env,
            run_root=getattr(paths, "run_root", None),
            project_root=project_root(),
        )
    except PathIsolationError as error:
        raise PathIsolationError(f"--backup-root {error}") from error


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="清理补采科目脏值（默认 dry-run）")
    parser.add_argument("--yes", action="store_true", help="真正写库（需要单写者锁）")
    parser.add_argument("--json-out", default="", help="把证据 JSON 写到指定路径")
    parser.add_argument("--backup-root", default=".planning", help="备份根目录（默认 .planning）")
    args = parser.parse_args(argv)

    try:
        paths = DatabasePathSet.from_env()
    except PathIsolationError as error:
        print(f"[ERROR] 路径校验失败: {error}", file=sys.stderr)
        return 2
    backup_root: Path | None = None
    if args.yes:
        # Write mode: validate the backup root before any candidate SQL, store
        # open or lock acquisition.  Even zero candidates must reject an unsafe
        # root with bounded exit 2 (task-214 B2 / task-227).
        try:
            backup_root = _resolve_backup_root(args.backup_root, paths)
        except PathIsolationError as error:
            print(f"[ERROR] {error}", file=sys.stderr)
            return 2
    store = DuckDBStore(paths=paths)
    evidence: dict[str, object] = {
        "mode": "WRITE" if args.yes else "DRY-RUN",
        "database": str(paths.duckdb_path),
        "planned_at": datetime.now(UTC).isoformat(),
        "today_cn": str(cn_today()),
    }
    before_bank = int(store.read_query(SQL_BANK_ACCUM_COUNT)[0]["n"])
    before_impl = int(store.read_query(SQL_IMPLAUSIBLE_COUNT)[0]["n"])
    evidence["before"] = {
        "bank_accumulated_depreciation_rows": before_bank,
        "implausible_gross_lt_net_rows": before_impl,
    }
    if not args.yes:
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        print("[dry-run] 未写库；加 --yes 执行")
        return 0
    if before_bank == 0 and before_impl == 0:
        print(json.dumps(evidence, ensure_ascii=False, indent=2))
        print("[repair] 无需修改")
        return 0

    # 备份受影响行（含 7 个补采列），第二轮验收指出旧版备份缺这些列 → 无法回滚
    assert backup_root is not None
    backup_path: Path = backup_root
    try:
        with exclusive_update(paths.duckdb_path):
            backup_dir = reserve_backup_cohort(
                args.backup_root,
                env=paths.env,
                run_root=paths.run_root,
                project_root=project_root(),
                stem=f"maintenance-backup-bs-subjects-{datetime.now():%Y%m%d_%H%M%S}",
            )
            backup_path = resolve_backup_destination(
                backup_dir / "balance_sheet_subjects.parquet",
                env=paths.env,
                run_root=paths.run_root,
                project_root=project_root(),
            )
            backup_path_sql = _sql_literal(backup_path)
            # 同一真实事务：先 COPY 备份（失败时 parquet 仍保留写前快照），
            # 再执行原两条 UPDATE；任一失败或写后复核非零 -> 整体 ROLLBACK。
            with store.transaction() as conn:
                conn.execute(
                    f"COPY ({SQL_AFFECTED_ROWS}) TO '{backup_path_sql}' (FORMAT PARQUET)"
                )
                conn.execute(SQL_BANK_ACCUM_APPLY)
                conn.execute(SQL_IMPLAUSIBLE_APPLY)
                after_bank_in_tx = int(conn.execute(SQL_BANK_ACCUM_COUNT).fetchone()[0])
                after_impl_in_tx = int(conn.execute(SQL_IMPLAUSIBLE_COUNT).fetchone()[0])
                if after_bank_in_tx != 0 or after_impl_in_tx != 0:
                    raise RuntimeError(
                        "写后复核失败："
                        f"bank={after_bank_in_tx}, implausible={after_impl_in_tx}，事务回滚"
                    )
    except PathIsolationError as error:
        print(f"[ERROR] 备份路径校验失败: {error}", file=sys.stderr)
        return 2
    except (UpdateLockError, DuckDBWriteLockError) as error:
        print(f"[ERROR] 检测到写锁生效，拒绝并发写入: {error}", file=sys.stderr)
        return 3
    except Exception as error:  # noqa: BLE001 - 事务失效必须回滚并给出有界错误
        print(
            f"[ABORT] 写库失败，事务已回滚，未写入任何行: {error}；"
            f"备份目标: {backup_path}",
            file=sys.stderr,
        )
        return 1
    after_bank = int(store.read_query(SQL_BANK_ACCUM_COUNT)[0]["n"])
    after_impl = int(store.read_query(SQL_IMPLAUSIBLE_COUNT)[0]["n"])
    evidence["after"] = {
        "bank_accumulated_depreciation_rows": after_bank,
        "implausible_gross_lt_net_rows": after_impl,
    }
    evidence["backup"] = {"path": str(backup_path), "restore_hint": (
        "CREATE TABLE _restore AS SELECT * FROM read_parquet('" + backup_path_sql + "');"
        " 再按 (stock_code, report_date) 回填 7 个补采列"
    )}
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0 if (after_bank == 0 and after_impl == 0) else 2


if __name__ == "__main__":
    sys.exit(main())
