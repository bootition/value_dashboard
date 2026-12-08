"""把 `balance_sheet.core_tier1_capital_adequacy_ratio` 的历史错值置 NULL。

## 为什么

`app/core/supplement.py` 此前把东财 F10 的 `CQBL` 映射进这一列，并注释成
「对银行是核心一级资本充足率」。**这个判断是错的**：

- 全库 76 行非空值**严格等于 `total_liabilities / total_equity`**（产权比率），
  76/76 位精确到 1e-9；
- 44/76 行出现「核心一级 > 一级」——资本充足率逻辑上不可能
  （核心一级 ≤ 一级 ≤ 资本充足）；
- 东财 `RPT_F10_FINANCE_MAINFINADATA` 的 165 个字段里**只有**
  `NEWCAPITALADER`（资本充足率）与 `FIRST_ADEQUACY_RATIO`（一级），
  **不提供核心一级资本充足率**。

而 `app/core/storage/schema.py` 的设计本来就是「这 6 个监管比率保持 NULL
并如实披露，不用估算填充」。所以错值必须清掉，回到 NULL。

## 影响面

这一列会被 `app/core/screening/engine.py` 与 DSL 字段选择器直接引用，
错值会污染「筛选核心一级资本充足率 > X」这类条件。已修映射后，
本脚本负责把历史错值还原为 NULL。

## 用法

    python scripts/fix_core_tier1_misfill.py            # dry-run，只报告
    python scripts/fix_core_tier1_misfill.py --yes      # 真写库（会先备份）
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.storage.path_policy import (  # noqa: E402
    project_root,
    require_formal_maintenance_paths,
)
from app.core.storage.update_lock import any_write_lock_active  # noqa: E402

COLUMN = "core_tier1_capital_adequacy_ratio"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--yes", action="store_true", help="确认写库（默认 dry-run）")
    args = ap.parse_args()

    paths = require_formal_maintenance_paths()
    if args.yes and any_write_lock_active(paths.duckdb_path):
        print("检测到写锁生效，拒绝并发写入。", file=sys.stderr)
        raise SystemExit(3)

    from app.core.storage.duckdb_store import DuckDBStore

    duck = DuckDBStore(paths=paths)

    with duck.read_connection() as conn:
        total, nonnull = conn.execute(
            f"select count(*), count({COLUMN}) from balance_sheet"
        ).fetchone()
        exact = conn.execute(
            f"""select count(*) from balance_sheet
                where {COLUMN} is not null
                  and abs({COLUMN} - total_liabilities / total_equity) < 1e-9"""
        ).fetchone()[0]
        impossible = conn.execute(
            f"""select count(*) from balance_sheet
                where {COLUMN} is not null
                  and tier1_capital_adequacy_ratio is not null
                  and {COLUMN} > tier1_capital_adequacy_ratio"""
        ).fetchone()[0]
        sample = conn.execute(
            f"""select stock_code, report_date,
                       round({COLUMN}, 6) as misfilled,
                       round(total_liabilities / total_equity, 6) as debt_to_equity,
                       round(tier1_capital_adequacy_ratio, 4) as tier1,
                       round(capital_adequacy_ratio, 4) as total_car
                from balance_sheet where {COLUMN} is not null
                order by stock_code, report_date desc limit 8"""
        ).fetchall()

    print(f"balance_sheet 总行数        : {total}")
    print(f"{COLUMN} 非空行数      : {nonnull}")
    print(f"  其中 == 产权比率(1e-9)    : {exact}  ({100.0 * exact / nonnull if nonnull else 0:.1f}%)")
    print(f"  其中 核心一级 > 一级(不可能): {impossible}")
    print("\n样例（应看到 misfilled ≈ debt_to_equity 且 misfilled 与 tier1 关系混乱）：")
    print(f"  {'code':<8}{'period':<12}{'错值':>10}{'产权比率':>12}{'一级':>9}{'资本充足':>10}")
    for row in sample:
        print(f"  {row[0]:<8}{str(row[1]):<12}{row[2]:>10}{row[3]:>12}{row[4]:>9}{row[5]:>10}")

    if nonnull == 0:
        print("\n没有需要清理的行。")
        return
    if exact != nonnull:
        print(
            f"\n⚠️ 只有 {exact}/{nonnull} 行严格等于产权比率，"
            "与全量假设不符 —— 请人工复核后再执行 --yes。",
            file=sys.stderr,
        )

    if not args.yes:
        print(f"\n[DRY RUN] 将要置 NULL 的行数：{nonnull}")
        print("确认无误后加 --yes 真写库。")
        return

    backup_dir = project_root() / ".planning" / f"maintenance-backup-core-tier1-null-{datetime.now():%Y%m%d_%H%M%S}"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = str(backup_dir / "balance_sheet_core_tier1.parquet").replace("'", "''")
    with duck.write_connection() as conn:
        conn.execute(
            f"""COPY (select stock_code, report_date, {COLUMN}
                       from balance_sheet where {COLUMN} is not null)
                TO '{backup_path}' (FORMAT PARQUET)"""
        )
    print(f"[BACKUP] {backup_path}")

    if any_write_lock_active(paths.duckdb_path):
        print("写前再次检测到写锁，中止。", file=sys.stderr)
        raise SystemExit(3)

    started = time.monotonic()
    with duck.write_connection() as conn:
        before = conn.execute(f"select count({COLUMN}) from balance_sheet").fetchone()[0]
        conn.execute(f"update balance_sheet set {COLUMN} = null where {COLUMN} is not null")
        after = conn.execute(f"select count({COLUMN}) from balance_sheet").fetchone()[0]
    print(f"[OK] {COLUMN}: {before} -> {after} 行非空，用时 {time.monotonic() - started:.1f}s")
    print(f"[EVIDENCE] {datetime.now(UTC).isoformat()} backup={backup_path}")


if __name__ == "__main__":
    main()
