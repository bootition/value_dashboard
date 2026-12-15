"""一次性修复：保险股「保险合同负债」被写进 `balance_sheet.contract_liabilities`
（2026-11-16，reports/131 §9.2 P0-6）。

事故
----
601318 中国平安 / 601319 中国人保 / 601336 新华保险 / 601601 中国太保 /
601628 中国人寿 五只保险股，FY2022–FY2025 共 19 个**年报**行
（含季报共 74 行）在 `balance_sheet.contract_liabilities` 里有值，
却占**全市场合同负债合计的 42%–68%**（2026-11-16 复核已达 50%–78%）。

根因：上游金融专用科目「保险合同负债」被按名称/序号匹配到了通用科目
`contract_liabilities`。出现年份恰是新保险合同准则 CAS25 的实施年
（A+H 险企 FY2022、其余 FY2023）—— 只有实施新准则的公司才有这一行，可反证。
旁证（2026-11-16 实测）：东财 F10 保险模板（companyType=2）**整张资产负债表
没有任何字段**等于这些值，而同期 `TOTAL_LIABILITIES` 与库内逐值相等
（601628 FY2024：6,248,298,000,000）—— 说明报表本身是同一份，
只是「保险合同负债」这个 CAS25 新科目在东财模板里没有位置。

判据（自证，四层全部满足才动）
------------------------------
1. `stock_meta.sw_level2 = '保险Ⅱ'`         —— 行业自证，非保险股一行不碰；
2. `contract_liabilities IS NOT NULL`       —— 只处理有值的行；
3. `report_date >= '2022-12-31'`            —— CAS25 起算年，早于该年的是旧准则口径；
4. `contract_liabilities / total_liabilities >= 0.25` —— 量级自证：
   保险合同负债是险企最大的负债科目（实测五只 0.43–0.95），
   而真实「合同负债/预收保费」不可能占到负债的四分之一
   （601319 2011–2013 年的真实合同负债比值只有 0.06–0.09，因此被此条排除）。

判据 4 单独用时对非保险股不成立（有 14,359 行 ≥0.25），所以必须与判据 1 合用；
两条合起来在 2026-11-16 正式库上正好命中 74 行、且**零**非保险行。

⚠️ 2026-11-17 更正（reports/135 第 5 项）：本脚本当时打印的
`scope_breach_rows=0` **不能**当作"零误伤"的证据 —— 那条查询把
`sw_level2 <> '保险Ⅱ'` 与 `sw_level2 = '保险Ⅱ'` 同时写进 WHERE，恒为假。
现已改成真正能检出"非保险股被误改"的反事实探针（去掉矛盾行后正式库 8,546 行）。
真正证明零误伤的是逐行对比（74 行全部来自 5 只险企），不是那条 SQL。

写入路径的根治
--------------
本脚本只处理**存量**。写入路径的守卫（下一期不再复发）在
`app/core/financial_guards.py`，已接入 `init._upsert_financial_row` 与
`update._write_sina_financial_table`；被清掉的金额由
`scripts/backfill_insurance_contract_liability.py` 回填到
`financial_sector_items.insurance_contract_liability`。

用法
----
    python scripts/repair_insurance_contract_liability.py            # dry-run（默认）
    python scripts/repair_insurance_contract_liability.py --sql      # 只打印 SQL
    python scripts/repair_insurance_contract_liability.py --yes      # 备份 + 写锁 + 写库
    python scripts/repair_insurance_contract_liability.py --yes --codes 601318,601628

写库前自动 `COPY balance_sheet TO …parquet` 备份到 `.planning/`，并持有单写者锁；
写路径只接受 `backup=True` 且 `lock_path` 与 `duck.db_path` 相同的调用：在
`exclusive_update(lock_path)` 内先做 `balance_sheet` 备份，再用一次真实
`duck.transaction()` 执行清理；事务内按同一谓词做 before/after 计数，若仍有
选中行则抛 `TargetPostconditionError` 触发回滚。`backup=False` / `lock_path=None`
只允许 dry-run，真实写入会显式拒绝（不再有 no-lock/no-backup fallback）。

清理 SQL（与脚本内 `SELECT_REPAIR_SQL` 逐字一致）
-------------------------------------------------
    SELECT b.stock_code, b.report_date, b.contract_liabilities, b.total_liabilities
    FROM balance_sheet b
    JOIN stock_meta m ON m.stock_code = b.stock_code
    WHERE m.sw_level2 = '保险Ⅱ'
      AND b.contract_liabilities IS NOT NULL
      AND b.report_date >= DATE '2022-12-31'
      AND b.total_liabilities IS NOT NULL AND b.total_liabilities > 0
      AND b.contract_liabilities / b.total_liabilities >= 0.25;

    UPDATE balance_sheet AS b
       SET contract_liabilities = NULL
      FROM stock_meta m
     WHERE m.stock_code = b.stock_code
       AND m.sw_level2 = '保险Ⅱ'
       AND b.contract_liabilities IS NOT NULL
       AND b.report_date >= DATE '2022-12-31'
       AND b.total_liabilities IS NOT NULL AND b.total_liabilities > 0
       AND b.contract_liabilities / b.total_liabilities >= 0.25;
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402
from app.core.storage.path_policy import (  # noqa: E402
    PathIsolationError,
    require_formal_maintenance_paths,
)
from app.core.storage.update_lock import (  # noqa: E402
    UpdateLockError,
    exclusive_update,
)
from app.core.supplement import INSURANCE_SW_LEVEL2  # noqa: E402
from scripts._maintenance_safety import backup_tables, confirm_destructive  # noqa: E402

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S",
)
logger = logging.getLogger(__name__)

#: CAS25 新保险合同准则起算报告期（A+H 险企 2022 年报起，其余 2023 年报起）
CAS25_START = "2022-12-31"
#: 保险合同负债 / 负债合计 的最小量级（见模块 docstring 判据 4）
MIN_LIABILITY_SHARE = 0.25
#: 本次事故涉及的 5 只保险股（仅用于 dry-run 时的对照打印，**不是**过滤条件）
AFFECTED_CODES: tuple[str, ...] = ("601318", "601319", "601336", "601601", "601628")

_BASE_PREDICATE = f"""
    m.sw_level2 = '{INSURANCE_SW_LEVEL2}'
    AND b.contract_liabilities IS NOT NULL
    AND b.report_date >= DATE '{CAS25_START}'
    AND b.total_liabilities IS NOT NULL
    AND b.total_liabilities > 0
    AND b.contract_liabilities / b.total_liabilities >= {MIN_LIABILITY_SHARE}
"""

SELECT_REPAIR_SQL = f"""
SELECT b.stock_code               AS stock_code,
       m.name                     AS name,
       b.report_date              AS report_date,
       b.report_type              AS report_type,
       b.contract_liabilities     AS contract_liabilities,
       b.total_liabilities        AS total_liabilities,
       b.contract_liabilities / b.total_liabilities AS liability_share
FROM balance_sheet b
JOIN stock_meta m ON m.stock_code = b.stock_code
WHERE {_BASE_PREDICATE.strip()}
ORDER BY b.stock_code, b.report_date
"""

UPDATE_REPAIR_SQL = f"""
UPDATE balance_sheet AS b
   SET contract_liabilities = NULL
  FROM stock_meta m
 WHERE m.stock_code = b.stock_code
   AND {_BASE_PREDICATE.strip()}
"""


def normalize_codes(codes: list[str] | None) -> list[str]:
    """规范化股票代码；非法输入直接报错（**绝不**把未校验字符串拼进 SQL）。"""
    if not codes:
        return []
    normalized: list[str] = []
    for raw in codes:
        code = str(raw).strip().zfill(6)
        if not code.isdigit() or len(code) != 6:
            raise ValueError(f"非法股票代码: {raw!r}")
        normalized.append(code)
    return sorted(set(normalized))


def build_update_sql(codes: list[str] | None = None) -> str:
    """生成清空 SQL；`codes` 非空时把 UPDATE 也收窄到这些股票。

    ⚠️ 只收窄 SELECT 而不收窄 UPDATE 会把判据命中的**所有**股票都清掉
    （2026-11-16 自测抓到的第一版缺陷：`--codes 601628` 却清了两只）。
    """
    normalized = normalize_codes(codes)
    if not normalized:
        return UPDATE_REPAIR_SQL
    in_list = ", ".join(f"'{code}'" for code in normalized)
    return UPDATE_REPAIR_SQL.rstrip().rstrip(";") + f"\n   AND b.stock_code IN ({in_list})"

#: 行业门槛**承重**证据（反事实探针）：把 UPDATE 的行业判据换成它的补集后，
#: 会命中多少行。这不是"误伤行数"，而是"如果没有行业门槛就会误伤多少行" ——
#: 数字必须 > 0，否则说明行业判据根本不起作用。
#:
#: ⚠️ 2026-11-17 修正（reports/135）：本查询原先把
#: `COALESCE(m.sw_level2,'') <> '保险Ⅱ'` 和 `m.sw_level2 = '保险Ⅱ'` **同时**写在
#: WHERE 里（自相矛盾），恒返回 0；并且脚本把它当成了"零误伤"的证据打印。
#: 去掉矛盾行后正式库实测 8,546 行（非保险股中 `合同负债/负债合计 >= 0.25` 的行数），
#: 证明量级判据单独用时完全不可用，行业判据是唯一的防误伤机制。
SELECT_SCOPE_BREACH_SQL = f"""
SELECT COUNT(*) AS n
FROM balance_sheet b
JOIN stock_meta m ON m.stock_code = b.stock_code
WHERE COALESCE(m.sw_level2, '') <> '{INSURANCE_SW_LEVEL2}'
  AND b.contract_liabilities IS NOT NULL
  AND b.report_date >= DATE '{CAS25_START}'
  AND b.total_liabilities IS NOT NULL
  AND b.total_liabilities > 0
  AND b.contract_liabilities / b.total_liabilities >= {MIN_LIABILITY_SHARE}
"""


def select_repair_rows(
    duck: DuckDBStore, *, codes: list[str] | None = None,
) -> list[dict]:
    """按判据选出应清空的 `balance_sheet` 行（只读）。"""
    wanted = normalize_codes(codes)
    rows = duck.read_query(SELECT_REPAIR_SQL)
    if not wanted:
        return rows
    return [row for row in rows if str(row["stock_code"]) in set(wanted)]


def summarize(rows: list[dict]) -> dict:
    """把待处理行汇总成便于核对/上报的统计。"""
    by_code: dict[str, int] = {}
    annual = 0
    for row in rows:
        code = str(row["stock_code"])
        by_code[code] = by_code.get(code, 0) + 1
        if str(row.get("report_date"))[5:10] == "12-31":
            annual += 1
    total = sum(float(row["contract_liabilities"]) for row in rows)
    return {
        "rows": len(rows),
        "annual_rows": annual,
        "codes": sorted(by_code),
        "by_code": by_code,
        "sum_contract_liabilities": total,
        "first_report_date": str(rows[0]["report_date"])[:10] if rows else None,
        "last_report_date": str(rows[-1]["report_date"])[:10] if rows else None,
    }


def repair(
    duck: DuckDBStore,
    *,
    yes: bool = False,
    codes: list[str] | None = None,
    backup: bool = True,
    lock_path: Path | None = None,
) -> dict:
    """执行（或演练）修复；真写需要 canonical ``balance_sheet`` 备份、与
    ``duck.db_path`` 相同的显式写锁路径和一个真实 ``duck.transaction()``；
    ``backup=False``/``lock_path=None`` 只允许 dry-run，事务内 before/after
    计数仍非零即抛 ``TargetPostconditionError`` 回滚。"""
    resolved_lock: Path | None = None
    if yes:
        # 写契约校验必须先于候选读取与任何锁/备份/写：批准写库却给了
        # backup=False / lock_path=None / 错配路径时，即使当前真零候选也必须
        # 显式拒绝，不能让 no_candidates 伪装成合法终态（task-216 F1）。
        resolved_lock = _require_write_contract(duck, backup=backup, lock_path=lock_path)
    rows = select_repair_rows(duck, codes=codes)
    report: dict = {
        "dry_run": not yes,
        "mode": "dry_run" if not yes else "write",
        "selected": summarize(rows),
        "scope_breach_rows": None,
        "written": 0,
        "backup_dir": None,
        "finished_at": datetime.now(UTC).isoformat(),
    }
    if not rows:
        if yes:
            report["status"] = "no_candidates"
        return report
    if not yes:
        return report
    assert resolved_lock is not None  # yes=True 已在上方通过 _require_write_contract
    lock_path = resolved_lock
    with exclusive_update(lock_path):
        report["lock_path"] = str(lock_path)
        lock_rows = select_repair_rows(duck, codes=codes)
        report["selected"] = summarize(lock_rows)
        if not lock_rows:
            report["status"] = "no_candidates_at_lock"
            report["finished_at"] = datetime.now(UTC).isoformat()
            return report
        report["backup_dir"] = str(backup_tables(duck, ["balance_sheet"], "p06-contract-liab"))
        with duck.transaction() as conn:
            before_rows = _select_repair_rows_on_connection(conn, codes=codes)
            before_count = len(before_rows)
            # UPDATE 与 before/after 计数同在一个真实 transaction 内；SQL 仍由原 builder 生成。
            conn.execute(build_update_sql(codes))
            after_rows = _select_repair_rows_on_connection(conn, codes=codes)
            after_count = len(after_rows)
            if after_count:
                raise TargetPostconditionError(
                    f"postcondition failed: selected rows before={before_count}, "
                    f"after={after_count} (codes={normalize_codes(codes) or 'all'}); "
                    "write transaction rolled back"
                )
            scope_breach = int(conn.execute(SELECT_SCOPE_BREACH_SQL).fetchone()[0])
        report["selected"] = summarize(before_rows)
        report["selected_before"] = before_count
        report["written"] = before_count - after_count
        report["remaining_after"] = after_count
        report["scope_breach_rows"] = scope_breach
        report["transaction_committed"] = True
        report["backup_tables"] = ["balance_sheet"]
        report["status"] = "completed" if before_count else "no_candidates_at_write"
        report["finished_at"] = datetime.now(UTC).isoformat()
    return report


class TargetPostconditionError(RuntimeError):
    """写事务内清理后同谓词仍选中行：必须回滚而不是宣称完成。"""


def _select_repair_rows_on_connection(conn, *, codes: list[str] | None = None) -> list[dict]:
    """在已开启的写事务连接上执行原 ``SELECT_REPAIR_SQL``（同事务 before/after 计数）。"""
    cursor = conn.execute(SELECT_REPAIR_SQL)
    names = [description[0] for description in cursor.description]
    rows = [dict(zip(names, record, strict=True)) for record in cursor.fetchall()]
    wanted = normalize_codes(codes)
    if not wanted:
        return rows
    wanted_set = set(wanted)
    return [row for row in rows if str(row["stock_code"]) in wanted_set]


def _require_write_contract(
    duck: DuckDBStore, *, backup: bool, lock_path: Path | None,
) -> Path:
    """真写必须显式 canonical backup + 与 store 同一已验证 DB 路径的写锁。"""
    if not backup:
        raise ValueError(
            "canonical balance_sheet backup is mandatory for repair writes; "
            "backup=False is only allowed for dry-run"
        )
    if lock_path is None:
        raise ValueError(
            "explicit validated lock_path (same as duck.db_path) is required for "
            "repair writes; lock_path=None is only allowed for dry-run"
        )
    resolved_lock = Path(lock_path).resolve()
    resolved_db = Path(duck.db_path).resolve()
    if resolved_lock != resolved_db:
        raise ValueError(
            f"lock_path {resolved_lock} does not match duck.db_path {resolved_db}; "
            "writer lock and target store must bind the same validated DB path"
        )
    return resolved_lock


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(
        description="修复保险股「保险合同负债」误写入 balance_sheet.contract_liabilities",
    )
    ap.add_argument("--yes", action="store_true", help="确认写库（默认 dry-run）")
    ap.add_argument("--sql", action="store_true", help="只打印清理 SQL 后退出")
    ap.add_argument(
        "--codes", default="",
        help="只处理这些股票代码（逗号分隔；默认按判据全量）",
    )
    args = ap.parse_args(argv)

    if args.sql:
        print("-- 选中行（自证判据）--")
        print(SELECT_REPAIR_SQL.strip().rstrip(";") + ";")
        print()
        print("-- 清空 --")
        print(UPDATE_REPAIR_SQL.strip().rstrip(";") + ";")
        return

    try:
        paths = require_formal_maintenance_paths()
    except PathIsolationError as error:
        ap.error(str(error))

    duck = DuckDBStore(paths=paths)
    codes = [item.strip() for item in args.codes.split(",") if item.strip()] or None
    rows = select_repair_rows(duck, codes=codes)
    summary = summarize(rows)
    logger.info(
        "判据命中 %d 行（年报 %d 行；股票 %d 只；合计 %.4f 亿元；%s ~ %s）",
        summary["rows"], summary["annual_rows"], len(summary["codes"]),
        summary["sum_contract_liabilities"] / 1e8,
        summary["first_report_date"], summary["last_report_date"],
    )
    for row in rows:
        logger.info(
            "  %s %s %s 合同负债=%.4f亿 负债合计=%.4f亿 占比=%.3f",
            row["stock_code"], str(row["report_date"])[:10], row.get("report_type") or "-",
            float(row["contract_liabilities"]) / 1e8,
            float(row["total_liabilities"]) / 1e8,
            float(row["liability_share"]),
        )
    if not rows:
        logger.info("判据未命中任何行（可能已修复过），退出。")
        return
    if not args.yes:
        logger.info("[DRY RUN] 未写库；加 --yes 执行（会先备份 balance_sheet 并加写锁）")
        return
    if not confirm_destructive(args.yes):
        return

    try:
        report = repair(duck, yes=True, codes=codes, lock_path=paths.duckdb_path)
    except UpdateLockError as error:
        logger.error("自动更新正在持锁，稍后重试：%s", error)
        raise SystemExit(3) from error
    except TargetPostconditionError as error:
        logger.error("事务内终检失败，已回滚，未提交任何修改：%s", error)
        raise SystemExit(4) from error

    logger.info("[BACKUP] %s", report["backup_dir"])
    logger.info("已清空 %d 行；复核剩余 %d 行", report["written"], report.get("remaining_after", 0))
    logger.info(
        "行业门槛承重证据：去掉 sw_level2='%s' 后会被同一量级判据命中的非保险股行数 = %s"
        "（必须 > 0；= 0 说明行业判据没在起作用的范围内，见 reports/135 第 5 项）",
        INSURANCE_SW_LEVEL2, report["scope_breach_rows"],
    )
    logger.info(
        "下一步：重跑 `vd data update` 让 indicator_ext 的合同负债相关派生列（若有）随之为 NULL；"
        "保险合同负债的正式归宿需主控给 financial_sector_items 加列 "
        "insurance_contract_liability（reports/131 §9.2 P0-6）。"
    )


if __name__ == "__main__":
    main()
