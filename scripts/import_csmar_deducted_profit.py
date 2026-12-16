"""CSMAR C17 FI_T2 → income_statement.deducted_net_profit 回填（Phase B1, 2026-09-17）

背景（核验证据 .planning/2026-09-17-datapackage-research/PHASE_A_VERIFICATION_REPORT.md）
--------------------------------------------------------------------------------
2026-09-17 对 CSMAR C17 外来数据包的逐行交叉核验发现：

- income_statement.deducted_net_profit 在 2007-01-01 ~ 2025-03-31 区间
  352,702 行中【非空 0 行】（0.00%）；
- 根因是两条路径互相让位：
    1) scripts/import_csmar.py 在导入利润表时显式 `insert_df["deducted_net_profit"] = None`；
    2) scripts/fetch_deducted_profit.py 设 CSMAR_CUTOFF="2025-03-31" 并
       `if rd <= CSMAR_CUTOFF: continue`（假设 CSMAR 已覆盖，但实际从未导入）。
- 后果：indicator_snapshot.deducted_profit_yoy / _cagr3 / _cagr5 全表 5,542 行
  均为 NULL，而这三个字段已注册进 DSL 字段表（dsl/ast_nodes.py）、
  筛选引擎（screening/engine.py）、单位元数据（screening/field_units.py）、
  个股详情页与 CLI 导出清单 —— 用户可选中但永远筛不出结果。

CSMAR 侧可用数据：FI_T2（披露财务指标）F020102「归属于上市公司股东的扣除非
经常性损益的净利润」，243,202 行，2007-03-31 ~ 2025-03-31，说明书原文：
「该数据直接来源于上市公司年报的财务摘要」→ 属官方披露值，非二次计算值。
按 (stock_code, report_date) 精确匹配可得 242,548 行。

安全设计（沿用项目维护脚本规范）
--------------------------------
1. 只回填 `deducted_net_profit IS NULL` 的行，绝不覆盖任何已有值；
2. 写库前检查更新锁（any_write_lock_active），有则拒绝；
3. 默认 dry-run，写库需显式 --yes；
4. 写前自动 parquet 备份 income_statement + source_audit；
5. 全程持有 exclusive_update 单写者锁；
6. 写入 source_audit lineage（source='csmar', confidence='strict'），
   并登记一条 fetch_batch，保证「每格数据有出生证明」；
7. 大批量 lineage 走 pandas register + 单条 INSERT SELECT
   （避免 DuckDB 1.5.5 executemany date 参数 ~450KB/行 的事务内存堆积，见 reports/110 D19）。

用法
----
    python scripts/import_csmar_deducted_profit.py            # dry-run，只统计
    python scripts/import_csmar_deducted_profit.py --yes      # 备份后写库
    python scripts/import_csmar_deducted_profit.py --source DIR --yes

写库后需另行重算派生指标：
    vd data compute_indicators     # 重建 indicator_snapshot（含 3 个扣非派生字段）
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import sys
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import pandas as pd  # noqa: E402

from app.core.storage.cold_archive_guard import guard_writable_or_exit  # noqa: E402
from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402
from app.core.storage.path_policy import (  # noqa: E402
    PathIsolationError,
    VdEnv,
    require_formal_maintenance_paths,
)
from app.core.storage.update_lock import (  # noqa: E402
    UpdateLockError,
    any_write_lock_active,
    exclusive_update,
)
from scripts._maintenance_safety import (  # noqa: E402
    ArtifactOutputError,
    StagedArtifact,
    discard_staged_artifact,
    publish_staged_artifact,
    reserve_backup_cohort,
    resolve_artifact_destination,
    resolve_backup_destination,
    resolve_backup_root,
    select_artifact_destination,
    stage_artifact_json,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%H:%M:%S")
logger = logging.getLogger(__name__)

DEFAULT_SOURCE = (
    PROJECT_ROOT / "额外资料" / "C17 a股上市公司财务数据合集（90-25年）" / "原始数据（dta格式）" / "披露财务指标"
)
DTA_NAME = "FI_T2.dta"
SOURCE_NAME = "csmar"
API_VERSION = "csmar-c17-fi_t2"
ADAPTER_VERSION = "csmar-c17-fi_t2/1"
CONFIDENCE = "strict"
FIELD = "deducted_net_profit"
CSMAR_FIELD = "F020102"
FORMULA_NOTE = "直接来源于上市公司年报的财务摘要（CSMAR C17 / FI_T2.F020102）"
WINDOW_START = "2007-01-01"
WINDOW_END = "2025-03-31"
EVIDENCE_RELATIVE_DIR = Path(".planning") / "2026-09-17-datapackage-research" / "evidence"
EVIDENCE_FILENAME_PREFIX = "b1_deducted_profit_import_"
EXIT_EVIDENCE_OUTPUT_ERROR = 4

# main() 为一次待执行写库准备证据上下文；_apply() 在同一条真实事务里、
# COMMIT 之前调用 select/stage（提交前失败会回滚目标行）。用 ContextVar 是为了
# 保留既有 `_apply(duck, plan, backup_dir)` 调用契约/静态 mutation 锚点，同时
# 让并发/嵌套 invocation 各自持有自己的 source/batch/staged/evidence_path，
# 互不覆盖（task-242）。进程级单写者锁只保护同一个 DB，不等于全进程 mutex。
_EVIDENCE_CONTEXT: ContextVar[dict[str, Any] | None] = ContextVar(
    "csmar_deducted_evidence_context", default=None,
)

# CSMAR FI_T2 配套字段（本次只回填 F020102 到主链，其余记录到 raw_data 供后续 Phase B 使用）
COMPANION = {
    "F020101": "non_recurring_gain_loss",
    "F020103": "weighted_roe",
    "F020104": "weighted_roe_deducted",
    "F020105": "basic_eps_deducted",
    "F020106": "ocf_per_share",
    "F020107": "bps_parent",
    "F020108": "basic_eps",
    "F020109": "diluted_eps",
}


def _load_fi_t2(source_dir: Path) -> pd.DataFrame:
    dta = source_dir / DTA_NAME
    if not dta.exists():
        raise FileNotFoundError(f"找不到 CSMAR 源文件: {dta}")
    df = pd.read_stata(dta, columns=["Stkcd", "Accper", CSMAR_FIELD, *COMPANION], convert_categoricals=False)
    df["stock_code"] = (
        df["Stkcd"].astype(str).str.strip().str.replace(r"\.0$", "", regex=True).str.zfill(6)
    )
    df["report_date"] = pd.to_datetime(df["Accper"], errors="coerce").dt.date
    df = df.dropna(subset=["report_date", CSMAR_FIELD])
    df = df.drop_duplicates(subset=["stock_code", "report_date"], keep="last")
    logger.info("CSMAR %s: %d 行有效, %d 只股票, %s ~ %s",
                DTA_NAME, len(df), df["stock_code"].nunique(),
                df["report_date"].min(), df["report_date"].max())
    return df


def _collect_targets(duck: DuckDBStore) -> pd.DataFrame:
    with duck.read_connection() as conn:
        return conn.execute(
            f"""SELECT stock_code, report_date
                FROM income_statement
                WHERE report_date BETWEEN DATE '{WINDOW_START}' AND DATE '{WINDOW_END}'
                  AND deducted_net_profit IS NULL"""
        ).df()


def _build_plan(csmar: pd.DataFrame, targets: pd.DataFrame) -> pd.DataFrame:
    t = targets.copy()
    t["report_date"] = pd.to_datetime(t["report_date"]).dt.date
    plan = t.merge(
        csmar[["stock_code", "report_date", CSMAR_FIELD]].rename(columns={CSMAR_FIELD: "value"}),
        on=["stock_code", "report_date"], how="inner",
    )
    plan = plan.dropna(subset=["value"])
    logger.info("可回填 %d 行（目标空值行 %d，CSMAR 有效行 %d，匹配率 %.1f%%）",
                len(plan), len(targets), len(csmar), len(plan) / max(len(targets), 1) * 100)
    return plan


def _backup(duck: DuckDBStore, tag: str) -> Path:
    root = PROJECT_ROOT / ".planning"
    out = reserve_backup_cohort(
        root,
        env=VdEnv.FORMAL,
        run_root=None,
        project_root=PROJECT_ROOT,
        stem=f"maintenance-backup-{tag}-{datetime.now():%Y%m%d_%H%M%S}",
    )
    with duck.write_connection() as conn:
        for table in ("income_statement", "source_audit", "fetch_batch"):
            target = resolve_backup_destination(
                out / f"{table}.parquet",
                env=VdEnv.FORMAL,
                run_root=None,
                project_root=PROJECT_ROOT,
            )
            target_sql = str(target).replace("'", "''")
            conn.execute(f"COPY {table} TO '{target_sql}' (FORMAT PARQUET)")
    logger.info("[BACKUP] 受影响表已备份到 %s", out)
    return out


def _evidence_directory() -> Path:
    """Historical evidence directory contract (callers/tests glob this path)."""
    return PROJECT_ROOT / EVIDENCE_RELATIVE_DIR


def _discard_context_staged(context: dict[str, Any] | None) -> None:
    if context is None:
        return
    staged = context.get("staged")
    if staged is not None:
        discard_staged_artifact(staged)
        context["staged"] = None


def _build_evidence_payload(
    *,
    context: dict[str, Any],
    evidence_path: Path,
    backup_dir: Path,
    batch_id: str,
    planned_rows: int,
    applied_rows: int,
    rows_written: int,
    lineage_rows: int,
    before_nonnull: int,
    after_nonnull: int,
) -> dict[str, Any]:
    target_rows = int(context["target_rows"])
    gaps: list[str] = []
    if target_rows != planned_rows:
        gaps.append(
            f"missing_source_candidate(target_rows={target_rows}!=candidate_rows={planned_rows})"
        )
    if applied_rows != planned_rows:
        gaps.append(
            f"unparsable_or_stale_source_value(applied_rows={applied_rows}!=candidate_rows={planned_rows})"
        )
    if rows_written != planned_rows:
        gaps.append(
            f"write_count_difference(rows_written={rows_written}!=candidate_rows={planned_rows})"
        )
    if not gaps:
        status = "completed"
        reason = (
            f"writer committed {rows_written}/{planned_rows} planned candidate rows in one "
            "DuckDB transaction under exclusive_update after the three-table parquet backup; "
            "every NULL target row had a real source candidate and was actually backfilled; "
            "written = lock-time before/after non-null counts"
        )
    else:
        status = "partial_publication"
        reason = (
            f"writer committed {rows_written}/{planned_rows} planned candidate rows in one "
            f"DuckDB transaction; applied_rows={applied_rows}; coverage gaps: "
            + "; ".join(gaps)
            + " — planned/actual separated, not reported as full completion"
        )
    return {
        "task": "Phase B1 CSMAR FI_T2 → income_statement.deducted_net_profit 回填",
        "status": status,
        "reason": reason,
        "executed_at": context["executed_at"],
        "source_file": context["source_file"],
        "source_rows": int(context["source_rows"]),
        "target_rows": int(context["target_rows"]),
        "candidate_rows": planned_rows,
        "applied_rows": applied_rows,
        "unmatched_target_rows": int(context["target_rows"]) - planned_rows,
        "backup_dir": str(backup_dir),
        "batch_id": batch_id,
        "rows_written": rows_written,
        "written": rows_written,
        "planned": planned_rows,
        "lineage_rows": lineage_rows,
        "before_nonnull": before_nonnull,
        "after_nonnull": after_nonnull,
        "data_committed": True,
        "evidence_written": True,
        "evidence_path": str(evidence_path),
    }


def _expected_published_payload(context: dict[str, Any], duck: DuckDBStore) -> dict[str, Any]:
    """Rebuild the whole expected evidence dict from committed DB facts.

    Every DB-derived field is re-read from the actual connection after COMMIT
    (source_audit rows for this fetch_batch_id, fetch_batch stats, current
    non-null counts and the rows really backfilled from this batch).  Facts that
    only exist in the run context (planned/target/source counts, executed_at,
    backup dir, evidence path) are the fallback source.  The caller compares the
    complete published dict against this dict — keys and values.
    """
    batch_id = context["batch_id"]
    with duck.read_connection() as conn:
        lineage_rows = conn.execute(
            """SELECT stock_code, field_name, CAST(report_date AS VARCHAR),
                      CAST(value AS DOUBLE), source, fetch_batch_id, raw_response_hash,
                      confidence, api_version, CAST(data_version AS VARCHAR), formula
                 FROM source_audit WHERE fetch_batch_id = ?
                 ORDER BY stock_code, report_date""",
            [batch_id],
        ).fetchall()
        batch_rows = conn.execute(
            "SELECT row_count FROM fetch_batch WHERE batch_id = ?", [batch_id]
        ).fetchall()
        after_nonnull = conn.execute(
            f"SELECT COUNT(deducted_net_profit) FROM income_statement "
            f"WHERE report_date BETWEEN DATE '{WINDOW_START}' AND DATE '{WINDOW_END}'"
        ).fetchone()[0]
        written = conn.execute(
            f"""SELECT COUNT(*) FROM income_statement AS t
                  JOIN source_audit AS a
                    ON a.fetch_batch_id = ? AND a.stock_code = t.stock_code
                   AND a.report_date = t.report_date AND a.field_name = ?
                 WHERE t.report_date BETWEEN DATE '{WINDOW_START}' AND DATE '{WINDOW_END}'
                   AND t.deducted_net_profit = a.value""",
            [batch_id, FIELD],
        ).fetchone()[0]
    if len(batch_rows) != 1:
        raise ArtifactOutputError(
            f"fetch_batch 中本批次行数异常（应为 1）: batch_id={batch_id} rows={len(batch_rows)}"
        )
    expected_lineage = context.get("expected_lineage")
    if expected_lineage is not None:
        actual = sorted(tuple(row) for row in lineage_rows)
        wanted = sorted(tuple(row) for row in expected_lineage)
        if actual != wanted:
            raise ArtifactOutputError(
                "source_audit 中本批次 lineage 内容与写入前记录不一致"
            )
    return _build_evidence_payload(
        context=context,
        evidence_path=context["path"],
        backup_dir=context["backup_dir"],
        batch_id=batch_id,
        planned_rows=int(context["planned_rows"]),
        applied_rows=int(batch_rows[0][0]),
        rows_written=int(written),
        lineage_rows=int(len(lineage_rows)),
        before_nonnull=int(after_nonnull - written),
        after_nonnull=int(after_nonnull),
    )


def _publish_evidence(context: dict[str, Any], duck: DuckDBStore) -> Path:
    """Publish the pre-commit staged JSON after DB commit, then read it back.

    The staged bytes were fsynced before COMMIT.  Publishing is a separate
    filesystem step: if it fails after the DB commit, the caller reports
    ``data_committed=True`` / ``evidence_written=False`` and exits non-zero;
    it never claims rollback or completion.  Readback verifies the published
    bytes against the ownership descriptor recorded at stage time (never by
    re-reading a possibly tampered staged payload) and compares the **entire**
    published dict against the dict rebuilt from committed DB facts.
    """
    staged = context.get("staged")
    evidence_path = context.get("path")
    if staged is None or evidence_path is None:
        raise ArtifactOutputError("没有可发布的证据 JSON 暂存文件")
    if not isinstance(staged, StagedArtifact):
        raise ArtifactOutputError("证据暂存句柄不是本次 stage 的所有权描述")
    published = publish_staged_artifact(
        staged,
        evidence_path,
        env=context["env"],
        run_root=context["run_root"],
        project_root=context["project_root"],
        overwrite=False,
    )
    context["staged_owner"] = staged
    context["staged"] = None
    context["published"] = published
    try:
        actual_bytes = published.read_bytes()
    except OSError as error:
        raise ArtifactOutputError(f"读取已发布证据文件失败: {error}") from error
    if (
        len(actual_bytes) != staged.size
        or hashlib.sha256(actual_bytes).hexdigest() != staged.sha256
    ):
        raise ArtifactOutputError("已发布证据文件字节与提交前暂存内容不一致")
    try:
        parsed = json.loads(actual_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as error:
        raise ArtifactOutputError(f"已发布证据 JSON 不可解析: {error}") from error
    if not isinstance(parsed, dict):
        raise ArtifactOutputError("已发布证据 JSON 顶层不是对象")
    expected = copy.deepcopy(_expected_published_payload(context, duck))
    if parsed != expected:
        differing = sorted(
            key for key in set(parsed) | set(expected) if parsed.get(key) != expected.get(key)
        )
        raise ArtifactOutputError(
            f"已发布证据与提交后真实数据库事实不一致: {differing or '键集合不同'}"
        )
    context["evidence_written"] = True
    return published


def _cleanup_evidence_output(context: dict[str, Any] | None, *, remove_published: bool) -> None:
    if context is None:
        return
    _discard_context_staged(context)
    published = context.get("published")
    owner = context.get("staged_owner")
    if remove_published and isinstance(published, Path) and isinstance(owner, StagedArtifact):
        try:
            if published.is_file() and not published.is_symlink():
                data = published.read_bytes()
                if (
                    len(data) == owner.size
                    and hashlib.sha256(data).hexdigest() == owner.sha256
                ):
                    published.unlink(missing_ok=True)
        except OSError:
            pass
    context["published"] = None


def _apply(duck: DuckDBStore, plan: pd.DataFrame, backup_dir: Path) -> dict:
    """Write the planned update + batch + lineage in one real transaction.

    Uses ``DuckDBStore.transaction()`` (explicit BEGIN/COMMIT/ROLLBACK) so a
    failure in fetch_batch or source_audit rolls back the preceding UPDATE too.
    The caller (main) owns the single exclusive_update(paths.duckdb_path) scope
    that also covers _backup; this helper must not acquire a nested update lock.

    When main() has prepared the evidence context, the JSON report is staged
    (validated artifact leaf, complete bytes + fsync) inside this transaction
    before COMMIT: a staging failure rolls the target rows back.  The staged
    file is only published by main() after COMMIT succeeds; the DB commit and
    the filesystem publish are separate, explicitly reported consequences.
    """
    batch_id = uuid.uuid4().hex
    fetch_time = datetime.now(UTC).replace(tzinfo=None)
    stage = f"_stage_csmar_deducted_{uuid.uuid4().hex[:8]}"
    lineage_view = f"_lineage_csmar_deducted_{uuid.uuid4().hex[:8]}"

    frame = plan.copy()
    frame["report_date"] = pd.to_datetime(frame["report_date"])
    frame["value"] = pd.to_numeric(frame["value"], errors="coerce")
    frame = frame.dropna(subset=["value"])

    context = _EVIDENCE_CONTEXT.get()
    evidence_path: Path | None = None
    if context is not None:
        context["batch_id"] = batch_id
        try:
            evidence_path = select_artifact_destination(
                context["evidence_dir"],
                context["evidence_stem"],
                suffix=".json",
                env=context["env"],
                run_root=context["run_root"],
                project_root=context["project_root"],
            )
        except PathIsolationError as error:
            raise ArtifactOutputError(f"证据输出路径校验失败: {error}") from error
        context["path"] = evidence_path

    try:
        with duck.transaction() as conn:
            conn.register(stage, frame)
            try:
                before = conn.execute(
                    f"SELECT COUNT(deducted_net_profit) FROM income_statement "
                    f"WHERE report_date BETWEEN DATE '{WINDOW_START}' AND DATE '{WINDOW_END}'"
                ).fetchone()[0]
                conn.execute(
                    f"""UPDATE income_statement AS t
                        SET deducted_net_profit = s.value
                        FROM {stage} AS s
                        WHERE t.stock_code = s.stock_code
                          AND t.report_date = CAST(s.report_date AS DATE)
                          AND t.deducted_net_profit IS NULL"""
                )
                after = conn.execute(
                    f"SELECT COUNT(deducted_net_profit) FROM income_statement "
                    f"WHERE report_date BETWEEN DATE '{WINDOW_START}' AND DATE '{WINDOW_END}'"
                ).fetchone()[0]

                # 登记采集批次
                conn.execute(
                    """INSERT INTO fetch_batch
                       (batch_id, data_type, source, adapter_version, fetch_time,
                        raw_response_hash, row_count, report_date_range, confidence)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    [batch_id, "income_statement", SOURCE_NAME, ADAPTER_VERSION, fetch_time,
                     hashlib.sha256(f"{SOURCE_NAME}:{DTA_NAME}:{batch_id}".encode()).hexdigest()[:32],
                     len(frame), f"{WINDOW_START}~{WINDOW_END}", CONFIDENCE],
                )

                # lineage（pandas 向量化写入，避免 D19 executemany 内存病理）
                lin = pd.DataFrame({
                    "stock_code": frame["stock_code"].astype(str),
                    "field_name": FIELD,
                    "report_date": frame["report_date"],
                    "value": frame["value"].astype(float),
                    "source": SOURCE_NAME,
                    "fetch_batch_id": batch_id,
                    "fetch_time": fetch_time,
                    "raw_response_hash": [
                        hashlib.sha256(f"{SOURCE_NAME}|{DTA_NAME}|{c}|{d}".encode()).hexdigest()[:32]
                        for c, d in zip(
                            frame["stock_code"],
                            frame["report_date"].dt.strftime("%Y-%m-%d"),
                            strict=True,
                        )
                    ],
                    "confidence": CONFIDENCE,
                    "reason_code": None,
                    "api_version": API_VERSION,
                    "effective_date": frame["report_date"],
                    "data_version": 1,
                    "formula": FORMULA_NOTE,
                })
                conn.register(lineage_view, lin)
                try:
                    conn.execute(
                        f"""INSERT INTO source_audit
                            (stock_code, field_name, report_date, value, source, fetch_batch_id,
                             fetch_time, raw_response_hash, confidence, reason_code, api_version,
                             effective_date, data_version, formula)
                            SELECT stock_code, field_name, CAST(report_date AS DATE), value, source,
                                   fetch_batch_id, fetch_time, raw_response_hash, confidence,
                                   reason_code, api_version, CAST(effective_date AS DATE),
                                   data_version, formula
                            FROM {lineage_view}"""
                    )
                finally:
                    conn.unregister(lineage_view)
            finally:
                conn.unregister(stage)

            if context is not None and evidence_path is not None:
                rows_written = int(after - before)
                payload = _build_evidence_payload(
                    context=context,
                    evidence_path=evidence_path,
                    backup_dir=backup_dir,
                    batch_id=batch_id,
                    planned_rows=int(len(plan)),
                    applied_rows=int(len(frame)),
                    rows_written=rows_written,
                    lineage_rows=int(len(lin)),
                    before_nonnull=int(before),
                    after_nonnull=int(after),
                )
                # 提交前把 report 完整 bytes 落到 staged 兄弟文件；失败即异常 ->
                # transaction context 回滚 UPDATE/fetch_batch/source_audit。
                staged = stage_artifact_json(
                    evidence_path,
                    payload,
                    env=context["env"],
                    run_root=context["run_root"],
                    project_root=context["project_root"],
                )
                context["staged"] = staged
                context["payload"] = payload
                context["planned_rows"] = int(len(plan))
                context["backup_dir"] = backup_dir
                context["expected_lineage"] = [
                    (
                        str(code),
                        FIELD,
                        report_date.strftime("%Y-%m-%d"),
                        float(value),
                        SOURCE_NAME,
                        batch_id,
                        raw_hash,
                        CONFIDENCE,
                        API_VERSION,
                        "1",
                        FORMULA_NOTE,
                    )
                    for code, report_date, value, raw_hash in zip(
                        frame["stock_code"],
                        frame["report_date"],
                        frame["value"],
                        lin["raw_response_hash"],
                        strict=True,
                    )
                ]
                context["status"] = payload["status"]
                context["rows_written"] = rows_written
    except BaseException:
        _discard_context_staged(context)
        raise

    return {"batch_id": batch_id, "rows_written": int(after - before),
            "lineage_rows": int(len(lin)), "before_nonnull": int(before), "after_nonnull": int(after)}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="CSMAR FI_T2 → income_statement.deducted_net_profit 回填")
    ap.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="CSMAR FI_T2.dta 所在目录")
    ap.add_argument("--yes", action="store_true", default=False, help="确认写库（默认 dry-run）")
    args = ap.parse_args(argv)

    try:
        paths = require_formal_maintenance_paths()
    except PathIsolationError as error:
        ap.error(str(error))

    if any_write_lock_active(paths.duckdb_path):
        logger.error("检测到自动更新写锁正在生效，拒绝并发写入。请等待更新结束后重试。")
        raise SystemExit(3)

    duck = DuckDBStore(paths=paths)
    csmar = _load_fi_t2(args.source)
    targets = _collect_targets(duck)
    plan = _build_plan(csmar, targets)

    if not args.yes:
        logger.info("[DRY RUN] 未写库。抽样 5 行：")
        logger.info("\n%s", plan.head(5).to_string(index=False))
        logger.info("确认后加 --yes 执行")
        return 0

    if plan.empty:
        logger.info("没有可回填的行，退出。")
        return 0

    # 固定快照根仍是 <project>/.planning；写前（拿锁/COPY 之前）校验锚点，
    # 非法根有界返回 2，不建目录、不写库。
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
        return 2

    # 证据 JSON 是脚本自主生成的 artifact（不是操作者显式 json-out）：先在
    # 同一可信锚点/父链/正式 data 根事实下做纯路径校验；链接逃逸在锁/COPY/
    # 目标 SQL 前返回 2，resolver 不创建任何目录或文件。实际唯一 leaf 在锁内、
    # 目标事务提交前确定；历史同名证据不会被覆盖。
    evidence_dir = _evidence_directory()
    evidence_stem = f"{EVIDENCE_FILENAME_PREFIX}{datetime.now():%Y%m%d_%H%M%S}"
    try:
        resolve_artifact_destination(
            evidence_dir / f"{evidence_stem}.json",
            env=paths.env,
            run_root=paths.run_root,
            project_root=PROJECT_ROOT,
            allow_existing_file=True,
        )
    except PathIsolationError as error:
        logger.error("[ERROR] 证据输出路径校验失败: %s", error)
        return 2

    guard_writable_or_exit(
        duck, ("income_statement", "source_audit", "fetch_batch"), logger=logger
    )
    context: dict[str, Any] = {
        "evidence_dir": evidence_dir,
        "evidence_stem": evidence_stem,
        "executed_at": datetime.now(UTC).isoformat(),
        "source_file": str(args.source / DTA_NAME),
        "source_rows": int(len(csmar)),
        "target_rows": int(len(targets)),
        "env": paths.env,
        "run_root": paths.run_root,
        "project_root": PROJECT_ROOT,
    }
    token = _EVIDENCE_CONTEXT.set(context)
    # Backup and write are one coordinated phase under the single writer lock.
    try:
        with exclusive_update(paths.duckdb_path):
            backup_dir = _backup(duck, "csmar-deducted-profit")
            result = _apply(duck, plan, backup_dir)
            try:
                evidence_path = _publish_evidence(context, duck)
            except Exception as error:  # noqa: BLE001 - after COMMIT never report rollback/completed
                _cleanup_evidence_output(context, remove_published=True)
                logger.error(
                    "[EVIDENCE] 数据库已提交但证据 JSON 未能发布/验证: "
                    "state=data_committed data_committed=True evidence_written=False "
                    "rolled_back=False batch_id=%s rows_written=%s planned_evidence=%s error=%s",
                    context.get("batch_id"),
                    context.get("rows_written"),
                    context.get("path"),
                    error,
                )
                return EXIT_EVIDENCE_OUTPUT_ERROR
        logger.info("证据 JSON: %s", evidence_path)
        status = context.get("status", "completed")
        if status == "completed":
            logger.info("写库完成: %s", result)
            logger.info("下一步: vd data compute_indicators  (重算 indicator_snapshot 的 3 个扣非派生字段)")
            return 0
        logger.error(
            "[EVIDENCE] 数据库已提交但仅部分发布: status=%s rows_written=%s candidate_rows=%s "
            "evidence_written=True evidence=%s；未宣称完整完成",
            status,
            context.get("rows_written"),
            context.get("payload", {}).get("candidate_rows"),
            evidence_path,
        )
        return 1
    except ArtifactOutputError as error:
        # Staging/selection failed inside _apply before COMMIT: transaction
        # rolled back; any already-created backup cohort stays a snapshot.
        _cleanup_evidence_output(context, remove_published=False)
        logger.error(
            "[EVIDENCE] 证据 JSON 写入失败，数据库事务已回滚: "
            "state=rolled_back data_committed=False evidence_written=False "
            "rolled_back=True batch_id=%s rows_written=0 planned_evidence=%s error=%s",
            context.get("batch_id"),
            context.get("path"),
            error,
        )
        return EXIT_EVIDENCE_OUTPUT_ERROR
    except PathIsolationError as error:
        _cleanup_evidence_output(context, remove_published=False)
        logger.error("[ERROR] 备份目录校验/分配失败: %s", error)
        return 2
    except UpdateLockError as error:
        _cleanup_evidence_output(context, remove_published=False)
        logger.error("检测到其他写者持锁，拒绝并发写入: %s", error)
        raise SystemExit(3) from None
    finally:
        _EVIDENCE_CONTEXT.reset(token)


if __name__ == "__main__":
    raise SystemExit(main())
