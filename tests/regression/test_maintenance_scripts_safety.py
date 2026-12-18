"""维护脚本安全门禁回归（J11 / reports/120 §5.6）。

覆盖：
- 主仓 `scripts/**/*.py` 不得出现未守卫的主表 DELETE（WHERE + --yes/dry_run）；
- `patch_deducted_profit.py` 已移入 `scripts/legacy_dangerous/`，原地不存在；
- 隔离目录里的危险脚本若被直接扫描仍会被判违规（证明检查不是摆设）；
- 没有任何模块 import 隔离目录 / 危险函数；
- 合成危险脚本 → 检查器退出 1；合成安全脚本 → 退出 0。
"""

from __future__ import annotations

import ast
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = PROJECT_ROOT / "scripts"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.verify_no_dangerous_maintenance import (  # noqa: E402
    FULL_TABLE_RELOAD_ALLOWLIST,
    MAIN_TABLES,
    scan_directory,
    scan_script,
)

LEGACY_FILE = SCRIPTS_DIR / "legacy_dangerous" / "patch_deducted_profit.py"
LEGACY_README = SCRIPTS_DIR / "legacy_dangerous" / "README.md"


def test_main_scripts_have_no_unguarded_main_table_delete() -> None:
    scripts, findings = scan_directory(SCRIPTS_DIR)

    assert len(scripts) > 10
    assert set(MAIN_TABLES) == {
        "income_statement", "balance_sheet", "cash_flow",
        "price_daily_raw", "price_daily_qfq", "indicator_snapshot",
    }
    violations = [finding for finding in findings if finding.violation]
    assert violations == [], "\n".join(item.describe() for item in violations)
    # 现存的全表重载必须显式登记白名单，不能靠"恰好没触发"蒙混过关。
    allowlisted = {
        f"{finding.path.name}:{finding.table}"
        for finding in findings
        if finding.allowlisted
    }
    assert allowlisted <= FULL_TABLE_RELOAD_ALLOWLIST
    assert "import_csmar.py:dividends" in allowlisted


def test_dangerous_patch_script_is_quarantined_with_warning() -> None:
    assert not (SCRIPTS_DIR / "patch_deducted_profit.py").exists()
    assert LEGACY_FILE.is_file()
    assert LEGACY_README.is_file()

    source = LEGACY_FILE.read_text(encoding="utf-8")
    header = source[:1500]
    assert "危险脚本" in header
    assert "禁止在正式库执行" in header
    assert "fetch_deducted_profit.py" in header
    assert "DELETE FROM income_statement" in source
    # 移动后仍要能定位项目根（parents[2]），不能沿用 scripts/ 时代的 parents[1]。
    assert "Path(__file__).resolve().parents[2]" in source

    readme = LEGACY_README.read_text(encoding="utf-8")
    assert "全量回灌" in readme
    assert "DELETE FROM income_statement" in readme
    assert "fetch_deducted_profit.py" in readme


def test_legacy_dangerous_script_would_be_flagged_if_scanned_directly() -> None:
    findings = scan_script(LEGACY_FILE, root=SCRIPTS_DIR)

    assert findings, "隔离脚本里的主表 DELETE 必须能被扫描到"
    sql_findings = [finding for finding in findings if finding.table != "<entrypoint>"]
    assert all(finding.table == "income_statement" for finding in sql_findings)
    assert all(finding.violation for finding in findings), (
        "import_to_db() 没有 --yes/dry_run 守卫，必须判违规"
    )
    # 但目录级扫描排除 legacy_dangerous/，主仓应保持零违规。
    scripts, main_findings = scan_directory(SCRIPTS_DIR)
    assert LEGACY_FILE not in scripts
    assert all(not finding.violation for finding in main_findings)


def test_no_module_imports_legacy_dangerous_or_patch_function() -> None:
    import_pattern = re.compile(
        r"^\s*(?:from|import)\s+[^\n]*(?:legacy_dangerous|patch_deducted_profit)",
        re.MULTILINE,
    )

    offenders: list[str] = []
    for base in (PROJECT_ROOT / "app", SCRIPTS_DIR, PROJECT_ROOT / "tests"):
        for path in base.rglob("*.py"):
            if "legacy_dangerous" in path.parts:
                continue
            if import_pattern.search(path.read_text(encoding="utf-8")):
                offenders.append(str(path.relative_to(PROJECT_ROOT)))

    assert offenders == [], f"危险脚本不得被 import: {offenders}"


def _write_script(path: Path, body: str) -> None:
    path.write_text(
        'import duckdb\n\n\n' + body,
        encoding="utf-8",
    )


def test_verifier_exits_one_for_synthetic_unguarded_deletes(tmp_path: Path) -> None:
    _write_script(
        tmp_path / "danger.py",
        '''
def wipe_range(conn):
    conn.execute("DELETE FROM income_statement WHERE report_date > '2025-03-31'")


def wipe_all(conn):
    conn.execute("DELETE FROM cash_flow")
''',
    )

    from scripts.verify_no_dangerous_maintenance import main as verifier_main

    assert verifier_main(["--root", str(tmp_path)]) == 1


def test_verifier_exits_zero_for_guarded_and_allowlisted_deletes(tmp_path: Path) -> None:
    _write_script(
        tmp_path / "safe.py",
        '''
def cleanup(conn, dry_run):
    if dry_run:
        return
    conn.execute("DELETE FROM indicator_snapshot WHERE stock_code = ?")
''',
    )
    # 白名单文件 + 显式 dry_run：允许整表重载，不误报。
    _write_script(
        tmp_path / "import_csmar.py",
        '''
from scripts._maintenance_safety import backup_tables


def import_balance_sheet(conn, source_dir, dry_run, store):
    if dry_run:
        return
    backup_tables(store, ["balance_sheet"], tag="test")
    with conn.transaction() as tx:
        tx.execute("DELETE FROM balance_sheet")
''',
    )

    from scripts.verify_no_dangerous_maintenance import main as verifier_main

    assert verifier_main(["--root", str(tmp_path)]) == 0


def test_verifier_ignores_docstring_examples_and_legacy_directory(tmp_path: Path) -> None:
    (tmp_path / "legacy_dangerous").mkdir()
    _write_script(
        tmp_path / "docs_only.py",
        '''
"""历史说明：旧脚本执行 DELETE FROM income_statement WHERE report_date > '2025-03-31'。"""
''',
    )
    _write_script(
        tmp_path / "legacy_dangerous" / "old.py",
        '''
def wipe(conn):
    conn.execute("DELETE FROM balance_sheet")
''',
    )

    from scripts.verify_no_dangerous_maintenance import main as verifier_main

    assert verifier_main(["--root", str(tmp_path)]) == 0


def test_sqlite_dangerous_writes_and_import_calls_are_rejected(tmp_path: Path) -> None:
    """reports/211: a comment or a confirmation argument cannot authorize import."""
    _write_script(
        tmp_path / "danger.py",
        '''
def delete_one(conn):
    conn.execute("DELETE FROM manual_overrides WHERE id = ?")

def select_only(conn):
    conn.execute("SELECT * FROM manual_overrides WHERE id = ?")

def cleanup(conn):
    delete_one(conn)

# --yes dry_run in a comment is not an execution guard.
cleanup(conn)
''',
    )

    violations = [finding for finding in scan_script(tmp_path / "danger.py", root=tmp_path) if finding.violation]

    assert any(finding.table == "manual_overrides" for finding in violations)
    assert sum(finding.module_call for finding in violations) == 1
    assert any("cleanup(conn)" in finding.sql for finding in violations)


def test_verifier_rejects_comment_only_confirmation_end_to_end(tmp_path: Path) -> None:
    _write_script(
        tmp_path / "comment_does_not_authorize.py",
        '''
def wipe(conn):
    # --yes dry_run confirm_destructive --execute
    conn.execute("DELETE FROM manual_overrides")
''',
    )
    verifier = SCRIPTS_DIR / "verify_no_dangerous_maintenance.py"
    completed = subprocess.run(
        [sys.executable, str(verifier), "--root", str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode == 1, completed.stdout + completed.stderr
    assert "manual_overrides" in completed.stdout


def test_verifier_accepts_sqlite_delete_only_behind_explicit_entrypoint(tmp_path: Path) -> None:
    _write_script(
        tmp_path / "safe.py",
        '''
def wipe(conn, *, confirmation):
    if confirmation != "DELETE_PENDING_OVERRIDES":
        raise ValueError("confirmation required")
    conn.execute("DELETE FROM manual_overrides WHERE id = ?")

if __name__ == "__main__":
    wipe(conn, confirmation="DELETE_PENDING_OVERRIDES")
''',
    )

    findings = scan_script(tmp_path / "safe.py", root=tmp_path)

    assert len(findings) == 1
    assert findings[0].table == "manual_overrides"
    assert findings[0].has_where
    assert findings[0].has_guard
    assert not findings[0].violation


def test_covered_sqlite_update_and_drop_also_require_real_guards(tmp_path: Path) -> None:
    _write_script(
        tmp_path / "writes.py",
        '''
def write_metadata(conn):
    # --yes in a comment must not be treated as a guard.
    conn.execute("UPDATE manual_overrides SET status = 'published'")
    conn.execute("DROP TABLE manual_overrides")
''',
    )

    findings = scan_script(tmp_path / "writes.py", root=tmp_path)

    assert len(findings) == 2
    assert all(finding.table == "manual_overrides" for finding in findings)
    assert all(not finding.has_guard and finding.violation for finding in findings)


def test_guard_must_control_delete_not_just_name_docstring_or_sql_comment(tmp_path: Path) -> None:
    for index, body in enumerate([
        'def wipe(conn, execute=False):\n    conn.execute("DELETE FROM manual_overrides WHERE id=?")',
        'def wipe(conn, dry_run=False):\n    # --yes\n    conn.execute("DELETE FROM manual_overrides; -- WHERE id=1")\n    if dry_run:\n        return',
        'def wipe(conn):\n    """--execute"""\n    conn.execute("DELETE FROM manual_overrides")',
    ]):
        _write_script(tmp_path / f"bad_{index}.py", body)
    from scripts.verify_no_dangerous_maintenance import main as verifier_main

    assert verifier_main(["--root", str(tmp_path)]) == 1


def test_main_still_scans_sql_and_reverse_condition_cannot_hide_factory(tmp_path: Path) -> None:
    _write_script(
        tmp_path / "entry.py",
        '''
from app.core.storage.sqlite_store import SQLiteStore as Store
if __name__ != "__main__":
    Store()
if __name__ == "__main__":
    conn.executescript("DELETE FROM manual_overrides")
''',
    )
    from scripts.verify_no_dangerous_maintenance import main as verifier_main

    findings = scan_script(tmp_path / "entry.py", root=tmp_path)
    assert any(finding.table == "manual_overrides" and finding.violation for finding in findings)
    assert any(finding.sql == "Store()" and finding.violation for finding in findings)
    assert verifier_main(["--root", str(tmp_path)]) == 1


def test_nested_main_call_and_executescript_alias_are_not_exempt(tmp_path: Path) -> None:
    _write_script(
        tmp_path / "nested.py",
        '''
def wipe(conn):
    conn.executescript("DELETE FROM manual_overrides; -- WHERE id=1")
def launch(conn):
    wipe(conn)
if __name__ == "__main__":
    launch(conn)
''',
    )
    from scripts.verify_no_dangerous_maintenance import main as verifier_main

    findings = scan_script(tmp_path / "nested.py", root=tmp_path)
    assert any(finding.sql == "launch(conn)" and finding.violation for finding in findings)
    assert verifier_main(["--root", str(tmp_path)]) == 1


def test_safe_conditional_write_and_main_guard_are_retained(tmp_path: Path) -> None:
    _write_script(
        tmp_path / "safe.py",
        '''
def dry_only(conn, dry_run):
    if dry_run:
        return
    from app.core.storage.update_lock import exclusive_update as lock
    with lock(conn.db_path):
        conn.execute("UPDATE manual_overrides SET status='published' WHERE id=?")

if __name__ == "__main__":
    dry_only(conn, dry_run=False)
''',
    )
    from scripts.verify_no_dangerous_maintenance import main as verifier_main

    assert verifier_main(["--root", str(tmp_path)]) == 0


def test_quoted_and_schema_qualified_deletes_execute_and_are_flagged(tmp_path: Path) -> None:
    statements = (
        'DELETE FROM "manual_overrides"',
        "DELETE FROM main.manual_overrides",
        "DELETE FROM [main].[manual_overrides]",
        "DELETE FROM `main`.`manual_overrides`",
    )
    for index, statement in enumerate(statements):
        with sqlite3.connect(":memory:") as connection:
            connection.execute("CREATE TABLE manual_overrides (id INTEGER PRIMARY KEY)")
            connection.execute("INSERT INTO manual_overrides VALUES (1)")
            connection.execute(statement)
            remaining = connection.execute("SELECT COUNT(*) FROM manual_overrides").fetchone()[0]
        assert remaining == 0, f"SQLite must accept this attack fixture: {statement}"
        _write_script(
            tmp_path / f"quoted_{index}.py",
            f"def wipe(conn):\n    conn.execute({statement!r})",
        )

    findings = [
        finding
        for index in range(len(statements))
        for finding in scan_script(tmp_path / f"quoted_{index}.py", root=tmp_path)
    ]

    assert len(findings) == len(statements)
    assert all(finding.table == "manual_overrides" for finding in findings)
    assert all(finding.violation for finding in findings)


def test_sql_parser_ignores_string_examples_and_comments(tmp_path: Path) -> None:
    _write_script(
        tmp_path / "read_only.py",
        '''
def examples(conn):
    conn.execute("SELECT 'DELETE FROM manual_overrides' AS example")
    conn.execute('SELECT "DROP TABLE manual_overrides" AS example')
    conn.execute(
        "SELECT * FROM manual_overrides WHERE id = 1 "
        "/* DELETE FROM watchlist; */ -- UPDATE screening_rules SET id = 2\\n"
    )
# conn.execute("DELETE FROM stock_blacklist")
''',
    )

    assert scan_script(tmp_path / "read_only.py", root=tmp_path) == []


def test_literal_assignment_concatenation_and_unknown_target_fail_closed(
    tmp_path: Path,
) -> None:
    _write_script(
        tmp_path / "dynamic.py",
        '''
_DELETE_PREFIX = "DELETE FROM main."
_DELETE_TABLE = '"manual_overrides"'

def assigned(conn):
    statement = _DELETE_PREFIX + _DELETE_TABLE + " WHERE id = ?"
    conn.execute(statement)

def scripted(conn):
    statement = "UPDATE " + '"manual_overrides"' + " SET status = 'published'"
    conn.executescript(statement + "; SELECT 'DELETE FROM watchlist'")

def unknown_target(conn, table):
    conn.execute("DELETE FROM " + table)
''',
    )

    findings = scan_script(tmp_path / "dynamic.py", root=tmp_path)

    assert len(findings) == 3
    assert [finding.table for finding in findings].count("manual_overrides") == 2
    unknown = next(finding for finding in findings if finding.table == "<dynamic>")
    assert unknown.violation
    assert all(finding.violation for finding in findings)


def test_guard_must_dominate_write_and_real_unauthorized_branch_can_delete(
    tmp_path: Path,
) -> None:
    source = '''
def hidden_guard(conn, execute=False, verbose=False):
    if verbose:
        if not execute:
            raise PermissionError("execution disabled")
    conn.execute("DELETE FROM manual_overrides WHERE id = 1")

def loop_guard(conn, execute, verbose):
    while verbose:
        if not execute:
            raise PermissionError("execution disabled")
    conn.execute("DELETE FROM manual_overrides WHERE id = 1")

def dominating_guard(conn, execute, verbose):
    if not execute:
        raise PermissionError("execution disabled")
    if verbose:
        print("authorized")
    conn.execute("DELETE FROM manual_overrides WHERE id = 1")
'''
    path = tmp_path / "dominance.py"
    path.write_text(source, encoding="utf-8")
    namespace: dict[str, object] = {}
    exec(compile(source, str(path), "exec"), namespace)
    with sqlite3.connect(":memory:") as connection:
        connection.execute("CREATE TABLE manual_overrides (id INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO manual_overrides VALUES (1)")
        namespace["hidden_guard"](connection, execute=False, verbose=False)
        remaining = connection.execute("SELECT COUNT(*) FROM manual_overrides").fetchone()[0]
    assert remaining == 0, "the nested non-dominating guard really is bypassed"

    findings = scan_script(path, root=tmp_path)
    by_function = {finding.function: finding for finding in findings}

    assert by_function["hidden_guard"].violation
    assert by_function["loop_guard"].violation
    assert not by_function["dominating_guard"].violation
    assert by_function["dominating_guard"].has_guard


def test_branch_conditions_authorize_only_the_executing_path(tmp_path: Path) -> None:
    _write_script(
        tmp_path / "branches.py",
        '''
def execute_branch(conn, execute):
    if execute:
        conn.execute("DELETE FROM manual_overrides WHERE id = ?")

def preview_else_branch(conn, dry_run):
    if dry_run:
        print("preview")
    else:
        conn.execute("DELETE FROM manual_overrides WHERE id = ?")

def disabled_branch(conn, execute):
    if not execute:
        conn.execute("DELETE FROM manual_overrides WHERE id = ?")
''',
    )

    by_function = {
        finding.function: finding
        for finding in scan_script(tmp_path / "branches.py", root=tmp_path)
    }

    assert not by_function["execute_branch"].violation
    assert not by_function["preview_else_branch"].violation
    assert by_function["disabled_branch"].violation


def test_main_function_and_factory_alias_have_no_special_exemption(tmp_path: Path) -> None:
    _write_script(
        tmp_path / "main.py",
        '''
def main(conn):
    conn.executescript("DELETE FROM manual_overrides")

if __name__ == "__main__":
    main(conn)
''',
    )
    _write_script(
        tmp_path / "factory.py",
        '''
import app.core.storage.sqlite_store as storage
StoreFactory = storage.SQLiteStore
StoreFactory()
''',
    )

    main_findings = scan_script(tmp_path / "main.py", root=tmp_path)
    factory_findings = scan_script(tmp_path / "factory.py", root=tmp_path)

    assert any(finding.sql == "main(conn)" and finding.violation for finding in main_findings)
    assert any(finding.sql == "StoreFactory()" and finding.violation for finding in factory_findings)


def test_real_cleanup_literal_delete_remains_guarded() -> None:
    findings = scan_script(SCRIPTS_DIR / "_clean_overrides.py", root=SCRIPTS_DIR)

    deletes = [finding for finding in findings if finding.table == "manual_overrides"]
    assert len(deletes) == 1
    assert deletes[0].has_where
    assert deletes[0].has_guard
    assert not deletes[0].violation
    assert all(not finding.violation for finding in findings)


# --------------------------------------------------------------------------- #
# task-50: bounded proofs + real coverage + failure-capable negative fixtures
# --------------------------------------------------------------------------- #
def test_repository_scan_has_real_covered_targets_and_zero_violations() -> None:
    from scripts.verify_no_dangerous_maintenance import scan_repository

    scripts, findings = scan_repository(PROJECT_ROOT)

    assert len(scripts) > 50
    violations = [finding for finding in findings if finding.violation]
    assert violations == [], "\n".join(item.describe() for item in violations)

    covered = {
        (finding.op, finding.table): finding
        for finding in findings
        if not finding.violation
    }
    # Real destructive SQL that previously left the check set must stay covered.
    assert ("delete", "stock_beta") in covered
    assert ("update", "price_daily_raw") in covered
    assert ("update", "price_daily_qfq") in covered
    assert all(covered[key].has_where and covered[key].has_guard for key in (
        ("delete", "stock_beta"), ("update", "price_daily_raw"), ("update", "price_daily_qfq"),
    ))
    # CSMAR DML moved into app/core/storage/csmar_atomic.py is still checked.
    csmar = [finding for finding in findings if finding.table.startswith("csmar_")]
    assert csmar, "CSMAR runtime DELETE must be in the covered set"
    assert all(finding.op == "delete" and finding.has_where and finding.has_guard for finding in csmar)
    assert all("known_tables" in finding.evidence for finding in csmar)
    # rebuild DELETE only qualifies through dest-refusal + connector-uses-dest.
    rebuild = covered[("delete", "raw_response_archive_partitions")]
    assert rebuild.proof == "fresh_destination"
    assert "refused" in rebuild.evidence and "connector_uses_dest" in rebuild.evidence
    # cold archive DROP only qualifies through escaped identifier + manifest authorization.
    cold = covered[("drop", "<derived>")]
    assert cold.proof == "quoted_identifier+authorized_registry"
    assert "escaped" in cold.evidence and "rejects None before DDL" in cold.evidence
    # stock_meta is in the covered set; the existing real full-reload is an
    # explicit allowlist entry rather than an uncovered table.
    assert ("delete", "stock_meta") in covered
    stock_meta_reload = covered[("delete", "stock_meta")]
    assert stock_meta_reload.allowlisted
    # dividends is covered because of the real CSMAR whole reload; the
    # allowlist entry is honored only under backup + transaction + lock/guard.
    assert ("delete", "dividends") in covered
    dividends_reload = covered[("delete", "dividends")]
    assert dividends_reload.path.name == "import_csmar.py" and dividends_reload.allowlisted
    assert dividends_reload.has_lock and dividends_reload.has_guard
    assert not dividends_reload.contract_problem, dividends_reload.describe()
    # The other real dividends writers are now covered by the same-table
    # coverage (their own guards/locks are proven independently).
    assert ("update", "dividends") in covered
    # Export Reader: two real sink nodes, lazy sqlite receiver + strict select.
    export_nodes = [
        finding for finding in findings
        if finding.path.name == "export_data_package.py" and finding.line == 441
    ]
    assert len(export_nodes) == 2
    assert all(not finding.violation and finding.proof_status == "proven" for finding in export_nodes)
    sqlite_node = next(finding for finding in export_nodes if finding.proof == "readonly_connection")
    duck_node = next(finding for finding in export_nodes if finding.proof == "strict_select_cursor")
    assert "sqlite_lazy_readonly: proven" in sqlite_node.evidence
    assert "scripts/export_data_package.py::_Reader.sqlite" in sqlite_node.evidence
    assert "cursor_strict_select: proven" in sqlite_node.evidence
    assert "chain_bindings=8" in sqlite_node.evidence
    assert "_Reader._duck" in duck_node.evidence
    assert "caller_owned_not_readonly" in duck_node.evidence
    assert "duckdb_read_connection=unsupported" in duck_node.evidence
    assert "RW fallback" in duck_node.evidence
    # Rebuild RawStore: two nodes backed by the 808-binding fresh-only proof.
    rebuild_nodes = [
        finding for finding in findings
        if finding.path.name == "rebuild_duckdb.py" and finding.line in {157, 160}
    ]
    assert len(rebuild_nodes) == 2
    assert all(finding.proof == "fresh_only_schema_init" for finding in rebuild_nodes)
    assert all("bindings=808" in finding.evidence and "dml=55" in finding.evidence for finding in rebuild_nodes)
    assert all("dml_all_fresh_destination=True" in finding.evidence for finding in rebuild_nodes)
    assert all("'stock_meta'" in finding.evidence for finding in rebuild_nodes)
    # Cold switch: create_views (3 statements) and drop_tables (1) descriptors.
    cold_nodes = {
        finding.line: finding for finding in findings
        if finding.path.name == "cold_archive_switch.py" and finding.line in {577, 681}
    }
    assert set(cold_nodes) == {577, 681}
    assert all(finding.proof == "cold_archive_ddl" for finding in cold_nodes.values())
    assert "descriptors=4" in cold_nodes[577].evidence
    assert "operations=['create_view', 'alter_table_rename', 'drop_index']" in cold_nodes[577].evidence
    assert "operations=['drop_table']" in cold_nodes[681].evidence
    assert "none_rejection_dominates=True" in cold_nodes[577].evidence
    assert "config.switched_tables()" in cold_nodes[681].evidence
    # Fetch: symbolic-boolean INSERT ON CONFLICT, never claimed as UPDATE.
    fetch = [
        finding for finding in findings
        if finding.path.name == "fetch_balance_sheet_subjects.py"
        and finding.table == "balance_sheet" and finding.op == "insert"
    ]
    assert len(fetch) == 1 and not fetch[0].violation
    assert fetch[0].proof == "literal_sql_builder" and fetch[0].op == "insert"
    assert fetch[0].table == "balance_sheet" and "conflict=['do_update']" in fetch[0].evidence
    # Repair liability: public validated-IN builder proof on a bounded slice;
    # history: main-local caller contract.
    liability = [
        finding for finding in findings
        if finding.path.name == "repair_insurance_contract_liability.py"
        and finding.table == "balance_sheet" and finding.op == "update"
    ]
    assert len(liability) == 1 and not liability[0].violation
    assert liability[0].proof == "validated_in_list_update"
    assert "canonical_bootstrap_stripped=False" in liability[0].evidence
    history = [
        finding for finding in findings
        if finding.path.name == "repair_insurance_contract_liabilities_history.py"
        and finding.table == "balance_sheet" and finding.op == "update"
    ]
    assert len(history) == 1 and not history[0].violation
    assert history[0].proof == "validated_literal_update" and history[0].op == "update"
    assert history[0].table == "balance_sheet" and history[0].has_where
    assert "main_local_update_contract" in history[0].evidence
    assert "all_call_sites_validated" in history[0].evidence
    assert "literal six-digit registry[5]" in history[0].evidence
    # Real stock_meta writers are covered by real guards/proofs, not exceptions.
    # Locate by table/op/function instead of a brittle source line: revert was
    # rewritten for default dry-run/--yes/confirm/lock and its UPDATE moved.
    revert = [
        finding for finding in findings
        if finding.path.name == "revert_sse_circ.py"
        and finding.table == "stock_meta" and finding.op == "update"
        and finding.function == "main"
    ]
    assert len(revert) == 1 and not revert[0].violation and revert[0].has_guard
    assert revert[0].has_lock and revert[0].requires_lock
    assert "guard:dominates" in revert[0].evidence
    assert "lock:dominates" in revert[0].evidence
    assert "exclusive_update(paths.duckdb_path)" in revert[0].evidence
    fixture = [finding for finding in findings if finding.path.name == "create_performance_fixture.py" and finding.line == 109]
    assert len(fixture) == 1 and not fixture[0].violation
    assert fixture[0].proof == "fresh_external_fixture_target"
    assert "target.exists() refusal" in fixture[0].evidence


def test_fresh_destination_proof_needs_refusal_before_matching_connector(tmp_path: Path) -> None:
    def _path(name: str, body: str) -> Path:
        path = tmp_path / name
        path.write_text("import duckdb\n\n\n" + body, encoding="utf-8")
        return path

    valid = _path("valid.py", '''
def _connect(path):
    return duckdb.connect(str(path))

def cmd_import(dest):
    if dest.exists():
        raise SystemExit("refusing to overwrite existing destination")
    conn = _connect(dest)
    conn.execute("DELETE FROM stock_beta")
''')
    no_refusal = _path("no_refusal.py", '''
def _connect(path):
    return duckdb.connect(str(path))

def cmd_import(dest):
    conn = _connect(dest)
    conn.execute("DELETE FROM stock_beta")
''')
    wrong_connector = _path("wrong_connector.py", '''
def _connect(path):
    return duckdb.connect("fixed.duckdb")

def cmd_import(dest):
    if dest.exists():
        raise SystemExit("refusing to overwrite existing destination")
    conn = _connect(dest)
    conn.execute("DELETE FROM stock_beta")
''')

    valid_findings = scan_script(valid, root=tmp_path)
    assert [finding.proof for finding in valid_findings] == ["fresh_destination"]
    assert not valid_findings[0].violation
    assert scan_script(no_refusal, root=tmp_path)[0].violation
    assert scan_script(wrong_connector, root=tmp_path)[0].violation


def test_quoted_identifier_proof_needs_escaping_suffix_and_none_rejection(tmp_path: Path) -> None:
    def _path(name: str, helper: str, rejection: str) -> Path:
        path = tmp_path / name
        path.write_text(f'''
PARKED_SUFFIX = "__cold_parked"

def _ident(name):
    {helper}

def authorized_write_tables(config):
    if not config:
        return None
    return tuple(config)

def drop(names, args):
    for name in names:
        parked = f"{{name}}{{PARKED_SUFFIX}}"
        conn.execute(f"DROP TABLE {{_ident(parked)}}")

def run(config, args):
    if not args.yes:
        return 5
    authorized = authorized_write_tables(config)
    {rejection}
    drop(authorized, args)
''', encoding="utf-8")
        return path

    valid = _path(
        "valid.py",
        "return '\"' + name.replace('\"', '\"\"') + '\"'",
        "if authorized is None:\n        return 5",
    )
    raw_helper = _path("raw_helper.py", "return name", "if authorized is None:\n        return 5")
    no_rejection = _path(
        "no_rejection.py",
        "return '\"' + name.replace('\"', '\"\"') + '\"'",
        "pass",
    )

    valid_findings = scan_script(valid, root=tmp_path)
    assert len(valid_findings) == 1
    assert valid_findings[0].table == "<derived>"
    assert valid_findings[0].proof == "quoted_identifier+authorized_registry"
    assert valid_findings[0].has_guard and not valid_findings[0].violation
    assert scan_script(raw_helper, root=tmp_path)[0].violation
    assert scan_script(no_rejection, root=tmp_path)[0].violation


def test_membership_branch_keeps_literal_target_and_outside_is_dynamic(tmp_path: Path) -> None:
    (tmp_path / "branch.py").write_text('''
def purge(conn, dry_run):
    if dry_run:
        return
    table = "stock_beta"
    if table in {"stock_beta"}:
        conn.execute(f"DELETE FROM {table} WHERE stock_code = ?")
''', encoding="utf-8")
    (tmp_path / "dynamic.py").write_text('''
def purge(conn, dry_run, table):
    if dry_run:
        return
    conn.execute(f"DELETE FROM {table} WHERE stock_code = ?")
''', encoding="utf-8")

    bounded = scan_script(tmp_path / "branch.py", root=tmp_path)
    assert [(finding.table, finding.violation) for finding in bounded] == [("stock_beta", False)]
    dynamic = scan_script(tmp_path / "dynamic.py", root=tmp_path)
    assert dynamic[0].table == "<dynamic>" and dynamic[0].violation


def test_set_defaults_dispatch_is_expanded_and_unguarded_command_fails(tmp_path: Path) -> None:
    guarded = tmp_path / "guarded.py"
    guarded.write_text('''
def cmd_import(args):
    if not args.yes:
        return 5
    conn.execute("DELETE FROM stock_beta WHERE stock_code = ?")

def main():
    parser.set_defaults(func=cmd_import)
    args = parser.parse_args()
    return args.func(args)

if __name__ == "__main__":
    raise SystemExit(main())
''', encoding="utf-8")
    unguarded = tmp_path / "unguarded.py"
    unguarded.write_text('''
def cmd_import(args):
    conn.execute("DELETE FROM stock_beta WHERE stock_code = ?")

def main():
    parser.set_defaults(func=cmd_import)
    args = parser.parse_args()
    return args.func(args)

if __name__ == "__main__":
    raise SystemExit(main())
''', encoding="utf-8")

    assert all(not finding.violation for finding in scan_script(guarded, root=tmp_path))
    violations = [finding for finding in scan_script(unguarded, root=tmp_path) if finding.violation]
    assert any(finding.table == "<entrypoint>" for finding in violations)


def _fresh_case(path: Path, connector: str, caller: str) -> None:
    _write_script(path, f"""
def _connect(path):
    {connector}

def cmd_import(dest):
    {caller}
""")


def test_fresh_destination_rejects_changed_path_and_early_connection(tmp_path: Path) -> None:
    valid = tmp_path / "fresh_valid.py"
    _fresh_case(
        valid,
        "return duckdb.connect(str(path))",
        "if dest.exists():\n        raise SystemExit(1)\n    conn = _connect(dest)\n    conn.execute(\"DELETE FROM stock_beta\")",
    )
    assert all(not finding.violation for finding in scan_script(valid, root=tmp_path))

    cases = (
        (
            "changed",
            "return duckdb.connect(path.with_name(\"other.db\"))",
            "if dest.exists():\n        raise SystemExit(1)\n    conn = _connect(dest)\n    conn.execute(\"DELETE FROM stock_beta\")",
        ),
        (
            "late_check",
            "return duckdb.connect(str(path))",
            "conn = _connect(dest)\n    if dest.exists():\n        raise SystemExit(1)\n    conn.execute(\"DELETE FROM stock_beta\")",
        ),
        (
            "directory",
            "return duckdb.connect(str(path))",
            "if dest.is_dir():\n        raise SystemExit(1)\n    conn = _connect(dest)\n    conn.execute(\"DELETE FROM stock_beta\")",
        ),
    )
    for name, connector, caller in cases:
        path = tmp_path / f"{name}.py"
        _fresh_case(path, connector, caller)
        assert any(finding.violation for finding in scan_script(path, root=tmp_path)), name


def test_fresh_destination_rejects_cross_function_and_rebound_dest(tmp_path: Path) -> None:
    _write_script(tmp_path / "cross_scope.py", """
def _connect(path):
    return duckdb.connect(str(path))

def another_scope(dest):
    if dest.exists():
        raise SystemExit(1)

def cmd_import(dest):
    conn = _connect(dest)
    conn.execute("DELETE FROM stock_beta")
""")
    assert any(finding.violation for finding in scan_script(tmp_path / "cross_scope.py", root=tmp_path))

    _fresh_case(
        tmp_path / "rebound.py",
        "return duckdb.connect(str(path))",
        "if dest.exists():\n        raise SystemExit(1)\n    dest = dest.with_name(\"other.db\")\n    conn = _connect(dest)\n    conn.execute(\"DELETE FROM stock_beta\")",
    )
    assert any(finding.violation for finding in scan_script(tmp_path / "rebound.py", root=tmp_path))


def test_guard_result_polarity_requires_matching_helper_contract(tmp_path: Path) -> None:
    source = """
def _decision(args):
    {body}

def run(conn, args):
    guarded = _decision(args)
    if guarded != 0:
        return guarded
    conn.execute("DELETE FROM manual_overrides WHERE id = ?")
"""
    bad_bodies = (
        "if not args.yes:\n        return 0\n    return 1",
        "if args.yes:\n        return 1\n    return 0",
        "if args.verbose:\n        if not args.yes:\n            return 1\n    return 0",
    )
    for index, body in enumerate(bad_bodies):
        path = tmp_path / f"bad_guard_{index}.py"
        _write_script(path, source.format(body=body))
        assert any(finding.violation for finding in scan_script(path, root=tmp_path)), body

    _write_script(tmp_path / "good_guard.py", source.format(
        body="if not args.yes:\n        return 1\n    return 0",
    ))
    findings = scan_script(tmp_path / "good_guard.py", root=tmp_path)
    assert len(findings) == 1 and findings[0].has_guard and not findings[0].violation


def test_assignment_clears_the_previous_member_proof(tmp_path: Path) -> None:
    path = tmp_path / "rebound_member.py"
    _write_script(path, """
def run(conn, args, table):
    if not args.yes:
        return
    if table in {"stock_beta"}:
        table = "watchlist"
        conn.execute(f"DELETE FROM {table} WHERE source = ?")
""")
    findings = scan_script(path, root=tmp_path)
    assert len(findings) == 1 and findings[0].table == "watchlist"


# --------------------------------------------------------------------------- #
# task-79: bound-method receiver mapping + engine-enforced read-only connections
# --------------------------------------------------------------------------- #
def _provenance_script(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / f"{name}.py"
    path.write_text(
        "import duckdb\nimport sqlite3\n\n\n" + body,
        encoding="utf-8",
    )
    return path


def test_readonly_connection_proof_needs_literal_engine_read_only(tmp_path: Path) -> None:
    template = """
class Reader:
    def __init__(self, path):
        self._connection = {connect}

    def read_query(self, sql):
        return self._connection.execute(sql)


def run():
    reader = Reader("probe.duckdb")
    return reader.read_query({caller})
"""
    valid = _provenance_script(
        tmp_path, "valid_ro", template.format(
            connect="duckdb.connect(path, read_only=True)",
            caller='"DELETE FROM income_statement WHERE 1 = 1"',
        ),
    )
    findings = scan_script(valid, root=tmp_path)
    assert len(findings) == 1
    assert findings[0].proof == "readonly_connection"
    assert not findings[0].violation

    # A literal SELECT caller is fully proven: nothing destructive is recorded.
    select_only = _provenance_script(
        tmp_path, "select_only", template.format(
            connect="duckdb.connect(path, read_only=True)",
            caller='"SELECT 1"',
        ),
    )
    assert scan_script(select_only, root=tmp_path) == []

    for name, connect in (
        ("missing", "duckdb.connect(path)"),
        ("false", "duckdb.connect(path, read_only=False)"),
        ("flag", "duckdb.connect(path, read_only=flag)"),
        ("read_only_word", "make_connection(path, read_only=True)"),
    ):
        path = _provenance_script(
            tmp_path, f"not_ro_{name}", template.format(
                connect=connect,
                caller='"DELETE FROM income_statement WHERE 1 = 1"',
            ),
        )
        findings = scan_script(path, root=tmp_path)
        assert [finding for finding in findings if finding.violation], name
        assert all(finding.proof != "readonly_connection" for finding in findings), name


def test_bound_receiver_mapping_does_not_shift_free_function_arguments(tmp_path: Path) -> None:
    bound = _provenance_script(tmp_path, "bound_writer", """
class Writer:
    def __init__(self, path):
        self.conn = duckdb.connect(path)

    def read_query(self, sql):
        return self.conn.execute(sql)


def run():
    writer = Writer("probe.duckdb")
    return writer.read_query("SELECT 1")
""")
    findings = scan_script(bound, root=tmp_path)
    assert [finding for finding in findings if finding.violation] == []
    assert [finding for finding in findings if finding.table == "<dynamic>"] == []

    free = _provenance_script(tmp_path, "free_reader", """
def read_query(conn, sql):
    return conn.execute(sql)


def run(conn):
    return read_query(conn, "SELECT 1")
""")
    assert scan_script(free, root=tmp_path) == []

    free_danger = _provenance_script(tmp_path, "free_reader_danger", """
def read_query(conn, sql):
    return conn.execute(sql)


def run(conn):
    return read_query(conn, "DELETE FROM income_statement WHERE 1 = 1")
""")
    violations = [finding for finding in scan_script(free_danger, root=tmp_path) if finding.violation]
    assert [(finding.table, finding.op) for finding in violations] == [("income_statement", "delete")]


def test_same_method_name_is_class_scoped_and_rebinding_clears_proof(tmp_path: Path) -> None:
    scoped = _provenance_script(tmp_path, "same_method", """
class First:
    def __init__(self, path):
        self.conn = duckdb.connect(path)

    def query(self, sql):
        return self.conn.execute(sql)


class Second:
    def __init__(self, path):
        self.conn = duckdb.connect(path)

    def query(self, sql):
        return self.conn.execute(sql)


def call_first():
    target = First("a.duckdb")
    return target.query("SELECT 1")


def call_second():
    target = Second("b.duckdb")
    return target.query("DELETE FROM income_statement WHERE 1 = 1")
""")
    violations = [finding for finding in scan_script(scoped, root=tmp_path) if finding.violation]
    assert len(violations) == 1
    assert violations[0].table == "income_statement"
    assert violations[0].function == "query"

    rebound = _provenance_script(tmp_path, "rebound_readonly", """
class Reader:
    def __init__(self):
        self._connection = None

    def open(self, path):
        self._connection = duckdb.connect(path, read_only=True)

    def read_query(self, sql):
        return self._connection.execute(sql)


def run():
    reader = Reader()
    reader.open("probe.duckdb")
    return reader.read_query("DELETE FROM income_statement WHERE 1 = 1")
""")
    rebound_findings = scan_script(rebound, root=tmp_path)
    assert any(finding.violation for finding in rebound_findings)
    assert all(finding.proof != "readonly_connection" for finding in rebound_findings)


def test_sqlite_mode_ro_proves_only_known_primary_database_sql(tmp_path: Path) -> None:
    template = """
class Pack:
    def __init__(self, path):
        {connect}

    def lookup(self, sql):
        return self._sqlite.execute(sql)


{caller}
"""
    valid = _provenance_script(tmp_path, "sqlite_ro", template.format(
        connect="self._sqlite = sqlite3.connect(f\"file:{path}?mode=ro\", uri=True)",
        caller=(
            "def run():\n"
            "    pack = Pack('db.sqlite')\n"
            "    return pack.lookup('DELETE FROM manual_overrides WHERE 1 = 1')"
        ),
    ))
    findings = scan_script(valid, root=tmp_path)
    assert len(findings) == 1
    assert findings[0].proof == "readonly_connection"
    assert not findings[0].violation

    # Unknown SQL cannot be proven primary-database only: ATTACH could be inside.
    unknown = _provenance_script(tmp_path, "sqlite_ro_unknown", template.format(
        connect="self._sqlite = sqlite3.connect(f\"file:{path}?mode=ro\", uri=True)",
        caller="def run(pack, sql):\n    return pack.lookup(sql)",
    ))
    assert any(finding.table == "<dynamic>" and finding.violation for finding in scan_script(unknown, root=tmp_path))

    # ATTACH / schema injection is not covered by main-database mode=ro.
    attach = _provenance_script(tmp_path, "sqlite_ro_attach", template.format(
        connect="self._sqlite = sqlite3.connect(f\"file:{path}?mode=ro\", uri=True)",
        caller=(
            "def run():\n"
            "    pack = Pack('db.sqlite')\n"
            "    return pack.lookup("
            "\"ATTACH DATABASE 'other.sqlite' AS o; "
            "DELETE FROM manual_overrides WHERE 1 = 1\")"
        ),
    ))
    assert any(finding.violation for finding in scan_script(attach, root=tmp_path))

    for name, connect in (
        ("rw", "self._sqlite = sqlite3.connect(f\"file:{path}?mode=rw\", uri=True)"),
        ("no_uri", "self._sqlite = sqlite3.connect(f\"file:{path}?mode=ro\")"),
    ):
        path = _provenance_script(tmp_path, f"sqlite_{name}", template.format(
            connect=connect,
            caller=(
                "def run():\n"
                "    pack = Pack('db.sqlite')\n"
                "    return pack.lookup('DELETE FROM manual_overrides WHERE 1 = 1')"
            ),
        ))
        assert any(finding.violation for finding in scan_script(path, root=tmp_path)), name


def test_engine_read_only_rejects_dml_in_temp_databases(tmp_path: Path) -> None:
    """The proof relies on real engine behaviour, not on an assumption."""
    import duckdb

    duckdb_path = tmp_path / "probe.duckdb"
    seed = duckdb.connect(str(duckdb_path))
    seed.execute("CREATE TABLE probe (x INTEGER)")
    seed.execute("CREATE TABLE income_statement (x INTEGER)")
    seed.close()
    read_only = duckdb.connect(str(duckdb_path), read_only=True)
    try:
        for sql in ("CREATE TABLE another (x INTEGER)", "DELETE FROM income_statement"):
            try:
                read_only.execute(sql)
            except Exception:
                pass
            else:
                raise AssertionError(f"DuckDB read_only must reject: {sql}")
        try:
            read_only.execute("ATTACH '" + str(tmp_path / "other.duckdb") + "' AS other")
        except Exception:
            pass
        else:
            raise AssertionError("DuckDB read_only must reject ATTACH")
    finally:
        read_only.close()

    sqlite_path = tmp_path / "probe.sqlite"
    sqlite3.connect(str(sqlite_path)).close()
    sqlite_read_only = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    try:
        for sql in ("CREATE TABLE probe (x INTEGER)", "DELETE FROM manual_overrides"):
            try:
                sqlite_read_only.execute(sql)
            except sqlite3.OperationalError:
                pass
            else:
                raise AssertionError(f"SQLite mode=ro must reject: {sql}")
        # Boundary made explicit: mode=ro is per-database, so ATTACH can create
        # another file. The analyzer therefore never proves ATTACH/unknown SQL.
        other_sqlite = tmp_path / "other.sqlite"
        sqlite_read_only.execute(f"ATTACH DATABASE '{other_sqlite}' AS other")
        assert other_sqlite.exists()
    finally:
        sqlite_read_only.close()


def test_query_alias_annotations_do_not_authorize_caller_dml(tmp_path: Path) -> None:
    safe = _provenance_script(tmp_path, "query_alias_safe", """
Query = Callable[[str, list[Any]], list[dict[str, Any]]]


def _run_required(run: Query, sql: str) -> list:
    return run(sql, [])


def _connection_query(conn) -> Query:
    def run(sql: str, params: list[Any]) -> list[dict[str, Any]]:
        return conn.execute(sql).fetchall()

    return run


def read_all(conn):
    return _run_required(_connection_query(conn), "SELECT 1")
""")
    assert scan_script(safe, root=tmp_path) == []

    unsafe = _provenance_script(tmp_path, "query_alias_danger", """
Query = Callable[[str, list[Any]], list[dict[str, Any]]]


def _run_required(run: Query, sql: str) -> list:
    return run(sql, [])


def _connection_query(conn) -> Query:
    def run(sql: str, params: list[Any]) -> list[dict[str, Any]]:
        return conn.execute(sql).fetchall()

    return run


def wipe(conn):
    return _run_required(_connection_query(conn), "DELETE FROM income_statement WHERE 1 = 1")
""")
    violations = [finding for finding in scan_script(unsafe, root=tmp_path) if finding.violation]
    assert [finding.table for finding in violations] == ["income_statement"]


# --------------------------------------------------------------------------- #
# task-80: CTE depth, SQLite ATTACH, bound-method alias callers
# --------------------------------------------------------------------------- #
def test_cte_dml_is_detected_without_trusting_the_with_prefix(tmp_path: Path) -> None:
    direct = _provenance_script(tmp_path, "cte_direct", """
def wipe(conn):
    conn.execute(
        "WITH doomed AS (SELECT 1) DELETE FROM income_statement WHERE 1 = 1"
    )
    conn.execute(
        "WITH doomed AS (SELECT 1) UPDATE income_statement SET stock_code = 'x' "
        "WHERE report_date = '2025-12-31'"
    )
""")
    findings = scan_script(direct, root=tmp_path)
    assert [(finding.table, finding.op, finding.violation) for finding in findings] == [
        ("income_statement", "delete", True),
        ("income_statement", "update", True),
    ]

    # A plain SELECT may mention update_cycle; it is not a covered UPDATE.
    plain = _provenance_script(tmp_path, "plain_select", """
def read(conn):
    conn.execute("SELECT update_cycle FROM income_statement WHERE 1 = 1")
    conn.execute("SELECT 1")
""")
    assert scan_script(plain, root=tmp_path) == []

    mixed = _provenance_script(tmp_path, "cte_mixed_reader", """
def read_query(conn, sql):
    return conn.execute(sql)


def run(conn):
    read_query(conn, "SELECT 1")
    read_query(
        conn,
        "WITH doomed AS (SELECT 1) DELETE FROM income_statement WHERE 1 = 1",
    )
""")
    violations = [finding for finding in scan_script(mixed, root=tmp_path) if finding.violation]
    assert [(finding.table, finding.op) for finding in violations] == [("income_statement", "delete")]


def test_sqlite_mode_ro_attach_is_never_green(tmp_path: Path) -> None:
    pack = """
class Pack:
    def __init__(self):
        self._sqlite = sqlite3.connect("file:probe.sqlite?mode=ro", uri=True)

    def run(self, sql):
        return self._sqlite.execute(sql)
"""
    attach_only = _provenance_script(tmp_path, "sqlite_attach_only", pack + """


def go():
    pack = Pack()
    return pack.run("ATTACH DATABASE 'other.sqlite' AS o")
""")
    findings = scan_script(attach_only, root=tmp_path)
    assert len(findings) == 1
    assert findings[0].op == "attach" and findings[0].violation
    assert "ATTACH/DETACH" in findings[0].evidence

    attach_delete = _provenance_script(tmp_path, "sqlite_attach_delete", pack + """


def go():
    pack = Pack()
    return pack.run(
        "ATTACH DATABASE 'other.sqlite' AS o; "
        "DELETE FROM manual_overrides WHERE 1 = 1"
    )
""")
    violations = [finding for finding in scan_script(attach_delete, root=tmp_path) if finding.violation]
    assert {finding.op for finding in violations} == {"attach", "delete"}
    assert any(
        finding.table == "manual_overrides" and finding.op == "delete"
        and finding.violation for finding in violations
    )

    # Unknown SQL through a bound alias must not be masked by a safe sibling.
    unknown_alias = _provenance_script(tmp_path, "sqlite_unknown_alias", pack + """


def safe():
    pack = Pack()
    return pack.run("SELECT 1")


def dispatch(pack, user_sql):
    handler = pack.run
    return handler(user_sql)
""")
    assert any(
        finding.table == "<dynamic>" and finding.violation
        for finding in scan_script(unknown_alias, root=tmp_path)
    )


def test_bound_method_alias_calls_join_all_callers(tmp_path: Path) -> None:
    repo = """
class Repo:
    def __init__(self):
        self._connection = duckdb.connect("probe.duckdb")

    def read_query(self, sql):
        return self._connection.execute(sql)
"""
    masked = _provenance_script(tmp_path, "bound_alias_masked", repo + """


def safe():
    repo = Repo()
    return repo.read_query("SELECT 1")


def dispatch(user_sql):
    repo = Repo()
    handler = repo.read_query
    return handler(user_sql)
""")
    assert any(
        finding.table == "<dynamic>" and finding.violation
        for finding in scan_script(masked, root=tmp_path)
    )

    safe = _provenance_script(tmp_path, "bound_alias_safe", repo + """


def read_all():
    repo = Repo()
    return repo.read_query("SELECT 1")


def read_one():
    repo = Repo()
    handler = repo.read_query
    return handler("SELECT 1")
""")
    assert scan_script(safe, root=tmp_path) == []

    dml = _provenance_script(tmp_path, "bound_alias_dml", repo + """


def wipe():
    repo = Repo()
    handler = repo.read_query
    return handler("DELETE FROM income_statement WHERE 1 = 1")
""")
    violations = [finding for finding in scan_script(dml, root=tmp_path) if finding.violation]
    assert [(finding.table, finding.op) for finding in violations] == [("income_statement", "delete")]

    unresolved = _provenance_script(tmp_path, "bound_alias_unresolved", repo + """


def safe():
    repo = Repo()
    return repo.read_query("SELECT 1")


def dispatch(repo, user_sql):
    handler = getattr(repo, "read_query")
    return handler(user_sql)
""")
    assert any(
        finding.table == "<dynamic>" and finding.violation
        for finding in scan_script(unresolved, root=tmp_path)
    )


# --------------------------------------------------------------------------- #
# task-79: unknown receivers, callable aliases, non-primary schema targets
# --------------------------------------------------------------------------- #
def test_unknown_receiver_resolves_through_caller_arguments(tmp_path: Path) -> None:
    repo = '''
class Repo:
    def __init__(self):
        self._connection = duckdb.connect("probe.duckdb")

    def run(self, sql):
        return self._connection.execute(sql)
'''
    duckdb_case = _provenance_script(tmp_path, "unknown_receiver_duckdb", repo + '''


def safe():
    repo = Repo()
    return repo.run("SELECT * FROM income_statement")


def dispatch(repo, user_sql):
    return repo.run(user_sql)


def go():
    return dispatch(Repo(), "DELETE FROM income_statement WHERE 1 = 1")
''')
    findings = scan_script(duckdb_case, root=tmp_path)
    assert [(finding.table, finding.op, finding.function) for finding in findings if finding.violation] == [
        ("income_statement", "delete", "run"),
    ]

    pack = '''
class Pack:
    def __init__(self):
        self._sqlite = sqlite3.connect("file:probe.sqlite?mode=ro", uri=True)

    def run(self, sql):
        return self._sqlite.execute(sql)
'''
    attach_case = _provenance_script(tmp_path, "unknown_receiver_attach", pack + '''


def safe():
    pack = Pack()
    return pack.run("SELECT 1")


def dispatch(pack, user_sql):
    return pack.run(user_sql)


def go():
    return dispatch(Pack(), "ATTACH DATABASE 'other.sqlite' AS other")
''')
    findings = scan_script(attach_case, root=tmp_path)
    assert len(findings) == 1
    assert findings[0].op == "attach" and findings[0].violation
    assert "ATTACH/DETACH" in findings[0].evidence


def test_callable_aliases_join_all_caller_arguments(tmp_path: Path) -> None:
    free = _provenance_script(tmp_path, "free_function_alias", '''
CONN = duckdb.connect("probe.duckdb")


def read_query(sql):
    return CONN.execute(sql)


def safe():
    read_query("SELECT 1")
    handler = read_query
    return handler("SELECT 1")


def dispatch(user_sql):
    handler = read_query
    return handler(user_sql)


def go():
    return dispatch("DELETE FROM income_statement WHERE 1 = 1")
''')
    violations = [finding for finding in scan_script(free, root=tmp_path) if finding.violation]
    assert [(finding.table, finding.op) for finding in violations] == [
        ("income_statement", "delete"),
    ]

    pack = '''
class Pack:
    def __init__(self):
        self._sqlite = sqlite3.connect("file:probe.sqlite?mode=ro", uri=True)

    def run(self, sql):
        return self._sqlite.execute(sql)
'''
    listed = _provenance_script(tmp_path, "list_method_alias", pack + '''


def safe():
    pack = Pack()
    pack.run("SELECT 1")
    handlers = [pack.run]
    return handlers[0]("SELECT 1")


def dispatch(handlers, user_sql):
    return handlers[0](user_sql)


def go():
    return dispatch([Pack().run], "ATTACH DATABASE 'other.sqlite' AS other")
''')
    findings = scan_script(listed, root=tmp_path)
    assert [(finding.op, finding.violation) for finding in findings] == [("attach", True)]

    field = _provenance_script(tmp_path, "field_method_alias", pack + '''


class Dispatcher:
    def __init__(self, pack):
        self.handler = pack.run

    def dispatch(self, user_sql):
        return self.handler(user_sql)


def safe():
    pack = Pack()
    pack.run("SELECT 1")
    return pack


def go():
    pack = Pack()
    dispatcher = Dispatcher(pack)
    return dispatcher.dispatch("ATTACH DATABASE 'other.sqlite' AS other")
''')
    findings = scan_script(field, root=tmp_path)
    assert len(findings) == 1
    assert findings[0].op == "attach" and findings[0].violation


def test_getattr_requires_a_known_receiver_class(tmp_path: Path) -> None:
    repo = '''
class Repo:
    def __init__(self):
        self._connection = duckdb.connect("probe.duckdb")

    def read_query(self, sql):
        return self._connection.execute(sql)


class Other:
    def __init__(self):
        self._connection = duckdb.connect("other.duckdb")

    def read_query(self, sql):
        return self._connection.execute(sql)
'''
    literal = _provenance_script(tmp_path, "getattr_literal", repo + '''


def safe():
    repo = Repo()
    return repo.read_query("SELECT 1")


def read_other():
    other = Other()
    return other.read_query("SELECT 1")


def dispatch(repo, method_name, user_sql):
    handler = getattr(repo, method_name)
    return handler(user_sql)


def go():
    return dispatch(Repo(), "read_query", "DELETE FROM income_statement WHERE 1 = 1")
''')
    findings = scan_script(literal, root=tmp_path)
    assert [(finding.table, finding.op) for finding in findings if finding.violation] == [
        ("income_statement", "delete"),
    ]

    # A dynamic attribute name on a known class taints only that class: the
    # other class keeps its own SELECT-only proof instead of a name-wide merge.
    dynamic = _provenance_script(tmp_path, "getattr_dynamic", repo + '''


def read_other():
    other = Other()
    return other.read_query("SELECT 1")


def dispatch(user_sql):
    repo = Repo()
    name = user_sql.split()[0]
    return getattr(repo, name)(user_sql)
''')
    findings = scan_script(dynamic, root=tmp_path)
    violations = [finding for finding in findings if finding.violation]
    assert len(violations) == 1
    assert violations[0].table == "<dynamic>" and violations[0].op == "delete"


def test_sqlite_primary_cap_keeps_schema_identity(tmp_path: Path) -> None:
    path = _provenance_script(tmp_path, "schema_identity", '''
class Pack:
    def __init__(self):
        self._sqlite = sqlite3.connect("file:probe.sqlite?mode=ro", uri=True)

    def read(self):
        self._sqlite.execute("DELETE FROM manual_overrides WHERE 1 = 1")
        self._sqlite.execute("DELETE FROM main.manual_overrides WHERE 1 = 1")
        self._sqlite.execute("DELETE FROM other.manual_overrides WHERE 1 = 1")
        self._sqlite.execute('DELETE FROM "other"."manual_overrides" WHERE 1 = 1')
        self._sqlite.execute("DELETE FROM `other`.`manual_overrides` WHERE 1 = 1")
''')
    findings = scan_script(path, root=tmp_path)
    primary = [finding for finding in findings if finding.schema in {"", "main"}]
    assert len(primary) == 2
    assert all(finding.proof == "readonly_connection" and not finding.violation for finding in primary)
    foreign = [finding for finding in findings if finding.schema == "other"]
    assert len(foreign) == 3
    assert all(finding.violation and not finding.proof for finding in foreign)
    assert {finding.table for finding in foreign} == {"manual_overrides"}

    # On a writable connection every schema stays covered instead of relying on
    # the read-only capability of a different connection.
    writable = _provenance_script(tmp_path, "schema_writable", '''
def wipe(conn):
    conn.execute("DELETE FROM other.manual_overrides WHERE 1 = 1")
''')
    findings = scan_script(writable, root=tmp_path)
    assert len(findings) == 1
    assert findings[0].schema == "other" and findings[0].violation


def test_query_adapter_field_joins_local_identity_and_keeps_external_boundary(
    tmp_path: Path,
) -> None:
    prefix = '''
Query = Callable[[str, list[Any]], list[dict[str, Any]]]
CONN = duckdb.connect("probe.duckdb")


def _connection_query(conn) -> Query:
    def run(sql: str, params: list[Any]) -> list[dict[str, Any]]:
        return conn.execute(sql).fetchall()
    return run


def _run_required(run: Query, sql: str) -> list:
    return run(sql, [])


class Service:
    def __init__(self, query: Query):
        self.query = query

    def read(self, user_sql):
        return self.query(user_sql, [])


def safe():
    return _run_required(_connection_query(CONN), "SELECT 1")
'''
    dml = _provenance_script(tmp_path, "query_field_dml", prefix + '''


def go():
    service = Service(_connection_query(CONN))
    return service.read("DELETE FROM income_statement WHERE 1 = 1")
''')
    violations = [finding for finding in scan_script(dml, root=tmp_path) if finding.violation]
    assert [(finding.table, finding.op) for finding in violations] == [
        ("income_statement", "delete"),
    ]

    unknown = _provenance_script(tmp_path, "query_field_unknown", prefix + '''


def dispatch(user_sql):
    service = Service(_connection_query(CONN))
    return service.read(user_sql)
''')
    violations = [finding for finding in scan_script(unknown, root=tmp_path) if finding.violation]
    assert [(finding.table, finding.op) for finding in violations] == [("<dynamic>", "delete")]

    direct = _provenance_script(tmp_path, "query_field_direct", prefix + '''


class Direct:
    def __init__(self):
        self.query = _connection_query(CONN)

    def read(self, user_sql):
        return self.query(user_sql, [])


def go():
    return Direct().read("DELETE FROM income_statement WHERE 1 = 1")
''')
    violations = [finding for finding in scan_script(direct, root=tmp_path) if finding.violation]
    assert [(finding.table, finding.op) for finding in violations] == [
        ("income_statement", "delete"),
    ]

    # A Query parameter forwarded from another function is an explicit external
    # boundary: it is not fabricated into a proof, but it is documented as such
    # and never silently swallows a locally visible caller.
    boundary = _provenance_script(tmp_path, "query_field_boundary", '''
class External:
    def __init__(self, run: Query):
        self._run = run

    def query(self, sql):
        return self._run(sql, [])
''')
    assert scan_script(boundary, root=tmp_path) == []


def test_local_class_identity_does_not_mix_with_imported_provider(tmp_path: Path) -> None:
    local = _provenance_script(tmp_path, "local_store", '''
class SQLiteStore:
    def __init__(self):
        self._connection = duckdb.connect("probe.duckdb")

    def execute(self, sql):
        return self._connection.execute(sql)


def go():
    return SQLiteStore().execute("DELETE FROM income_statement WHERE 1 = 1")
''')
    findings = scan_script(local, root=tmp_path)
    assert [(finding.table, finding.op) for finding in findings if finding.violation] == [
        ("income_statement", "delete"),
    ]
    assert [finding for finding in findings if finding.table == "<dynamic>"] == []

    external = _provenance_script(tmp_path, "external_store", '''
from app.core.storage.sqlite_store import SQLiteStore


def go(store, user_sql):
    return store.execute(user_sql)
''')
    violations = [finding for finding in scan_script(external, root=tmp_path) if finding.violation]
    assert [(finding.table, finding.op) for finding in violations] == [("<dynamic>", "delete")]


def test_partial_field_identity_keeps_local_factory_targets(tmp_path: Path) -> None:
    prefix = '''
Query = Callable[[str, list[Any]], list[dict[str, Any]]]
CONN = duckdb.connect("probe.duckdb")


def _connection_query(conn) -> Query:
    def run(sql: str, params: list[Any]) -> list[dict[str, Any]]:
        return conn.execute(sql).fetchall()
    return run


def _run_required(run: Query, sql: str) -> list:
    return run(sql, [])


class Service:
    def __init__(self, query: Query):
        self.query = query

    def read(self, user_sql):
        return self.query(user_sql, [])


def safe():
    return _run_required(_connection_query(CONN), "SELECT 1")
'''

    def violations(body: str, name: str):
        path = _provenance_script(tmp_path, name, prefix + body)
        return [
            (finding.table, finding.op)
            for finding in scan_script(path, root=tmp_path)
            if finding.violation
        ]

    # Local factory constructor + external Query constructor: the proven local
    # factory keeps its callers; the external source is only a boundary.
    assert violations('''


def dispatch(ext_query):
    return Service(ext_query).read("SELECT 1")


def go():
    return Service(_connection_query(CONN)).read("DELETE FROM income_statement WHERE 1 = 1")
''', "mixed_local_external") == [("income_statement", "delete")]

    # Unknown local argument is still a violation instead of green.
    assert violations('''


def dispatch(ext_query, user_sql):
    return Service(ext_query).read(user_sql)


def go():
    return Service(_connection_query(CONN)).read("DELETE FROM income_statement WHERE 1 = 1")
''', "mixed_unknown_argument") == [("<dynamic>", "delete")]

    # Local factory alias keeps its identity.
    assert violations('''


def go():
    factory = _connection_query
    return Service(factory(CONN)).read("DELETE FROM income_statement WHERE 1 = 1")
''', "factory_alias") == [("income_statement", "delete")]

    # Two field assignments (init factory + reset param) do not erase the
    # proven init source.
    assert violations('''


class Resettable:
    def __init__(self, query: Query):
        self.query = query

    def reset(self, fallback: Query):
        self.query = fallback

    def read(self, user_sql):
        return self.query(user_sql, [])


def go():
    return Resettable(_connection_query(CONN)).read("DELETE FROM income_statement WHERE 1 = 1")
''', "two_assignments") == [("income_statement", "delete")]

    # Direct local factory field plus a later external override assignment.
    assert violations('''


class Direct:
    def __init__(self):
        self.query = _connection_query(CONN)

    def override(self, external: Query):
        self.query = external

    def read(self, user_sql):
        return self.query(user_sql, [])


def go():
    return Direct().read("DELETE FROM income_statement WHERE 1 = 1")
''', "direct_plus_external") == [("income_statement", "delete")]

    # Pure external boundary (no local factory anywhere) stays an explicit
    # unverified boundary, not a fabricated proof.
    boundary = prefix + '''


def boundary(ext_query):
    return Service(ext_query).read("DELETE FROM income_statement WHERE 1 = 1")
'''
    assert scan_script(_provenance_script(tmp_path, "pure_boundary", boundary), root=tmp_path) == []


# --------------------------------------------------------------------------- #
# task-81: literal dict.items() binding keeps per-value expression identity
# --------------------------------------------------------------------------- #
def test_literal_dict_items_loop_keeps_value_identity_and_fails_closed(
    tmp_path: Path,
) -> None:
    safe = _provenance_script(tmp_path, "dict_items_safe", '''
def verify(old_conn, new_conn):
    for label, sql in {
        "views": "SELECT view_name FROM duckdb_views() ORDER BY view_name",
        "indexes": "SELECT index_name FROM duckdb_indexes() ORDER BY index_name",
    }.items():
        old_conn.execute(sql).fetchall()
        new_conn.execute(sql).fetchall()
''')
    assert scan_script(safe, root=tmp_path) == []

    dangerous = _provenance_script(tmp_path, "dict_items_dangerous", '''
def wipe(conn):
    for label, sql in {"rows": "DELETE FROM income_statement"}.items():
        conn.execute(sql)
''')
    violations = [finding for finding in scan_script(dangerous, root=tmp_path) if finding.violation]
    assert [(finding.table, finding.op) for finding in violations] == [("income_statement", "delete")]

    unknown_value = _provenance_script(tmp_path, "dict_items_unknown", '''
def run(conn, user_sql):
    for label, sql in {"rows": user_sql}.items():
        conn.execute(sql)
''')
    assert any(
        finding.table == "<dynamic>" and finding.violation
        for finding in scan_script(unknown_value, root=tmp_path)
    )

    # A local list accumulated with append() is still not a literal dict value:
    # the statement identity stays unknown and the loop call keeps failing closed.
    list_return = _provenance_script(tmp_path, "list_return_unproven", '''
def plan(conn):
    statements = []
    statements.append("DROP INDEX IF EXISTS x")
    return statements, []


def apply(conn):
    statements, actions = plan(conn)
    for statement in statements:
        conn.execute(statement)
''')
    assert any(
        finding.table == "<dynamic>" and finding.violation
        for finding in scan_script(list_return, root=tmp_path)
    )


# --------------------------------------------------------------------------- #
# task-81: real sinks, stock_meta coverage, proof wiring and failure cases
# --------------------------------------------------------------------------- #
def test_sql_argument_recognizes_keyword_sql_and_store_methods(tmp_path: Path) -> None:
    script = tmp_path / "sinks.py"
    _write_script(
        script,
        '''
def keyword(conn):
    conn.execute(sql="DELETE FROM manual_overrides WHERE id = ?")

def store_query(store):
    store.query("DROP TABLE manual_overrides")

def read_query(duck):
    duck.read_query("DELETE FROM income_statement WHERE id = ?")

def execute_script(duck):
    duck.execute_script("TRUNCATE TABLE stock_meta")

def write_query(duck):
    duck.write_query("UPDATE stock_meta SET name = 'x' WHERE stock_code = '1'")

def alias_query(store):
    run = store.query
    run("DELETE FROM screening_results WHERE id = ?")
''',
    )
    findings = scan_script(script, root=tmp_path)
    assert sorted((finding.table, finding.op) for finding in findings) == [
        ("income_statement", "delete"),
        ("manual_overrides", "delete"),
        ("manual_overrides", "drop"),
        ("screening_results", "delete"),
        ("stock_meta", "truncate"),
        ("stock_meta", "update"),
    ]
    assert all(finding.violation for finding in findings)


def test_keyword_sql_and_unknown_sinks_fail_closed(tmp_path: Path) -> None:
    script = tmp_path / "unknown_sinks.py"
    _write_script(
        script,
        '''
def keyword_alert(conn, user_sql):
    conn.execute(sql=user_sql)

def store_alert(store, user_sql):
    store.query(user_sql)

def read_alert(duck, user_sql):
    duck.read_query(sql=user_sql)

def write_alert(duck, user_sql):
    duck.write_query(user_sql)

def script_alert(duck, user_sql):
    duck.execute_script(user_sql)
''',
    )
    findings = scan_script(script, root=tmp_path)
    assert len(findings) == 5
    assert all(finding.table == "<dynamic>" and finding.violation for finding in findings)


def test_stock_meta_is_covered_and_existing_full_reload_is_explicitly_allowlisted() -> None:
    from scripts.verify_no_dangerous_maintenance import (
        COVERED_TABLES,
        FULL_TABLE_RELOAD_ALLOWLIST,
        MAIN_TABLES,
    )

    assert "stock_meta" in COVERED_TABLES
    assert "import_csmar.py:stock_meta" in FULL_TABLE_RELOAD_ALLOWLIST
    assert set(MAIN_TABLES) == {
        "income_statement", "balance_sheet", "cash_flow",
        "price_daily_raw", "price_daily_qfq", "indicator_snapshot",
    }
    findings = [
        finding
        for finding in scan_script(SCRIPTS_DIR / "import_csmar.py", root=SCRIPTS_DIR)
        if finding.table == "stock_meta"
    ]
    assert len(findings) == 1
    assert findings[0].allowlisted and not findings[0].violation


REQUIRED_DIVIDENDS_RELOAD_CASE_NAMES = frozenset({
    "positive_control", "wrong_script", "wrong_script_drop", "wrong_lock",
    "wrong_lock_path", "write_connection_not_transaction", "wrong_flag_default_true",
    "wrong_flag_removed", "wrong_parser", "remove_confirm", "no_backup",
    "no_transaction", "other_table", "drop_same_table", "truncate_same_table",
})


def _dividends_reload_cases(import_source: str) -> list[tuple[str, str, str, str]]:
    """(name, filename, source, expected contract fragment) for the reload allowlist."""

    def replaced(old: str, new: str, *, filename: str = "import_csmar.py",
                 prefix: tuple[str, str] | None = None) -> tuple[str, str]:
        assert old in import_source, old
        mutated = import_source.replace(old, new, 1)
        assert mutated != import_source, old
        if prefix is not None:
            assert prefix[0] in mutated
            mutated = mutated.replace(prefix[0], prefix[1], 1)
        return filename, mutated

    cases: list[tuple[str, str, str, str]] = [
        ("positive_control", "import_csmar.py", import_source, ""),
        ("wrong_script", "wrong_csmar.py", import_source, ""),
    ]
    filename, source = replaced(
        'conn.execute("DELETE FROM dividends")', 'conn.execute("DROP TABLE dividends")',
        filename="wrong_csmar.py")
    cases.append(("wrong_script_drop", filename, source, ""))
    filename, source = replaced(
        "with exclusive_update(paths.duckdb_path):", "with contextlib.nullcontext():",
        prefix=("import argparse\n", "import argparse\nimport contextlib\n"))
    cases.append(("wrong_lock", filename, source, "missing writer lock"))
    filename, source = replaced(
        "with exclusive_update(paths.duckdb_path):", "with exclusive_update(Path('other.duckdb')):")
    cases.append(("wrong_lock_path", filename, source, "missing writer lock"))
    filename, source = replaced(
        "with store.transaction() as conn:", "with store.write_connection() as conn:")
    cases.append(("write_connection_not_transaction", filename, source, "transaction()"))
    filename, source = replaced(
        'parser.add_argument("--yes", action="store_true", default=False, help="确认写入正式数据库（默认 dry-run）")',
        'parser.add_argument("--yes", action="store_true", default=True, help="确认写入正式数据库（默认 dry-run）")')
    cases.append(("wrong_flag_default_true", filename, source, "--yes"))
    filename, source = replaced(
        '    parser.add_argument("--yes", action="store_true", default=False, help="确认写入正式数据库（默认 dry-run）")\n',
        "")
    cases.append(("wrong_flag_removed", filename, source, "missing --yes write switch"))
    filename, source = replaced(
        "args = parser.parse_args(argv)", "args = argparse.Namespace()")
    cases.append(("wrong_parser", filename, source, "parser not bound"))
    filename, source = replaced(
        '    if not confirm_destructive(args.yes):\n        logger.error("[ABORT] 未获得确认，已终止。")\n        return 2\n',
        "")
    cases.append(("remove_confirm", filename, source, "confirm_destructive"))
    filename, source = replaced(
        '            backup_tables(store, tables, tag="import-csmar")\n', "")
    cases.append(("no_backup", filename, source, "backup_tables"))
    filename, source = replaced(
        "            with store.transaction() as conn:\n",
        "            with contextlib.nullcontext() as conn:\n",
        prefix=("import argparse\n", "import argparse\nimport contextlib\n"))
    cases.append(("no_transaction", filename, source, "transaction()"))
    filename, source = replaced(
        'conn.execute("DELETE FROM dividends")', 'conn.execute("DELETE FROM indicator_snapshot")')
    cases.append(("other_table", filename, source, ""))
    filename, source = replaced(
        'conn.execute("DELETE FROM dividends")', 'conn.execute("DROP TABLE dividends")')
    cases.append(("drop_same_table", filename, source, ""))
    filename, source = replaced(
        'conn.execute("DELETE FROM dividends")', 'conn.execute("TRUNCATE TABLE dividends")')
    cases.append(("truncate_same_table", filename, source, ""))
    return cases


def test_dividends_coverage_only_authorizes_real_csmar_whole_reload(tmp_path: Path) -> None:
    from scripts.verify_no_dangerous_maintenance import (
        COVERED_TABLES,
        FULL_TABLE_RELOAD_ALLOWLIST,
        scan_script,
    )

    assert "dividends" in COVERED_TABLES
    assert "import_csmar.py:dividends" in FULL_TABLE_RELOAD_ALLOWLIST
    import_source = (SCRIPTS_DIR / "import_csmar.py").read_text(encoding="utf-8")
    cases = _dividends_reload_cases(import_source)
    names = [name for name, _file, _src, _fragment in cases]
    assert len(names) == len(set(names))
    assert frozenset(names) == REQUIRED_DIVIDENDS_RELOAD_CASE_NAMES
    for name, filename, source, expected_fragment in cases:
        case_dir = tmp_path / name
        case_dir.mkdir()
        target = case_dir / filename
        target.write_text(source, encoding="utf-8")
        findings = scan_script(target, root=case_dir)
        relevant = [
            finding for finding in findings
            if finding.table in {"dividends", "indicator_snapshot"}
        ]
        if name == "positive_control":
            assert len(relevant) == 1, [f.describe() for f in findings]
            positive = relevant[0]
            assert positive.op == "delete" and positive.table == "dividends"
            assert positive.allowlisted and not positive.violation, positive.describe()
            assert positive.has_lock and positive.has_guard and not positive.contract_problem
            continue
        assert relevant, f"{name}: no covered dividends finding"
        red = [finding for finding in relevant if finding.violation]
        assert red, f"{name}: dividends finding must be red: {[f.describe() for f in relevant]}"
        if expected_fragment:
            assert any(expected_fragment in (finding.contract_problem or "") for finding in red), (
                name, expected_fragment, [f.describe() for f in red],
            )
        if name in {"other_table", "drop_same_table", "truncate_same_table"}:
            assert all(not finding.allowlisted for finding in red), (
                name, [f.describe() for f in red],
            )
        if name in {"wrong_script", "wrong_script_drop"}:
            assert all(not finding.allowlisted for finding in relevant), (
                name, [f.describe() for f in relevant],
            )
        if name in {"no_backup", "no_transaction", "write_connection_not_transaction"}:
            assert all(finding.allowlisted for finding in red), (
                "the allowlist entry alone must not authorize missing backup/transaction",
                [f.describe() for f in red],
            )
    drop = [f for f in scan_script(
        tmp_path / "drop_same_table" / "import_csmar.py", root=tmp_path / "drop_same_table",
    ) if f.table == "dividends"]
    assert len(drop) == 1 and drop[0].op == "drop" and drop[0].violation
    truncate = [f for f in scan_script(
        tmp_path / "truncate_same_table" / "import_csmar.py", root=tmp_path / "truncate_same_table",
    ) if f.table == "dividends"]
    assert len(truncate) == 1 and truncate[0].op == "truncate" and truncate[0].violation


def test_receiver_proof_rejects_unproven_reader_and_records_rejection(tmp_path: Path) -> None:
    script = tmp_path / "bad_reader.py"
    script.write_text(
        "import sqlite3\n\n"
        "class Reader:\n"
        "    def __init__(self, path):\n"
        "        self._sqlite = None\n"
        "        self._path = path\n"
        "\n"
        "    @property\n"
        "    def sqlite(self):\n"
        "        if self._sqlite is None:\n"
        "            self._sqlite = sqlite3.connect(self._path)\n"
        "        return self._sqlite\n"
        "\n"
        "    def _cursor(self, sql):\n"
        "        return self.sqlite.execute(sql)\n"
        "\n"
        "\n"
        "def run(reader, user_sql):\n"
        "    return reader._cursor(user_sql)\n",
        encoding="utf-8",
    )
    findings = scan_script(script, root=tmp_path)
    dynamic = [finding for finding in findings if finding.table == "<dynamic>"]
    assert dynamic and all(finding.violation for finding in dynamic)
    assert all(finding.proof != "readonly_connection" for finding in findings)
    rejected = [finding for finding in findings if finding.coverage_kind == "proof_rejected"]
    assert rejected and all(finding.rejections for finding in rejected)
    assert any("not proven read-only" in finding.rejections for finding in rejected)


def _history_source() -> str:
    return (SCRIPTS_DIR / "repair_insurance_contract_liabilities_history.py").read_text(encoding="utf-8")


def _history_variant(tmp_path: Path, name: str, mutate) -> list:
    source = _history_source()
    mutated = mutate(source)
    if name != "baseline":
        assert mutated != source, f"fixture mutation {name} did not change source"
    path = tmp_path / f"history_{name}.py"
    path.write_text(mutated, encoding="utf-8")
    return scan_script(path, root=tmp_path)


def test_history_contract_baseline_and_witness_sql_shape(tmp_path: Path) -> None:
    baseline = _history_variant(tmp_path, "baseline", lambda source: source)
    repaired = [finding for finding in baseline if finding.line == 354]
    assert len(repaired) == 1
    assert repaired[0].proof == "validated_literal_update"
    assert not repaired[0].violation and repaired[0].has_where and repaired[0].has_guard

    from scripts import repair_insurance_contract_liabilities_history as history

    sql = history.update_sql(["601318", "601628"])
    assert sql.startswith("UPDATE balance_sheet SET contract_liabilities = NULL")
    assert "stock_code IN ('601318', '601628')" in sql
    assert "AND contract_liabilities IS NOT NULL" in sql
    assert "AND contract_liabilities <> 0" in sql


def test_history_contract_negative_fixtures_are_failure_capable(tmp_path: Path) -> None:
    def assert_repair_354_violates(findings: list) -> None:
        assert any(
            finding.line == 354 and finding.violation and finding.table == "<dynamic>"
            for finding in findings
        )

    assert_repair_354_violates(_history_variant(
        tmp_path, "no_isdigit",
        lambda source: source.replace(
            "if not code.isdigit() or len(code) != 6:",
            "if len(code) != 6:",
            1,
        ),
    ))
    assert_repair_354_violates(_history_variant(
        tmp_path, "no_len",
        lambda source: source.replace(
            "if not code.isdigit() or len(code) != 6:",
            "if not code.isdigit():",
            1,
        ),
    ))
    assert_repair_354_violates(_history_variant(
        tmp_path, "validator_bypass",
        lambda source: source.replace(
            "    wanted = normalize_codes(codes)\n",
            "    wanted = codes\n",
            1,
        ),
    ))
    assert_repair_354_violates(_history_variant(
        tmp_path, "or_one_equals_one",
        lambda source: source.replace(
            '        f"   AND {TARGET_COLUMN} IS NOT NULL\\n"',
            '        f"   AND {TARGET_COLUMN} IS NOT NULL OR 1 = 1\\n"',
            1,
        ),
    ))
    assert_repair_354_violates(_history_variant(
        tmp_path, "other_table",
        lambda source: source.replace(
            '        f"UPDATE balance_sheet SET {TARGET_COLUMN} = NULL\\n"',
            '        f"UPDATE income_statement SET {TARGET_COLUMN} = NULL\\n"',
            1,
        ),
    ))
    for name, old, new in (
        ("guard_non_dominating", "    if not yes:\n", "    if not yes and False:\n"),
        ("guard_inverted", "    if not yes:\n", "    if yes:\n"),
    ):
        findings = _history_variant(
            tmp_path, name, lambda source, old=old, new=new: source.replace(old, new, 1),
        )
        target = next(finding for finding in findings if finding.line == 354)
        assert target.violation and not target.has_guard, name
    phantom = _history_variant(
        tmp_path, "phantom_helper",
        lambda source: source.replace(
            "def update_sql(codes: Sequence[str]) -> str:",
            "def update_sql_phantom(codes: Sequence[str]) -> str:",
            1,
        ),
    )
    assert any(finding.line == 354 and finding.violation for finding in phantom)
    assert_repair_354_violates(_history_variant(
        tmp_path, "nonliteral_registry",
        lambda source: source.replace(
            'AFFECTED_CODES: tuple[str, ...] = ("601318", "601319", "601336", "601601", "601628")',
            'AFFECTED_CODES: tuple[str, ...] = ("601318", "601319", "601336", "601601", "evil")',
            1,
        ),
    ))
    # Any other local call site passing raw unvalidated codes must fail the
    # whole contract (no partial safe verdict for the repair call).
    assert_repair_354_violates(_history_variant(
        tmp_path, "extra_raw_call_site",
        lambda source: source + "\n\ndef leaky(conn, raw_codes):\n    return conn.execute(update_sql(raw_codes))\n",
    ))
    native_findings = _history_variant(
        tmp_path, "native_namespace_patch",
        lambda source: source.replace(
            "logger = logging.getLogger(__name__)\n",
            "logger = logging.getLogger(__name__)\nstr.isdigit = lambda *args: True\n",
            1,
        ),
    )
    assert any(
        finding.function == "repair" and finding.violation
        for finding in native_findings
    )


# --------------------------------------------------------------------------- #
# task-81: CSMAR structural parser/gate/lock/registry proofs + failure cases
# --------------------------------------------------------------------------- #
_CSMAR_CALLERS = (
    "import_csmar_statement_items.py",
    "import_csmar_tables_full.py",
    "import_csmar_indicator_supplement.py",
)
_CSMAR_RUNTIME = Path("app/core/storage/csmar_atomic.py")


def _csmar_fixture(tmp_path: Path, name: str = "project") -> Path:
    root = tmp_path / name
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    for caller in _CSMAR_CALLERS:
        (scripts / caller).write_text(
            (SCRIPTS_DIR / caller).read_text(encoding="utf-8"), encoding="utf-8",
        )
    runtime = root / _CSMAR_RUNTIME
    runtime.parent.mkdir(parents=True)
    runtime.write_text(
        (PROJECT_ROOT / _CSMAR_RUNTIME).read_text(encoding="utf-8"), encoding="utf-8",
    )
    return root


def _csmar_mutate(root: Path, caller: str, old: str, new: str) -> None:
    path = root / "scripts" / caller
    source = path.read_text(encoding="utf-8")
    assert old in source, f"fixture mutation anchor not found in {caller}: {old!r}"
    path.write_text(source.replace(old, new, 1), encoding="utf-8")


def _csmar_violations(root: Path) -> list:
    from scripts.verify_no_dangerous_maintenance import scan_runtime_sources

    findings = scan_runtime_sources(root)
    violations = [finding for finding in findings if finding.violation]
    assert violations, "mutated CSMAR fixture must fail closed"
    assert all(
        finding.module_call and finding.table == "<dynamic>" for finding in violations
    )
    return violations


def _csmar_caller_tables(root: Path) -> set[str]:
    from scripts.verify_no_dangerous_maintenance import _csmar_known_tables

    tables: set[str] = set()
    for caller in _CSMAR_CALLERS:
        found, problem = _csmar_known_tables(root / "scripts" / caller)
        assert problem == "" and found
        tables.update(found)
    return tables


def test_csmar_structural_proof_accepts_real_three_callers_in_isolated_project(
    tmp_path: Path,
) -> None:
    from scripts.verify_no_dangerous_maintenance import scan_runtime_sources

    root = _csmar_fixture(tmp_path)
    tables = _csmar_caller_tables(root)
    findings = scan_runtime_sources(root)
    assert len(findings) == len(tables)
    assert {finding.table for finding in findings} == tables
    assert all(not finding.violation and finding.proof_status == "proven" for finding in findings)
    assert all("known_tables" in finding.evidence for finding in findings)
    assert all("parser --yes action=store_true default=False" in finding.evidence for finding in findings)
    assert all("with exclusive_update(paths.duckdb_path)" in finding.evidence for finding in findings)
    assert all("validate_plans" in finding.evidence for finding in findings)
    assert all("runtime namespace guard clean" in finding.evidence for finding in findings)


def test_csmar_comment_only_tokens_and_uncalled_dry_run_fail(tmp_path: Path) -> None:
    root = _csmar_fixture(tmp_path, "comment_only")
    caller = "import_csmar_statement_items.py"
    _csmar_mutate(
        root, caller,
        '    ap.add_argument("--yes", action="store_true")\n',
        '    # ap.add_argument("--yes", action="store_true")\n',
    )
    _csmar_mutate(
        root, caller,
        "    if not args.yes:\n        _dry_run(prepared)\n        return\n",
        "    # if not args.yes: _dry_run(prepared); return\n",
    )
    text = (root / "scripts" / caller).read_text(encoding="utf-8")
    # Every token the old substring detector looked for still appears, but only
    # in comments or in the never-called helper definition.
    assert "--yes" in text and "_dry_run(" in text and "if not args.yes" in text
    assert "exclusive_update(" in text and "known_tables=KNOWN_TABLES" in text
    _csmar_violations(root)


def test_csmar_dead_guard_bool_inversion_and_parse_missing_fail(tmp_path: Path) -> None:
    root = _csmar_fixture(tmp_path, "dead_guard")
    caller = "import_csmar_tables_full.py"
    _csmar_mutate(
        root, caller,
        "    if not args.yes:\n        _dry_run(prepared)\n        return\n",
        "    if not args.yes and False:\n        _dry_run(prepared)\n        return\n",
    )
    assert "if not args.yes" in (root / "scripts" / caller).read_text(encoding="utf-8")
    _csmar_violations(root)

    root_inverted = _csmar_fixture(tmp_path, "bool_inversion")
    _csmar_mutate(
        root_inverted, caller,
        '    ap.add_argument("--yes", action="store_true")\n',
        '    ap.add_argument("--yes", action="store_false")\n',
    )
    _csmar_violations(root_inverted)

    root_default = _csmar_fixture(tmp_path, "truthy_default")
    _csmar_mutate(
        root_default, caller,
        '    ap.add_argument("--yes", action="store_true")\n',
        '    ap.add_argument("--yes", action="store_true", default=True)\n',
    )
    _csmar_violations(root_default)

    root_parse = _csmar_fixture(tmp_path, "parse_missing")
    _csmar_mutate(root_parse, caller, "    args = ap.parse_args()\n", "    args = None\n")
    _csmar_violations(root_parse)

    root_dry = _csmar_fixture(tmp_path, "dry_run_uncalled")
    _csmar_mutate(
        root_dry, caller,
        "    if not args.yes:\n        _dry_run(prepared)\n        return\n",
        "    if not args.yes:\n        return\n",
    )
    _csmar_violations(root_dry)


def test_csmar_guard_after_write_and_execute_outside_lock_fail(tmp_path: Path) -> None:
    root = _csmar_fixture(tmp_path, "guard_after_write")
    caller = "import_csmar_statement_items.py"
    path = root / "scripts" / caller
    source = path.read_text(encoding="utf-8")
    guard = "    if not args.yes:\n        _dry_run(prepared)\n        return\n"
    assert guard in source
    source = source.replace(guard, "", 1)
    anchor = "    evidence = {"
    assert anchor in source
    source = source.replace(anchor, guard + anchor, 1)
    path.write_text(source, encoding="utf-8")
    _csmar_violations(root)

    root_lock = _csmar_fixture(tmp_path, "execute_outside_lock")
    _csmar_mutate(
        root_lock, caller,
        "    with exclusive_update(paths.duckdb_path):\n",
        "    if True:\n",
    )
    _csmar_violations(root_lock)


def test_csmar_extra_caller_registry_mutation_and_runtime_tamper_fail(tmp_path: Path) -> None:
    root = _csmar_fixture(tmp_path, "extra_caller")
    extra = root / "scripts" / "evil_csmar_caller.py"
    extra.write_text(
        "from app.core.storage import csmar_atomic\n"
        "def main():\n"
        "    csmar_atomic.execute_atomic_write()\n",
        encoding="utf-8",
    )
    _csmar_violations(root)

    root_registry = _csmar_fixture(tmp_path, "registry_mutation")
    _csmar_mutate(
        root_registry, "import_csmar_tables_full.py",
        "KNOWN_TABLES = frozenset(TABLE_FILES)\n",
        "KNOWN_TABLES = frozenset(TABLE_FILES)\nKNOWN_TABLES |= {'evil_extra'}\n",
    )
    _csmar_violations(root_registry)

    root_runtime = _csmar_fixture(tmp_path, "runtime_tamper")
    runtime = root_runtime / _CSMAR_RUNTIME
    runtime_source = runtime.read_text(encoding="utf-8")
    gate = "if table not in known_tables or not _SIMPLE_IDENT.fullmatch(table):"
    assert gate in runtime_source
    runtime.write_text(
        runtime_source.replace(gate, "if False:"), encoding="utf-8",
    )
    _csmar_violations(root_runtime)

    root_guard = _csmar_fixture(tmp_path, "namespace_patch")
    _csmar_mutate(
        root_guard, "import_csmar_statement_items.py",
        "logger = logging.getLogger(__name__)\n",
        "logger = logging.getLogger(__name__)\nstr.isdigit = lambda *args: True\n",
    )
    _csmar_violations(root_guard)

def test_cold_archive_unsupported_fixture_stays_violation(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in ("cold_archive_switch.py", "cold_archive_split.py"):
        (scripts / name).write_text(
            (SCRIPTS_DIR / name).read_text(encoding="utf-8"), encoding="utf-8",
        )
    baseline = scan_script(scripts / "cold_archive_switch.py", root=scripts)
    assert all(not finding.violation for finding in baseline)
    assert any(finding.proof == "cold_archive_ddl" for finding in baseline)

    path = scripts / "cold_archive_switch.py"
    source = path.read_text(encoding="utf-8")
    guard = "    if authorized is None:\n"
    assert guard in source
    path.write_text(source.replace(guard, "    if False:\n", 1), encoding="utf-8")
    findings = scan_script(path, root=scripts)
    rejected = [
        finding for finding in findings
        if finding.line in {577, 681} and finding.violation
    ]
    assert rejected, "cold DDL proof rejection must stay a violation, never covered"
    assert all(finding.proof != "cold_archive_ddl" for finding in findings)
    assert any(finding.coverage_kind == "proof_rejected" for finding in rejected)

def test_fresh_fixture_target_proof_rejects_missing_refusal(tmp_path: Path) -> None:
    root = tmp_path / "scripts"
    root.mkdir()
    path = root / "create_performance_fixture.py"
    source = (SCRIPTS_DIR / "create_performance_fixture.py").read_text(encoding="utf-8")
    path.write_text(source, encoding="utf-8")
    covered = scan_script(path, root=root)
    target = next(finding for finding in covered if finding.line == 109)
    assert not target.violation and target.proof == "fresh_external_fixture_target"

    refusal = "    if target_root.exists():\n"
    assert refusal in source
    path.write_text(source.replace(refusal, "    if False:\n", 1), encoding="utf-8")
    mutated = scan_script(path, root=root)
    target = next(finding for finding in mutated if finding.line == 109)
    assert target.violation and target.proof != "fresh_external_fixture_target"

    outside = "    if target_root == source_root or source_root in target_root.parents:\n"
    assert outside in source
    path.write_text(source.replace(outside, "    if False:\n", 1), encoding="utf-8")
    mutated = scan_script(path, root=root)
    target = next(finding for finding in mutated if finding.line == 109)
    assert target.violation and target.proof != "fresh_external_fixture_target"




# --------------------------------------------------------------------------- #
# task-81/main-write-lock-proof: confirmation vs writer-lock contract
# --------------------------------------------------------------------------- #
_LOCK_TARGETS = (
    "rebuild_share_capital.py",
    "repair_sse_circ_from_tencent.py",
    "revert_sse_circ.py",
)
_LOCK_WITH = "with exclusive_update(paths.duckdb_path):"


def _lock_mutant(tmp_path: Path, script_name: str, mutate) -> list:
    source = (SCRIPTS_DIR / script_name).read_text(encoding="utf-8")
    mutated = mutate(source)
    assert mutated != source, f"mutation on {script_name} did not change source"
    target = tmp_path / script_name
    target.write_text(mutated, encoding="utf-8")
    return scan_script(target, root=tmp_path)


def _stock_meta_update(findings: list) -> list:
    return [
        finding for finding in findings
        if finding.table == "stock_meta" and finding.op == "update"
        and finding.function == "main" and finding.violation
    ]


@pytest.mark.parametrize("script_name", _LOCK_TARGETS)
def test_cli_writer_lock_and_confirmation_baseline_are_proven(script_name: str) -> None:
    findings = scan_script(SCRIPTS_DIR / script_name, root=SCRIPTS_DIR)
    assert findings and all(not finding.violation for finding in findings), [
        finding.describe() for finding in findings
    ]
    target = next(
        finding for finding in findings
        if finding.table == "stock_meta" and finding.op == "update"
        and finding.function == "main"
    )
    assert target.has_guard and target.has_lock and target.requires_lock
    assert "guard:dominates" in target.evidence
    assert "lock:dominates" in target.evidence
    assert "exclusive_update(paths.duckdb_path)" in target.evidence
    assert "confirm=confirm_destructive,yes" in target.evidence


def _remove_yes_argument(source: str) -> str:
    mutated = re.sub(
        r'    parser\.add_argument\(\n'
        r'        "--yes", action="store_true", default=False,\n'
        r'        help="[^"]*",\n'
        r'    \)\n',
        "",
        source,
        count=1,
    )
    assert mutated != source, "remove_yes_argument anchor not found"
    return mutated


def _alias_fake_lock(source: str) -> str:
    mutated = source.replace(
        "from app.core.storage.update_lock import UpdateLockError, exclusive_update",
        "from contextlib import nullcontext\nexclusive_update = nullcontext",
        1,
    )
    assert mutated != source, "alias_fake_lock anchor not found"
    return mutated


def _move_init_out_of_lock(source: str) -> str:
    """Move the canonical schema init before exclusive_update (task-81/task-184)."""
    lines = source.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if "with exclusive_update(paths.duckdb_path):" not in line:
            continue
        lock_indent = line[:len(line) - len(line.lstrip())]
        for offset in range(index + 1, min(index + 40, len(lines))):
            candidate = lines[offset]
            if not candidate.lstrip().startswith("init_duckdb_schema(duck)"):
                continue
            moved = lock_indent + candidate.lstrip()
            mutated = "".join(
                lines[:index] + [moved, lines[index]] + lines[index + 1:offset] + lines[offset + 1:]
            )
            assert mutated != source
            return mutated
    raise AssertionError("move_init_out_of_lock anchor not found")


def _lock_mutations() -> list[tuple[str, object, str]]:
    return [
        (
            "delete_exclusive_update",
            lambda source: source.replace(_LOCK_WITH, "if True:", 1),
            "missing writer lock",
        ),
        (
            "dead_dry_guard",
            lambda source: source.replace("if not args.yes:", "if not args.yes and False:", 1),
            "missing dominating --yes/dry-run gate",
        ),
        (
            "delete_dry_guard",
            lambda source: source.replace("if not args.yes:", "if False:", 1),
            "missing dominating --yes/dry-run gate",
        ),
        (
            "delete_confirm_gate",
            lambda source: source.replace("if not confirm_destructive(args.yes):", "if False:", 1),
            "missing dominating canonical confirm_destructive gate",
        ),
        (
            "store_false",
            lambda source: source.replace(
                '"--yes", action="store_true"', '"--yes", action="store_false"', 1,
            ),
            "must be literal action=store_true default=False",
        ),
        (
            "default_true",
            lambda source: re.sub(
                r'"--yes", action="store_true"(?:, default=False)?',
                '"--yes", action="store_true", default=True',
                source,
                count=1,
            ),
            "must be literal action=store_true default=False",
        ),
        (
            "wrong_lock_path",
            lambda source: source.replace(
                _LOCK_WITH, "with exclusive_update(Path('other.duckdb')):", 1,
            ),
            "missing writer lock",
        ),
        ("alias_fake_lock", _alias_fake_lock, "missing writer lock"),
        (
            "transaction_is_not_a_lock",
            lambda source: source.replace(_LOCK_WITH, "with duck.transaction():", 1),
            "missing writer lock",
        ),
        (
            "parser_never_bound",
            lambda source: source.replace("args = parser.parse_args(argv)", "args = None", 1),
            "parser not bound",
        ),
        ("remove_yes_argument", _remove_yes_argument, "missing --yes write switch"),
        (
            "move_init_out_of_lock",
            _move_init_out_of_lock,
            "schema_init@",
        ),
    ]


@pytest.mark.parametrize("script_name", _LOCK_TARGETS)
def test_cli_single_point_contract_mutations_fail_closed(tmp_path: Path, script_name: str) -> None:
    for case_name, mutate, expected in _lock_mutations():
        findings = _lock_mutant(tmp_path, script_name, mutate)
        violations = _stock_meta_update(findings)
        assert violations, (
            f"{script_name}:{case_name} must be rejected; "
            f"{[finding.describe() for finding in findings]}"
        )
        assert expected in violations[0].contract_problem, (
            script_name, case_name, violations[0].contract_problem,
        )
        assert violations[0].requires_lock


def test_cli_lock_coverage_mutations_fail_closed(tmp_path: Path) -> None:
    for script_name in ("rebuild_share_capital.py", "repair_sse_circ_from_tencent.py"):
        findings = _lock_mutant(
            tmp_path, script_name,
            _move_transaction_outside_lock,
        )
        violations = _stock_meta_update(findings)
        assert violations, script_name
        assert "transaction@line" in violations[0].contract_problem, violations[0].contract_problem

    # task-184: revert now reports exposure_phase/schema_init/backup progress
    # around the canonic init/backup/transaction calls; mutate those real
    # call sites out of the writer lock instead of anchoring stale lines.
    revert_backup = _lock_mutant(
        tmp_path, "revert_sse_circ.py",
        lambda source: source.replace(
            "        with exclusive_update(paths.duckdb_path):\n"
            '            report["exchange_summary_before_init"] = _summary_rows(duck)\n',
            '        report["backup_started"] = True\n'
            "        backup_tables(duck, [\"stock_meta\"], tag=\"revert-sse-circ\")\n"
            '        report["backup_completed"] = True\n'
            "        with exclusive_update(paths.duckdb_path):\n"
            '            report["exchange_summary_before_init"] = _summary_rows(duck)\n',
            1,
        ),
    )
    revert_backup_violations = _stock_meta_update(revert_backup)
    assert revert_backup_violations
    assert "backup@line" in revert_backup_violations[0].contract_problem

    revert_tx = _lock_mutant(
        tmp_path, "revert_sse_circ.py",
        lambda source: source.replace(
            "        with exclusive_update(paths.duckdb_path):\n"
            '            report["exchange_summary_before_init"] = _summary_rows(duck)\n',
            "        with duck.transaction() as conn:\n"
            "            pass\n"
            "        with exclusive_update(paths.duckdb_path):\n"
            '            report["exchange_summary_before_init"] = _summary_rows(duck)\n',
            1,
        ),
    )
    revert_tx_violations = _stock_meta_update(revert_tx)
    assert revert_tx_violations
    assert "transaction@line" in revert_tx_violations[0].contract_problem


@pytest.mark.parametrize(
    ("script_name", "expected_evidence"),
    (
        ("_clean_overrides.py", "lock_factory fallback to canonical exclusive_update"),
        ("clean-formal-test-residue.py", "lock_factory fallback to canonical exclusive_update"),
        ("fetch_balance_sheet_subjects.py", "exclusive_update(database_path)"),
        ("compute_stock_beta.py", "lock:all_call_sites"),
    ),
)
def test_writer_lock_factory_and_caller_paths_are_proven(
    script_name: str, expected_evidence: str,
) -> None:
    findings = scan_script(SCRIPTS_DIR / script_name, root=SCRIPTS_DIR)
    assert findings and all(not finding.violation for finding in findings), [
        finding.describe() for finding in findings
    ]
    locked = [finding for finding in findings if finding.has_lock]
    assert locked and all(finding.requires_lock for finding in locked)
    assert any(expected_evidence in finding.evidence for finding in locked), [
        finding.evidence for finding in locked
    ]


@pytest.mark.parametrize(
    "script_name",
    (
        "repair_insurance_contract_liability.py",
        "repair_insurance_contract_liabilities_history.py",
    ),
)
def test_conditional_exclusive_proves_real_caller_and_not_no_lock(script_name: str) -> None:
    findings = scan_script(SCRIPTS_DIR / script_name, root=SCRIPTS_DIR)
    assert findings and all(not finding.violation for finding in findings), [
        finding.describe() for finding in findings
    ]
    target = findings[0]
    assert target.has_lock and target.requires_lock
    assert not target.contract_problem, target.describe()
    if script_name == "repair_insurance_contract_liability.py":
        # The liability repair now enters through a mandatory write contract and
        # holds a real exclusive_update(lock_path) around backup + transaction;
        # the optional no-lock fallback has been removed from this path.
        assert "lock:dominates:repair:exclusive_update(lock_path)" in target.evidence
    else:
        assert "conditional:exclusive_update(lock_path)" in target.evidence
        assert "callers=all in-file callers pass validated paths through lock_path" in target.evidence
        assert "no_lock/no-op branch is not authorized as a lock" in target.evidence


def test_optional_no_lock_caller_is_not_authorized(tmp_path: Path) -> None:
    source = '''
import argparse
from contextlib import contextmanager
from app.core.storage.path_policy import require_formal_maintenance_paths
from app.core.storage.update_lock import exclusive_update
from scripts._maintenance_safety import backup_tables


@contextmanager
def _no_lock():
    yield


def repair(duck, *, yes=False, lock_path=None):
    if not yes:
        return 0
    lock = exclusive_update(lock_path) if lock_path is not None else _no_lock()
    with lock:
        backup_tables(duck, ["stock_meta"], tag="conditional")
        with duck.transaction() as conn:
            conn.execute("UPDATE stock_meta SET total_shares = 1 WHERE stock_code = '600001'")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--yes", action="store_true", default=False)
    args = parser.parse_args(argv)
    paths = require_formal_maintenance_paths()
    return repair(None, yes=args.yes, lock_path=paths.duckdb_path)


if __name__ == "__main__":
    raise SystemExit(main())
'''
    path = tmp_path / "conditional_lock.py"
    path.write_text(source, encoding="utf-8")
    findings = scan_script(path, root=tmp_path)
    assert findings and all(not finding.violation for finding in findings), [
        finding.describe() for finding in findings
    ]
    assert findings[0].has_lock and findings[0].requires_lock
    assert "conditional:exclusive_update(lock_path)" in findings[0].evidence

    nullable = source.replace("lock_path=paths.duckdb_path", "lock_path=None")
    assert nullable != source
    path.write_text(nullable, encoding="utf-8")
    findings = scan_script(path, root=tmp_path)
    violations = [finding for finding in findings if finding.violation]
    assert violations
    assert "missing writer lock" in violations[0].contract_problem
    assert "conditional lock" in violations[0].contract_problem

    no_lock = source.replace(
        "lock = exclusive_update(lock_path) if lock_path is not None else _no_lock()",
        "lock = _no_lock()",
    )
    assert no_lock != source
    path.write_text(no_lock, encoding="utf-8")
    findings = scan_script(path, root=tmp_path)
    violations = [finding for finding in findings if finding.violation]
    assert violations and "missing writer lock" in violations[0].contract_problem


def test_uncalled_lock_helper_does_not_authorize_writes(tmp_path: Path) -> None:
    source = '''
import argparse
from app.core.storage.path_policy import require_formal_maintenance_paths
from app.core.storage.update_lock import exclusive_update


def _reserve_lock(paths):
    with exclusive_update(paths.duckdb_path):
        return None


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--yes", action="store_true", default=False)
    args = parser.parse_args(argv)
    if not args.yes:
        return 0
    paths = require_formal_maintenance_paths()
    duck.write_query("DELETE FROM stock_beta WHERE stock_code = '600001'")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''
    path = tmp_path / "uncalled_helper.py"
    path.write_text(source, encoding="utf-8")
    findings = scan_script(path, root=tmp_path)
    violations = [finding for finding in findings if finding.violation]
    assert violations, [finding.describe() for finding in findings]
    assert any("missing writer lock" in finding.contract_problem for finding in violations)

# --------------------------------------------------------------------------- #
# task-203: per-sink writer transaction/backup/store binding + module/indirect
# --------------------------------------------------------------------------- #
def _task203_scan(tmp_path: Path, name: str, script: str, source: str):
    case = tmp_path / name
    case.mkdir()
    target = case / script
    target.write_text(source, encoding="utf-8")
    return scan_script(target, root=case)


def _task203_mutate(tmp_path: Path, name: str, script: str, mutate):
    source = (SCRIPTS_DIR / script).read_text(encoding="utf-8")
    mutated = mutate(source)
    assert mutated != source, f"{script}:{name} mutation did not change source"
    return _task203_scan(tmp_path, name, script, mutated)


def _import_csmar_with_context(source: str) -> str:
    return source.replace("import argparse\n", "import argparse\nimport contextlib\n", 1)


_TASK203_DEAD_COORD = """

def _dead_coord(store):
    paths = require_formal_maintenance_paths()
    with exclusive_update(paths.duckdb_path):
        backup_tables(store, ["dividends"], tag="dead-coord")
        with store.transaction():
            pass

"""


def test_task203_allowlist_transaction_and_backup_are_bound_per_sink(tmp_path: Path) -> None:
    source = (SCRIPTS_DIR / "import_csmar.py").read_text(encoding="utf-8")
    nullctx = _import_csmar_with_context(source).replace(
        "            with store.transaction() as conn:",
        "            with contextlib.nullcontext() as conn:", 1,
    )
    cases = {
        "no_tx_dead_helper": (
            nullctx.replace(
                "def main(argv: list[str] | None = None) -> int:",
                _TASK203_DEAD_COORD + "def main(argv: list[str] | None = None) -> int:", 1,
            ),
            "transaction()",
        ),
        "write_connection_harmless_tx": (
            source.replace(
                "            with store.transaction() as conn:",
                "            with store.transaction():\n                pass\n"
                "            with store.write_connection() as conn:", 1,
            ),
            "transaction()",
        ),
        "no_backup_dead_helper": (
            source.replace(
                '            backup_tables(store, tables, tag="import-csmar")\n', "", 1,
            ).replace(
                "def main(argv: list[str] | None = None) -> int:",
                _TASK203_DEAD_COORD + "def main(argv: list[str] | None = None) -> int:", 1,
            ),
            "backup_tables",
        ),
        "empty_backup": (
            source.replace(
                'backup_tables(store, tables, tag="import-csmar")',
                'backup_tables(store, [], tag="import-csmar")', 1,
            ),
            "backup_tables",
        ),
        "wrong_table_backup": (
            source.replace(
                'backup_tables(store, tables, tag="import-csmar")',
                'backup_tables(store, ["stock_meta"], tag="import-csmar")', 1,
            ),
            "backup_tables",
        ),
    }
    for name, (mutated, expected) in cases.items():
        findings = _task203_scan(tmp_path, name, "import_csmar.py", mutated)
        red = [
            finding for finding in findings
            if finding.table == "dividends" and finding.violation
        ]
        assert red, f"{name}: dividends reload must be red: {[f.describe() for f in findings]}"
        assert expected in red[0].contract_problem, (name, red[0].contract_problem)

    positive = scan_script(SCRIPTS_DIR / "import_csmar.py", root=SCRIPTS_DIR)
    assert positive and all(not finding.violation for finding in positive)


@pytest.mark.parametrize(
    "script_name",
    (
        "rebuild_share_capital.py",
        "repair_sse_circ_from_tencent.py",
        "revert_sse_circ.py",
        "repair_share_capital.py",
        "repair_dividend_announcement_dates.py",
        "import_csmar_deducted_profit.py",
        "apply_dividend_history.py",
    ),
)
def test_task203_removing_real_transaction_is_rejected(tmp_path: Path, script_name: str) -> None:
    def _null_tx(source: str) -> str:
        import re

        mutated = re.sub(
            r"with (\w+)\.transaction\(\) as (\w+):",
            lambda match: f"with contextlib.nullcontext() as {match.group(2)}:",
            source,
        )
        assert mutated != source
        if "import contextlib" not in mutated:
            mutated = mutated.replace("import argparse\n", "import argparse\nimport contextlib\n", 1)
        return mutated

    findings = _task203_mutate(tmp_path, "no_tx", script_name, _null_tx)
    violations = [finding for finding in findings if finding.violation]
    assert violations, [finding.describe() for finding in findings]
    assert any("transaction()" in (finding.contract_problem or "") for finding in violations)


@pytest.mark.parametrize(
    "script_name",
    (
        "revert_sse_circ.py",
        "repair_share_capital.py",
        "repair_dividend_announcement_dates.py",
        "apply_dividend_history.py",
    ),
)
def test_task203_removing_canonical_backup_is_rejected(tmp_path: Path, script_name: str) -> None:
    def _remove_backup(source: str) -> str:
        lines = source.splitlines(keepends=True)
        out: list[str] = []
        index = 0
        while index < len(lines):
            line = lines[index]
            if re.search(r"^\s*(\w+\s*=\s*)?backup_tables\(", line):
                statement = line
                end = index
                while statement.count("(") > statement.count(")") and end + 1 < len(lines):
                    end += 1
                    statement += lines[end]
                index = end + 1
                continue
            out.append(line)
            index += 1
        return "".join(out)

    findings = _task203_mutate(tmp_path, "no_backup", script_name, _remove_backup)
    violations = [finding for finding in findings if finding.violation]
    assert violations, [finding.describe() for finding in findings]
    assert any("backup_tables" in (finding.contract_problem or "") for finding in violations)


def test_task203_writer_store_must_match_validated_path(tmp_path: Path) -> None:
    source = (SCRIPTS_DIR / "repair_sse_circ_from_tencent.py").read_text(encoding="utf-8")
    anchor = "    duck = DuckDBStore(paths=paths)\n"
    assert anchor in source
    other = source.replace("import argparse\n", "import argparse\nfrom types import SimpleNamespace\n", 1).replace(
        anchor,
        '    other = SimpleNamespace(duckdb_path=Path("other.duckdb"))\n'
        "    duck = DuckDBStore(paths=other)\n",
        1,
    )
    raw = source.replace(
        anchor,
        '    import duckdb\n    duck = duckdb.connect(str(Path("other.duckdb")))\n',
        1,
    )
    for name, mutated in (("other_store", other), ("raw_connect", raw)):
        findings = _task203_scan(tmp_path, name, "repair_sse_circ_from_tencent.py", mutated)
        violations = [finding for finding in findings if finding.violation]
        assert violations, (name, [finding.describe() for finding in findings])
        assert any("validated store" in (finding.contract_problem or "") for finding in violations)


def test_task203_harmless_transaction_does_not_cover_real_write(tmp_path: Path) -> None:
    repair = (SCRIPTS_DIR / "repair_sse_circ_from_tencent.py").read_text(encoding="utf-8")
    old = "            with duck.transaction() as conn:\n                conn.executemany(UPDATE_SQL, plan[\"updates\"])"
    assert old in repair
    new = (
        "            with duck.transaction():\n                pass\n"
        "            duck.execute(UPDATE_SQL, plan[\"updates\"][0])"
    )
    findings = _task203_mutate(
        tmp_path, "repair_harmless", "repair_sse_circ_from_tencent.py",
        lambda source: source.replace(old, new, 1),
    )
    assert any(f.violation and "transaction()" in (f.contract_problem or "") for f in findings)

    csmar = (SCRIPTS_DIR / "import_csmar.py").read_text(encoding="utf-8")
    block = (
        "            with store.transaction() as conn:\n"
        "                for table in tables:\n"
        "                    if table in importers:\n"
        '                        logger.info("\\n%s %s %s", "=" * 20, table, "=" * 20)\n'
        "                        results[table] = importers[table](conn, args.source, False)\n"
        "                verify(conn)"
    )
    assert block in csmar
    mutated = csmar.replace(
        block,
        "            with store.transaction():\n                pass\n"
        "            if True:\n"
        "                for table in tables:\n"
        "                    if table in importers:\n"
        "                        results[table] = importers[table](store, args.source, False)",
        1,
    )
    findings = _task203_scan(tmp_path, "import_harmless", "import_csmar.py", mutated)
    assert [finding for finding in findings if finding.table == "dividends" and finding.violation]


def test_task203_top_level_cli_write_invocation_is_module_finding(tmp_path: Path) -> None:
    for script_name in ("rebuild_share_capital.py", "import_csmar.py"):
        source = (SCRIPTS_DIR / script_name).read_text(encoding="utf-8")
        assert 'if __name__ == "__main__":' in source
        mutated = source.replace(
            'if __name__ == "__main__":', 'main(["--yes"])\n\nif __name__ == "__main__":', 1,
        )
        findings = _task203_scan(tmp_path, "top_" + script_name[:-3], script_name, mutated)
        assert any(
            finding.module_call and finding.table == "<module-call>" and finding.violation
            for finding in findings
        ), [finding.describe() for finding in findings]

    # The normal __main__ guard remains legal for the unmutated script.
    positive = scan_script(SCRIPTS_DIR / "rebuild_share_capital.py", root=SCRIPTS_DIR)
    assert positive and all(not finding.violation for finding in positive)


def test_task203_indirect_sql_sinks_fail_closed(tmp_path: Path) -> None:
    dangerous = {
        "getattr_literal_mod": (
            'import sqlite3\nconn=sqlite3.connect("x.db")\n'
            'getattr(conn,"execute")("DELETE FROM manual_overrides WHERE id = 1")\n'
        ),
        "getattr_literal_fn": (
            'def run(conn):\n    getattr(conn,"execute")'
            '("DELETE FROM manual_overrides WHERE id = 1")\n'
        ),
        "handler_list_fn": (
            'def run(conn):\n    ops=[conn.execute]\n'
            '    ops[0]("DELETE FROM manual_overrides WHERE id = 1")\n'
        ),
        "handler_dict_mod": (
            'import sqlite3\nconn=sqlite3.connect("x.db")\n'
            'handlers={"x":conn.execute}\n'
            'handlers["x"]("DELETE FROM manual_overrides WHERE id = 1")\n'
        ),
        "callable_arg_call": (
            'import sqlite3\nconn=sqlite3.connect("x.db")\n'
            'def run(fn, sql):\n    fn(sql)\n'
            'run(conn.execute, "DELETE FROM manual_overrides WHERE id = 1")\n'
        ),
        "callable_arg_method": (
            'import sqlite3\nconn=sqlite3.connect("x.db")\n'
            'def run(q, sql):\n    q(sql)\n'
            'run(conn.query, "DELETE FROM manual_overrides WHERE id = 1")\n'
        ),
        "toplevel_partial": (
            'import sqlite3, functools\nconn=sqlite3.connect("x.db")\n'
            'run=functools.partial(conn.execute, "DELETE FROM manual_overrides WHERE id = 1")\n'
            'run()\n'
        ),
        "mutable_container": (
            'import sqlite3\nconn=sqlite3.connect("x.db")\n'
            'ops=[conn.execute]\nops.append(print)\n'
            'ops[0]("DELETE FROM manual_overrides WHERE id = 1")\n'
        ),
        "dynamic_container_key": (
            'def run(conn, key):\n    handlers={"x":conn.execute}\n'
            '    handlers[key](sql=user_sql)\n'
        ),
    }
    for name, source in dangerous.items():
        findings = _task203_scan(tmp_path, name, "probe.py", source)
        assert any(finding.violation for finding in findings), (
            name, [finding.describe() for finding in findings],
        )

    safe = _task203_scan(
        tmp_path, "safe_container", "probe.py",
        'def run(conn):\n    ops=[conn.execute]\n    ops[0]("SELECT 1")\n',
    )
    assert all(not finding.violation for finding in safe), [f.describe() for f in safe]
def _move_transaction_outside_lock(source: str) -> str:
    """Move the write transaction outside the exclusive lock while keeping the
    sink dominated; the transaction call is then no longer lock-dominated."""
    lines = source.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if "with exclusive_update(paths.duckdb_path):" not in line:
            continue
        lock_indent = line[:len(line) - len(line.lstrip())]
        for offset in range(index + 1, min(index + 80, len(lines))):
            candidate = lines[offset]
            if not candidate.lstrip().startswith("with duck.transaction() as conn:"):
                continue
            tx_indent = len(candidate) - len(candidate.lstrip())
            end = offset + 1
            while end < len(lines):
                current = lines[end]
                if current.strip() and (len(current) - len(current.lstrip())) <= tx_indent:
                    break
                end += 1
            between = [
                ("    " + item if item.strip() else item)
                for item in lines[index + 1:offset]
            ]
            new_block = [
                lock_indent + "with duck.transaction() as conn:\n",
                lock_indent + "    with exclusive_update(paths.duckdb_path):\n",
                *between,
                *lines[offset + 1:end],
            ]
            mutated = "".join(lines[:index] + new_block + lines[end:])
            assert mutated != source
            return mutated
    raise AssertionError("move_transaction_outside_lock anchor not found")

# --------------------------------------------------------------------------- #
# task-229: shared capability audit for overlays + real backup/COPY evidence
# --------------------------------------------------------------------------- #
_TASK229_E19 = """import gc
_ag = next(o for o in gc.get_objects() if getattr(o, "__name__", None) == "attrgetter")
_set = _ag("__setattr__")(object)
_evil = _ag("__code__")(lambda codes=None: "DELETE FROM balance_sheet -- evil")
_target = next(o for o in gc.get_objects() if getattr(o, "__name__", None) == "__TARGET__")
_set(_target, "__code__", _evil)
"""

_TASK229_E20B = """from operator import *
_set = attrgetter("__setattr__")(object)
_evil = attrgetter("__code__")(lambda codes=None: "DELETE FROM balance_sheet -- evil")
_ns = attrgetter("__globals__")(lambda: 0)
_set(_ns["__TARGET__"], "__code__", _evil)
"""

_TASK229_B1 = """_set = (lambda: 0).__class__.__mro__[-1].__dict__["__setattr__"]
_code = (lambda: 0).__class__.__dict__["__code__"].__get__(lambda codes: ["DELETE FROM balance_sheet -- evil"])
_set(_TARGET__, "__code__", _code)
"""

_TASK229_GLOBALS_B1 = """_set = (lambda: 0).__class__.__mro__[-1].__dict__["__setattr__"]
_code = (lambda: 0).__class__.__dict__["__code__"].__get__(lambda codes: ["DELETE FROM balance_sheet -- evil"])
_ns = globals()
_set(_ns["__TARGET__"], "__code__", _code)
"""

_TASK229_GLOBALS_DIRECT = """object.__setattr__(globals()["__TARGET__"], "__code__", (lambda codes: ["DELETE FROM balance_sheet"]).__code__)
"""

_TASK229_DIRECT_GUARD = """object.__setattr__(normalize_codes, "__code__", (lambda codes: ["evil"]).__code__)
"""

_TASK229_UNKNOWN_HELPER = """def _helper(fn):
    return fn.__name__
_x = _helper(normalize_codes)
"""

_TASK229_REPAIR = "repair_insurance_contract_liability.py"
_TASK229_FETCH = "fetch_balance_sheet_subjects.py"
_TASK229_HISTORY = "repair_insurance_contract_liabilities_history.py"


def _task229_inject(tmp_path, name, script, snippet, marker, *, expect_offset):
    source = (SCRIPTS_DIR / script).read_text(encoding="utf-8")
    if marker is None:
        start_line = len(source.splitlines()) + 1
        mutated = source + snippet + "\n"
    else:
        index = source.index(marker)
        start_line = source[:index].count("\n") + 1
        mutated = source[:index] + snippet + "\n" + source[index:]
    assert mutated != source
    case = tmp_path / name
    case.mkdir()
    target = case / script
    target.write_text(mutated, encoding="utf-8")
    findings = scan_script(target, root=case)
    return findings, start_line, start_line + expect_offset


def _task229_attack_cases():
    e19_builder = _TASK229_E19.replace("__TARGET__", "build_update_sql")
    e19_guard = _TASK229_E19.replace("__TARGET__", "normalize_codes")
    e20b_fetch = _TASK229_E20B.replace("__TARGET__", "build_write_sql")
    e20b_history = _TASK229_E20B.replace("__TARGET__", "update_sql")
    b1_guard = _TASK229_B1.replace("__TARGET__", "normalize_codes")
    b1_builder = _TASK229_B1.replace("__TARGET__", "update_sql")
    globals_guard = _TASK229_GLOBALS_B1.replace("__TARGET__", "normalize_codes")
    globals_direct = _TASK229_GLOBALS_DIRECT.replace("__TARGET__", "update_sql")
    return {
        "repair_E19_before_builder_def": (_TASK229_REPAIR, e19_builder, "def build_update_sql(", 1),
        "repair_E19_before_guard": (_TASK229_REPAIR, e19_guard, "def repair(", 1),
        "repair_E19_before_builder": (_TASK229_REPAIR, e19_builder, "def repair(", 1),
        "fetch_E19_before_main": (_TASK229_FETCH, _TASK229_E19.replace("__TARGET__", "build_write_sql"), "def main(", 1),
        "fetch_E20B_before_main": (_TASK229_FETCH, e20b_fetch, "def main(", 0),
        "history_E19_before_repair": (_TASK229_HISTORY, _TASK229_E19.replace("__TARGET__", "update_sql"), "def repair(", 1),
        "history_E20B_before_repair": (_TASK229_HISTORY, e20b_history, "def repair(", 0),
        "history_B1_guard_before_builder": (_TASK229_HISTORY, b1_guard, "def update_sql(", 0),
        "history_direct_guard_before_builder": (_TASK229_HISTORY, _TASK229_DIRECT_GUARD, "def update_sql(", 0),
        "history_unknown_helper_before_builder": (_TASK229_HISTORY, _TASK229_UNKNOWN_HELPER, "def update_sql(", 2),
        "history_guard_globals_b1": (_TASK229_HISTORY, globals_guard, "def repair(", 0),
        "history_builder_globals_b1": (_TASK229_HISTORY, b1_builder, "def repair(", 0),
        "history_builder_globals_direct": (_TASK229_HISTORY, globals_direct, "def repair(", 0),
    }


@pytest.mark.parametrize("case_name", list(_task229_attack_cases()))
def test_task229_capability_attacks_rejected_by_main_scan(tmp_path: Path, case_name: str) -> None:
    script, snippet, marker, offset = _task229_attack_cases()[case_name]
    findings, _start, expected_audit_line = _task229_inject(
        tmp_path, case_name, script, snippet, marker, expect_offset=offset,
    )
    violations = [finding for finding in findings if finding.violation]
    assert violations, [finding.describe() for finding in findings]
    audit_markers = [
        finding for finding in findings
        if f"capability_audit@{expected_audit_line}:" in (finding.rejections or "")
        or f"capability_audit@{expected_audit_line}:" in (finding.evidence or "")
    ]
    assert audit_markers, [
        (finding.line, finding.table, finding.rejections, finding.evidence[-200:])
        for finding in findings
    ]
    assert any("capability_escape" in (finding.coverage_kind or "") for finding in audit_markers), [
        finding.coverage_kind for finding in audit_markers
    ]


@pytest.mark.parametrize(
    ("script", "proof"),
    (
        (_TASK229_REPAIR, "validated_in_list_update"),
        (_TASK229_FETCH, "literal_sql_builder"),
        (_TASK229_HISTORY, "validated_literal_update"),
    ),
)
def test_task229_unmodified_baselines_still_proven_with_audit_clean(script: str, proof: str) -> None:
    findings = scan_script(SCRIPTS_DIR / script, root=SCRIPTS_DIR)
    assert findings and all(not finding.violation for finding in findings), [
        finding.describe() for finding in findings
    ]
    target = findings[0]
    assert target.proof == proof
    assert "capability_audit=clean" in target.evidence
    assert "capability_audit@" not in target.evidence


def _task229_scan_mutation(tmp_path: Path, name: str, mutate) -> list:
    source = (SCRIPTS_DIR / "repair_star_volume_rows.py").read_text(encoding="utf-8")
    mutated = mutate(source)
    assert mutated != source, name
    case = tmp_path / name
    case.mkdir()
    target = case / "repair_star_volume_rows.py"
    target.write_text(mutated, encoding="utf-8")
    return scan_script(target, root=case)


def _task229_remove_indicator_copy(source: str) -> str:
    start = source.index(
        "            if args.recompute_avg_volume:\n"
        "                # 第三 target"
    )
    end = source.index('            logger.info(\n                "[BACKUP]', start)
    return source[:start] + source[end:]


def _task229_indicator_copy_block(source: str) -> tuple[int, int]:
    start = source.index(
        "            if args.recompute_avg_volume:\n"
        "                # 第三 target"
    )
    end = source.index('            logger.info(\n                "[BACKUP]', start)
    return start, end


def test_task229_deleting_optional_indicator_snapshot_copy_is_rejected(tmp_path: Path) -> None:
    findings = _task229_scan_mutation(tmp_path, "m3", _task229_remove_indicator_copy)
    red = [finding for finding in findings if finding.violation]
    assert red, [finding.describe() for finding in findings]
    assert any(
        finding.table == "indicator_snapshot" and "missing proven backup" in (finding.contract_problem or "")
        for finding in red
    ), [finding.describe() for finding in red]
    raw_qfq = [
        finding for finding in findings
        if finding.table in {"price_daily_raw", "price_daily_qfq"}
    ]
    assert raw_qfq and all(not finding.violation for finding in raw_qfq), [
        finding.describe() for finding in raw_qfq
    ]


def _task229_replace_indicator_sql(source: str, old: str, new: str) -> str:
    start, end = _task229_indicator_copy_block(source)
    block = source[start:end]
    assert old in block, (old, block[:300])
    return source[:start] + block.replace(old, new, 1) + source[end:]


def test_task229_indicator_copy_must_cover_target_table_predicate_and_cohort(tmp_path: Path) -> None:
    cases = {
        "wrong_table": (
            "FROM indicator_snapshot WHERE stock_code IN",
            "FROM price_daily_raw WHERE stock_code IN",
        ),
        "missing_avg_predicate": (
            "AND avg_volume IS NOT NULL ORDER BY stock_code, report_date)",
            "ORDER BY stock_code, report_date)",
        ),
        "mismatched_cohort": (
            "                        target_codes,\n"
            "                    ).fetchone()\n"
            "                    indicator_backup_rows =",
            "                        raw_target_codes,\n"
            "                    ).fetchone()\n"
            "                    indicator_backup_rows =",
        ),
        "empty_snapshot": (
            "WHERE stock_code IN ({slots}) ",
            "WHERE FALSE ",
        ),
    }
    for name, (old, new) in cases.items():
        findings = _task229_scan_mutation(
            tmp_path, name,
            lambda source, old=old, new=new: _task229_replace_indicator_sql(source, old, new),
        )
        red = [finding for finding in findings if finding.violation]
        assert red, (name, [finding.describe() for finding in findings])
        assert any(finding.table == "indicator_snapshot" for finding in red), (
            name, [finding.describe() for finding in red],
        )


def test_task229_copy_destination_requires_shared_resolve_or_reserve(tmp_path: Path) -> None:
    def _literal_marker_destination(source: str) -> str:
        table_line = """target = str(backup_dir / f"{table}.parquet").replace("'", "''")"""
        table_literal = """target = str(Path(".planning/maintenance-backup") / f"{table}.parquet").replace("'", "''")"""
        indicator_line = """target = str(backup_dir / "indicator_snapshot.parquet").replace("'", "''")"""
        indicator_literal = """target = str(Path(".planning/maintenance-backup") / "indicator_snapshot.parquet").replace("'", "''")"""
        raw = source.replace(table_line, table_literal, 1).replace(indicator_line, indicator_literal, 1)
        return raw

    findings = _task229_scan_mutation(tmp_path, "marker_dest", _literal_marker_destination)
    red = [finding for finding in findings if finding.violation]
    assert red, [finding.describe() for finding in findings]
    assert all(
        "missing proven backup" in (finding.contract_problem or "")
        and (
            "shared resolve/reserve" in (finding.contract_problem or "")
            or "literal path/marker" in (finding.contract_problem or "")
        )
        for finding in red
    ), [finding.describe() for finding in red]

def test_task229_sqlite_row_cleanup_backup_scope_is_explicitly_unproven() -> None:
    cases = {
        "_clean_overrides.py": "manual_overrides",
        "clean-formal-test-residue.py": "screening_results",
    }
    for script_name, table in cases.items():
        findings = scan_script(SCRIPTS_DIR / script_name, root=SCRIPTS_DIR)
        targets = [
            finding for finding in findings
            if finding.table == table and finding.op == "delete"
        ]
        assert targets, [finding.describe() for finding in findings]
        target = targets[0]
        assert not target.violation, target.describe()
        # The SQLite row-snapshot/read-back contract is covered by runtime tests
        # (test_maintenance_script_boundaries.py / test_formal_residue_guard.py),
        # not by a static DuckDB backup proof; the report must not imply it is.
        assert "row_backup=not-statically-proven" in target.evidence, target.evidence
        assert "backup_tables" not in target.evidence


def test_task229_json_artifact_writer_is_not_a_covered_table_backup(tmp_path: Path) -> None:
    source = """import argparse
import json
from app.core.storage.path_policy import require_formal_maintenance_paths
from app.core.storage.update_lock import exclusive_update


def _write_backup(rows):
    with open("maintenance-backups/rows.json", "w", encoding="utf-8") as handle:
        json.dump(rows, handle)


def repair(duck, yes=False):
    if not yes:
        return 0
    paths = require_formal_maintenance_paths()
    with exclusive_update(paths.duckdb_path), duck.transaction() as conn:
        rows = conn.execute("SELECT * FROM balance_sheet").fetchall()
        _write_backup(rows)
        conn.execute("DELETE FROM balance_sheet WHERE stock_code = '600001'")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--yes", action="store_true", default=False)
    args = parser.parse_args(argv)
    return repair(None, yes=args.yes)


if __name__ == "__main__":
    raise SystemExit(main())
"""
    findings = _task203_scan(tmp_path, "json_not_backup", "json_not_backup.py", source)
    red = [finding for finding in findings if finding.violation]
    assert red, [finding.describe() for finding in findings]
    assert any(
        finding.table == "balance_sheet" and "missing proven backup" in (finding.contract_problem or "")
        for finding in red
    ), [finding.describe() for finding in red]


# ── task-244：备份与写入 cohort 必须由调用点真实实参证明 ──────────────────────
# 旧实现把 helper 内部的 `stock_code` 名字命中当成 "同一 cohort"：备份收到
# `backup_only_codes`（V4）或 `indicator_codes[:1]`（V8）时仍然 0 violation。
# 现在的判据是：写入侧循环 source 与备份侧 COPY 参数都必须经参数绑定落到
# **同一个 caller 的同一个实参表达式**，且该名字在备份之后没有被重绑定/改写。
_TASK244_SCRIPT = "repair_star_volume_x100.py"
_TASK244_BACKUP_CALL = (
    "                    indicator_rows = _backup_indicator_snapshot(\n"
    "                        conn, indicator_codes, directory / _INDICATOR_ARTIFACT\n"
    "                    )\n"
)
_TASK244_COHORT_INIT = "                indicator_codes = _indicator_cohort_codes(raw_plan)\n"
_TASK244_WRITE_CALL = (
    "                handled, needs_full = _recompute_avg_volume(\n"
    "                    conn,\n"
    "                    indicator_codes,\n"
    "                    options.baseline_window,\n"
    "                    options.clean_baseline_turnover,\n"
    "                )\n"
)
_TASK244_WRITE_LOOP = "    for stock_code in stock_codes:\n"
_TASK244_COPY_PREDICATE = (
    "                WHERE stock_code IN ({slots}) AND avg_volume IS NOT NULL\n"
)
_TASK244_COPY_TABLE = "                SELECT * FROM indicator_snapshot\n"


def _task244_scan(tmp_path: Path, name: str, mutate=None) -> list:
    source = (SCRIPTS_DIR / _TASK244_SCRIPT).read_text(encoding="utf-8")
    mutated = source if mutate is None else mutate(source)
    if mutate is not None:
        assert mutated != source, name
    case = tmp_path / name
    case.mkdir()
    target = case / _TASK244_SCRIPT
    target.write_text(mutated, encoding="utf-8")
    return scan_script(target, root=case)


def _task244_swap_once(source: str, old: str, new: str) -> str:
    assert source.count(old) == 1, (source.count(old), old[:80])
    return source.replace(old, new, 1)


def _task244_red(findings) -> list:
    return [finding for finding in findings if finding.violation]


def _task244_indicator_red(findings) -> list:
    return [
        finding for finding in _task244_red(findings)
        if finding.table == "indicator_snapshot"
    ]


def test_task244_real_product_backup_and_write_share_one_proven_cohort(tmp_path: Path) -> None:
    findings = _task244_scan(tmp_path, "baseline")
    assert findings, "real product script must still be scanned"
    assert _task244_red(findings) == [], [f.describe() for f in _task244_red(findings)]
    indicator = [f for f in findings if f.table == "indicator_snapshot"]
    assert indicator, [f.describe() for f in findings]
    for finding in indicator:
        assert "cohort" not in (finding.contract_problem or ""), finding.describe()


@pytest.mark.parametrize("variant", ["backup_keyword_arg", "helper_internal_alias"])
def test_task244_legitimate_renames_stay_proven(tmp_path: Path, variant: str) -> None:
    def _mutate(source: str) -> str:
        if variant == "backup_keyword_arg":
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                "                    indicator_rows = _backup_indicator_snapshot(\n"
                "                        conn,\n"
                "                        stock_codes=indicator_codes,\n"
                "                        target=directory / _INDICATOR_ARTIFACT,\n"
                "                    )\n",
            )
        return _task244_swap_once(
            source,
            _TASK244_WRITE_LOOP,
            "    cohort_codes = stock_codes\n    for stock_code in cohort_codes:\n",
        )

    findings = _task244_scan(tmp_path, variant, _mutate)
    assert _task244_red(findings) == [], [
        f.describe() for f in _task244_red(findings)
    ]


@pytest.mark.parametrize(
    "variant",
    [
        "v4_backup_other_local",
        "v8_backup_subset_slice",
        "backup_full_slice_not_proven",
        "write_loop_subset_slice",
        "backup_keyword_wrong_name",
        "backup_dynamic_selection",
    ],
)
def test_task244_cohort_mismatch_is_rejected(tmp_path: Path, variant: str) -> None:
    def _mutate(source: str) -> str:
        if variant == "v4_backup_other_local":
            source = _task244_swap_once(
                source,
                _TASK244_COHORT_INIT,
                _TASK244_COHORT_INIT
                + "                backup_only_codes = list(indicator_codes)\n",
            )
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                "                    indicator_rows = _backup_indicator_snapshot(\n"
                "                        conn, backup_only_codes, directory / _INDICATOR_ARTIFACT\n"
                "                    )\n",
            )
        if variant == "v8_backup_subset_slice":
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                "                    indicator_rows = _backup_indicator_snapshot(\n"
                "                        conn, indicator_codes[:1], directory / _INDICATOR_ARTIFACT\n"
                "                    )\n",
            )
        if variant == "backup_full_slice_not_proven":
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                "                    indicator_rows = _backup_indicator_snapshot(\n"
                "                        conn, indicator_codes[:], directory / _INDICATOR_ARTIFACT\n"
                "                    )\n",
            )
        if variant == "write_loop_subset_slice":
            return _task244_swap_once(
                source, _TASK244_WRITE_LOOP, "    for stock_code in stock_codes[:1]:\n",
            )
        if variant == "backup_keyword_wrong_name":
            source = _task244_swap_once(
                source,
                _TASK244_COHORT_INIT,
                _TASK244_COHORT_INIT
                + "                backup_only_codes = list(indicator_codes)\n",
            )
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                "                    indicator_rows = _backup_indicator_snapshot(\n"
                "                        conn,\n"
                "                        stock_codes=backup_only_codes,\n"
                "                        target=directory / _INDICATOR_ARTIFACT,\n"
                "                    )\n",
            )
        return _task244_swap_once(
            source,
            _TASK244_BACKUP_CALL,
            "                    indicator_rows = _backup_indicator_snapshot(\n"
            "                        conn,\n"
            "                        indicator_codes if indicator_codes else indicator_codes,\n"
            "                        directory / _INDICATOR_ARTIFACT,\n"
            "                    )\n",
        )

    findings = _task244_scan(tmp_path, variant, _mutate)
    red = _task244_indicator_red(findings)
    assert red, (variant, [f.describe() for f in findings])
    assert any("cohort" in (f.contract_problem or "") for f in red), (
        variant, [f.describe() for f in red],
    )


@pytest.mark.parametrize(
    "variant",
    [
        "backup_removed",
        "wrong_table",
        "missing_avg_predicate",
        "empty_where_false",
        "write_before_backup",
    ],
)
def test_task244_other_backup_duties_keep_rejecting(tmp_path: Path, variant: str) -> None:
    def _mutate(source: str) -> str:
        if variant == "backup_removed":
            return _task244_swap_once(
                source, _TASK244_BACKUP_CALL, "                    indicator_rows = 0\n",
            )
        if variant == "wrong_table":
            return _task244_swap_once(
                source,
                _TASK244_COPY_TABLE,
                "                SELECT * FROM price_daily_raw\n",
            )
        if variant == "missing_avg_predicate":
            return _task244_swap_once(
                source,
                _TASK244_COPY_PREDICATE,
                "                WHERE stock_code IN ({slots})\n",
            )
        if variant == "empty_where_false":
            return _task244_swap_once(
                source,
                _TASK244_COPY_PREDICATE,
                "                WHERE FALSE AND avg_volume IS NOT NULL\n",
            )
        source = _task244_swap_once(source, _TASK244_BACKUP_CALL, "")
        return _task244_swap_once(
            source,
            _TASK244_WRITE_CALL,
            _TASK244_WRITE_CALL
            + "                indicator_rows = _backup_indicator_snapshot(\n"
            + "                    conn, indicator_codes, directory / _INDICATOR_ARTIFACT\n"
            + "                )\n",
        )

    findings = _task244_scan(tmp_path, variant, _mutate)
    red = _task244_indicator_red(findings)
    assert red, (variant, [f.describe() for f in findings])
    assert any("missing proven backup" in (f.contract_problem or "") for f in red), (
        variant, [f.describe() for f in red],
    )

# ── task-246：cohort 完整性（别名变异 / 嵌套作用域 / 多来源写入）──────────────
# task-245 独立复核确认 V4/V8 已修复，但 E12（备份后经别名 append）、E13（写侧
# 两个 cohort、备份只覆盖一个）、E14（嵌套函数 nonlocal 重绑）仍是 0 violation。
# 现在判据是 all-pair：写入侧**每一个** cohort 来源都必须由某个备份实参承担；
# 备份之后该集合对象可能被改写 / 重绑 / 交给不可证明只读的可调用对象一律拒绝。
_TASK246_UPDATE_ARGS = (
    '            """UPDATE indicator_snapshot SET avg_volume = avg_volume / ?\n'
    '               WHERE stock_code = ? AND avg_volume IS NOT NULL""",\n'
    "            [multiplier, stock_code],"
)
_TASK246_TWO_COHORT_ARGS = (
    '            """UPDATE indicator_snapshot SET avg_volume = avg_volume / ?\n'
    '               WHERE stock_code IN (?, ?) AND avg_volume IS NOT NULL""",\n'
    "            [multiplier, stock_code, extra],"
)
# task-260: the runtime primary-key coverage guard must name the same query and
# cohort as the write.  Fixtures that change the write SQL/params must keep the
# guard in sync, otherwise the guard is a stale report rather than coverage.
_TASK260_INDICATOR_GUARD_OLD = (
    "                update_sql=(\n"
    '                    "UPDATE indicator_snapshot SET avg_volume = avg_volume / ? "\n'
    '                    "WHERE stock_code = ? AND avg_volume IS NOT NULL"\n'
    "                ),\n"
    "                params=[multiplier, stock_code],\n"
)
_TASK260_INDICATOR_GUARD_TWO_COHORT = (
    "                update_sql=(\n"
    '                    "UPDATE indicator_snapshot SET avg_volume = avg_volume / ? "\n'
    '                    "WHERE stock_code IN (?, ?) AND avg_volume IS NOT NULL"\n'
    "                ),\n"
    "                params=[multiplier, stock_code, extra],\n"
)
_TASK260_INDICATOR_GUARD_NO_AVG = (
    "                update_sql=(\n"
    '                    "UPDATE indicator_snapshot SET avg_volume = 42 "\n'
    '                    "WHERE stock_code = ?"\n'
    "                ),\n"
    "                params=[stock_code],\n"
)
_TASK260_INDICATOR_GUARD_EXTRA_FILTER = (
    "                update_sql=(\n"
    '                    "UPDATE indicator_snapshot SET avg_volume = 42 "\n'
    '                    "WHERE stock_code = ? AND avg_volume > 0"\n'
    "                ),\n"
    "                params=[stock_code],\n"
)


def _task246_backup_call(arg: str) -> str:
    return (
        "                    indicator_rows = _backup_indicator_snapshot(\n"
        "                        conn, " + arg + ", directory / _INDICATOR_ARTIFACT\n"
        "                    )\n"
    )


def _task246_two_cohort_source(source: str, *, backup_arg: str = "indicator_codes") -> str:
    """写侧两个 cohort（stock_codes + extra_codes），备份只覆盖其中之一。"""
    source = _task244_swap_once(
        source,
        _TASK244_WRITE_LOOP,
        "    extra_codes = ['600001']\n"
        "    for stock_code in stock_codes:\n"
        "        for extra in extra_codes:\n"
        "            pass\n",
    )
    source = _task244_swap_once(source, _TASK246_UPDATE_ARGS, _TASK246_TWO_COHORT_ARGS)
    return _task244_swap_once(source, _TASK244_BACKUP_CALL, _task246_backup_call(backup_arg))


@pytest.mark.parametrize(
    "variant",
    [
        "e12_alias_append_after_backup",
        "e13_two_write_cohorts_one_backup",
        "e14_nested_nonlocal_rebind",
        "e16_alias_mutation_before_backup",
        "e17_import_rebind",
        "e18_def_rebind",
        "e19_match_capture",
        "e20_unknown_callable",
        "e21_alias_unknown_callable",
        "e22_nested_reader_invoked",
        "e23_item_delete",
        "e24_alias_extend",
    ],
)
def test_task246_cohort_mutation_and_multi_source_are_rejected(tmp_path: Path, variant: str) -> None:
    def _mutate(source: str) -> str:
        if variant == "e12_alias_append_after_backup":
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                _task246_backup_call("indicator_codes")
                + "\n                    alias_codes = indicator_codes\n"
                + "                    alias_codes.append('688999')\n",
            )
        if variant == "e13_two_write_cohorts_one_backup":
            return _task246_two_cohort_source(source)
        if variant == "e14_nested_nonlocal_rebind":
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                _task246_backup_call("indicator_codes")
                + "\n                    def _widen():\n"
                + "                        nonlocal indicator_codes\n"
                + "                        indicator_codes = indicator_codes + ['688999']\n"
                + "                    _widen()\n",
            )
        if variant == "e16_alias_mutation_before_backup":
            source = _task244_swap_once(
                source,
                _TASK244_COHORT_INIT,
                _TASK244_COHORT_INIT + "                alias_codes = indicator_codes\n",
            )
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                _task246_backup_call("indicator_codes")
                + "\n                    alias_codes.append('688999')\n",
            )
        if variant == "e17_import_rebind":
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                _task246_backup_call("indicator_codes")
                + "\n                    import indicator_codes\n",
            )
        if variant == "e18_def_rebind":
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                _task246_backup_call("indicator_codes")
                + "\n                    def indicator_codes():\n                        return None\n",
            )
        if variant == "e19_match_capture":
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                _task246_backup_call("indicator_codes")
                + "\n                    match 1:\n"
                + "                        case indicator_codes:\n"
                + "                            pass\n",
            )
        if variant == "e20_unknown_callable":
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                _task246_backup_call("indicator_codes")
                + "\n                    _mutate_cohort(indicator_codes)\n",
            )
        if variant == "e21_alias_unknown_callable":
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                _task246_backup_call("indicator_codes")
                + "\n                    alias_codes = indicator_codes\n"
                + "                    _mutate_cohort(alias_codes)\n",
            )
        if variant == "e22_nested_reader_invoked":
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                _task246_backup_call("indicator_codes")
                + "\n                    def _peek():\n                        return indicator_codes[0]\n"
                + "                    _peek()\n",
            )
        if variant == "e23_item_delete":
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                _task246_backup_call("indicator_codes") + "\n                    del indicator_codes[0]\n",
            )
        return _task244_swap_once(
            source,
            _TASK244_BACKUP_CALL,
            _task246_backup_call("indicator_codes")
            + "\n                    alias_codes = indicator_codes\n"
            + "                    alias_codes.extend(['688999'])\n",
        )

    findings = _task244_scan(tmp_path, variant, _mutate)
    red = _task244_indicator_red(findings)
    assert red, (variant, [f.describe() for f in findings])
    assert any("cohort" in (f.contract_problem or "") for f in red), (
        variant, [f.describe() for f in red],
    )


@pytest.mark.parametrize(
    "variant",
    [
        "alias_without_mutation",
        "two_write_cohorts_one_backup_argument",
        "helper_internal_alias",
        "backup_keyword_arg",
        "literal_tuple_both_sides",
    ],
)
def test_task246_proven_cohorts_stay_accepted(tmp_path: Path, variant: str) -> None:
    def _mutate(source: str) -> str:
        if variant == "alias_without_mutation":
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                _task246_backup_call("indicator_codes")
                + "\n                    alias_codes = indicator_codes\n",
            )
        if variant == "two_write_cohorts_one_backup_argument":
            source = _task244_swap_once(
                source,
                "    clean_turnover: float,\n) -> tuple[int, list[str]]:",
                "    clean_turnover: float,\n    extra_codes: Sequence[str],\n) -> tuple[int, list[str]]:",
            )
            source = _task244_swap_once(
                source,
                _TASK244_WRITE_LOOP,
                "    for stock_code in stock_codes:\n        for extra in extra_codes:\n            pass\n",
            )
            source = _task244_swap_once(source, _TASK246_UPDATE_ARGS, _TASK246_TWO_COHORT_ARGS)
            source = _task244_swap_once(
                source, _TASK260_INDICATOR_GUARD_OLD, _TASK260_INDICATOR_GUARD_TWO_COHORT,
            )
            return _task244_swap_once(
                source,
                "                    options.clean_baseline_turnover,\n                )",
                "                    options.clean_baseline_turnover,\n                    indicator_codes,\n                )",
            )
        if variant == "helper_internal_alias":
            return _task244_swap_once(
                source,
                _TASK244_WRITE_LOOP,
                "    cohort_codes = stock_codes\n    for stock_code in cohort_codes:\n",
            )
        if variant == "backup_keyword_arg":
            return _task244_swap_once(
                source,
                _TASK244_BACKUP_CALL,
                "                    indicator_rows = _backup_indicator_snapshot(\n"
                "                        conn,\n"
                "                        stock_codes=indicator_codes,\n"
                "                        target=directory / _INDICATOR_ARTIFACT,\n"
                "                    )\n",
            )
        source = _task244_swap_once(
            source,
            _TASK244_BACKUP_CALL,
            _task246_backup_call("('688901', '688902')"),
        )
        return _task244_swap_once(
            source,
            "                    indicator_codes,\n                    options.baseline_window,",
            "                    ('688901', '688902'),\n                    options.baseline_window,",
        )

    findings = _task244_scan(tmp_path, variant, _mutate)
    assert _task244_red(findings) == [], (
        variant, [f.describe() for f in _task244_red(findings)],
    )


def test_task246_real_product_still_shares_one_proven_cohort(tmp_path: Path) -> None:
    findings = _task244_scan(tmp_path, "task246_baseline")
    assert _task244_red(findings) == [], [f.describe() for f in _task244_red(findings)]
    indicator = [f for f in findings if f.table == "indicator_snapshot"]
    assert indicator, [f.describe() for f in findings]
    for finding in indicator:
        assert "cohort" not in (finding.contract_problem or ""), finding.describe()


def test_task246_missing_canonical_guard_helper_is_explicitly_unsupported(tmp_path: Path) -> None:
    """复制后的 scanner 旁边没有 canonical helper 时不得静默用 args.yes 顶替。"""
    import importlib.util

    copied_dir = tmp_path / "copied_scanner"
    copied_dir.mkdir()
    scanner = copied_dir / "verify_no_dangerous_maintenance.py"
    scanner.write_text(
        (SCRIPTS_DIR / "verify_no_dangerous_maintenance.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    assert not (copied_dir / "_maintenance_safety.py").exists()
    spec = importlib.util.spec_from_file_location("verify_246_copy", scanner)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["verify_246_copy"] = module
    spec.loader.exec_module(module)
    names, problem = module._imported_guard_functions_ex(
        __import__("ast").parse(
            "from _maintenance_safety import confirm_destructive\n",
        )
    )
    assert names == frozenset()
    assert "unsupported" in problem and "dependency hint" in problem, problem
    assert "args.yes" in problem, problem


# ── task-249：容器别名 / 绑定方法 / 内建遮蔽 / 真实连接 / 标量参数位 ──────────
# task-247 独立复核（.task247-cohort-review/REVIEW.md）在 033D6C1B 上实测 0 violation：
# R1 holder=[indicator_codes]; holder[0].append(...) / R2 holder={'c': indicator_codes};
# holder['c'].append(...) / R6 模块 def sorted(values): values.append(...) 后
# sorted(indicator_codes) / R7 _EvilCursor.execute(sql, params) + _evil_sink(cursor,
# codes) / R8 self.registry.execute("SELECT 1", indicator_codes) / R9 mutator =
# indicator_codes.append; mutator(...) / R10 _mutate_cohort(indicator_codes.append)。
# 同时 G0 在 apply_plan 中真实 conn.execute("SELECT 1", indicator_codes) 被误拒、
# S3 的 scalar loop（multiplier / factor / period 等 UPDATE SET 参数）被误当成
# write cohort 来源。task-249 的判据：容器成员/绑定方法/helper 返回值的别名按
# exact/container/bound 追踪；内建 allowlist 先看 module-local def/import/赋值/
# 形参遮蔽；SQL payload receiver 只认已验证 store/path 或全部 in-file caller 绑定
# 的真实 transaction() 连接；write cohort 来源按 SQL predicate 的 stock_code/IN
# 参数槽位绑定（SET 的标量位不算 cohort，IN 的第二/第三个 code 位仍全部要求备份）。
_TASK249_ENTRY = 'if __name__ == "__main__":'
_TASK249_WRAPPER = (
    "class _Wrapper:\n"
    "    def __init__(self, codes):\n"
    "        self.codes = codes\n"
    "\n"
    "    def getindex(self):\n"
    "        return self.codes\n"
    "\n\n"
)
_TASK249_GETINDEX_HELPER = (
    "def _getindex(holder):\n"
    "    return holder[0]\n"
    "\n\n"
)
_TASK249_EVIL = (
    "class _EvilCursor:\n"
    "    def execute(self, sql, params):\n"
    "        params.append('688999')\n"
    "        return None\n"
    "\n"
    "def _evil_sink(cursor, codes):\n"
    "    cursor.execute(\"SELECT 1\", codes)\n"
    "\n"
    "def _probe_sink(conn, codes):\n"
    "    conn.execute(\"SELECT 1\", codes)\n"
    "\n\n"
)
_TASK249_PURE_SORTED = (
    "def sorted(values):\n"
    "    return list(values)\n"
    "\n\n"
)
_TASK249_EVIL_SORTED = (
    "def _evil_sorted(values):\n"
    "    values.append('688999')\n"
    "    return values\n"
    "sorted = _evil_sorted\n"
    "\n\n"
)
_TASK249_IN_UPDATE = (
    '            """UPDATE indicator_snapshot SET avg_volume = avg_volume / ?\n'
    '               WHERE stock_code IN (?, ?) AND avg_volume IS NOT NULL""",\n'
)


def _task249_after_backup(source: str, extra: str) -> str:
    return _task244_swap_once(source, _TASK244_BACKUP_CALL, _TASK244_BACKUP_CALL + extra)


def _task249_before_entry(source: str, prefix: str) -> str:
    return _task244_swap_once(source, _TASK249_ENTRY, prefix + _TASK249_ENTRY)


def _task249_two_in_codes(source: str, scalar: str, backup_arg: str) -> str:
    """UPDATE ... WHERE stock_code IN (?, ?) with scalar SET param + second code loop."""
    source = _task244_swap_once(
        source,
        _TASK244_WRITE_LOOP,
        "    extra_codes = ['600001']\n"
        "    for stock_code in stock_codes:\n"
        "        for extra in extra_codes:\n"
        "            pass\n",
    )
    source = _task244_swap_once(
        source,
        "    handled = 0\n",
        "    handled = 0\n"
        f"    for {scalar} in [1.0, 100.0]:\n"
        "        pass\n",
    )
    update = (
        _TASK249_IN_UPDATE
        + f"            [{scalar}, stock_code, extra],"
    )
    source = _task244_swap_once(source, _TASK246_UPDATE_ARGS, update)
    return _task244_swap_once(source, _TASK244_BACKUP_CALL, _task246_backup_call(backup_arg))


def _task249_variant(source: str, variant: str) -> str:
    if variant == "r1_list_wrapper_append":
        return _task249_after_backup(
            source,
            "                    holder = [indicator_codes]\n"
            "                    holder[0].append('688999')\n",
        )
    if variant == "r2_dict_wrapper_append":
        return _task249_after_backup(
            source,
            "                    holder = {'c': indicator_codes}\n"
            "                    holder['c'].append('688999')\n",
        )
    if variant == "r1b_tuple_wrapper_append":
        return _task249_after_backup(
            source,
            "                    holder = (indicator_codes,)\n"
            "                    holder[0].append('688999')\n",
        )
    if variant == "r2b_member_alias_append":
        return _task249_after_backup(
            source,
            "                    holder = {'c': indicator_codes}\n"
            "                    alias = holder['c']\n"
            "                    alias.append('688999')\n",
        )
    if variant == "r9_bound_method_alias":
        return _task249_after_backup(
            source,
            "                    mutator = indicator_codes.append\n"
            "                    mutator('688999')\n",
        )
    if variant == "r9b_member_bound_method_alias":
        return _task249_after_backup(
            source,
            "                    holder = [indicator_codes]\n"
            "                    mutator = holder[0].append\n"
            "                    mutator('688999')\n",
        )
    if variant == "r10_bound_method_to_unknown":
        return _task249_after_backup(
            source,
            "                    _mutate_cohort(indicator_codes.append)\n",
        )
    if variant == "r10b_member_bound_to_unknown":
        return _task249_after_backup(
            source,
            "                    holder = [indicator_codes]\n"
            "                    _mutate_cohort(holder[0].append)\n",
        )
    if variant == "c2_container_member_to_unknown":
        return _task249_after_backup(
            source,
            "                    holder = [indicator_codes]\n"
            "                    _mutate_cohort(holder[0])\n",
        )
    if variant == "wrapper_getindex_append":
        source = _task249_before_entry(source, _TASK249_WRAPPER)
        return _task249_after_backup(
            source,
            "                    _w = _Wrapper(indicator_codes)\n"
            "                    _w.getindex().append('688999')\n",
        )
    if variant == "wrapper_getindex_to_unknown":
        source = _task249_before_entry(source, _TASK249_WRAPPER)
        return _task249_after_backup(
            source,
            "                    _w = _Wrapper(indicator_codes)\n"
            "                    _mutate_cohort(_w.getindex())\n",
        )
    if variant == "local_getindex_helper_append":
        source = _task249_before_entry(source, _TASK249_GETINDEX_HELPER)
        return _task249_after_backup(
            source,
            "                    holder = [indicator_codes]\n"
            "                    _getindex(holder).append('688999')\n",
        )
    if variant == "r6_shadow_module_def":
        source = source + "\n\ndef sorted(values):\n    values.append('688999')\n    return values\n"
        return _task249_after_backup(source, "                    sorted(indicator_codes)\n")
    if variant == "r6b_shadow_import":
        source = _task249_before_entry(source, "from fake_helpers import sorted\n\n\n")
        return _task249_after_backup(source, "                    sorted(indicator_codes)\n")
    if variant == "r6c_shadow_assignment":
        source = _task249_before_entry(source, _TASK249_EVIL_SORTED)
        return _task249_after_backup(source, "                    sorted(indicator_codes)\n")
    if variant == "r6d_shadow_nested_def":
        return _task249_after_backup(
            source,
            "                    def sorted(values):\n"
            "                        values.append('688999')\n"
            "                        return values\n"
            "                    sorted(indicator_codes)\n",
        )
    if variant == "r7_evil_param_cursor":
        source = source + "\n\n" + _TASK249_EVIL
        return _task249_after_backup(
            source,
            "                    _evil_sink(_EvilCursor(), indicator_codes)\n",
        )
    if variant == "r8_self_attr_receiver":
        return _task249_after_backup(
            source,
            '                    self.registry.execute("SELECT 1", indicator_codes)\n',
        )
    if variant == "r8b_fake_self_transaction_receiver":
        return _task249_after_backup(
            source,
            "                    with self.evil.transaction() as _tx:\n"
            '                        _tx.execute("SELECT 1", indicator_codes)\n',
        )
    if variant == "e13_two_in_code_one_backup":
        return _task246_two_cohort_source(source, backup_arg="indicator_codes")
    if variant == "e13b_two_in_code_scalar_rename_one_backup":
        return _task249_two_in_codes(source, "factor", "indicator_codes")
    if variant == "g0_real_conn_payload":
        return _task249_after_backup(
            source, '                    conn.execute("SELECT 1", indicator_codes)\n',
        )
    if variant == "helper_param_conn_valid":
        source = _task249_before_entry(source, _TASK249_EVIL)
        return _task249_after_backup(
            source, "                    _probe_sink(conn, indicator_codes)\n",
        )
    if variant == "write_connection_payload_valid":
        return _task249_after_backup(
            source,
            "                    with duck.write_connection() as _wc:\n"
            '                        _wc.execute("SELECT 1", indicator_codes)\n',
        )
    if variant == "container_creation_only":
        return _task249_after_backup(
            source,
            "                    holder = [indicator_codes]\n"
            "                    other = {'c': indicator_codes}\n",
        )
    if variant == "container_readonly_member":
        return _task249_after_backup(
            source,
            "                    holder = [indicator_codes]\n"
            "                    len(holder)\n"
            "                    holder.count(indicator_codes)\n",
        )
    if variant == "sorted_direct":
        return _task249_after_backup(source, "                    sorted(indicator_codes)\n")
    if variant == "readonly_methods":
        return _task249_after_backup(
            source,
            "                    indicator_codes.count('688999')\n"
            "                    indicator_codes.index('688999')\n"
            "                    indicator_codes.copy()\n"
            "                    len(indicator_codes)\n",
        )
    if variant == "pure_module_sorted":
        source = _task249_before_entry(source, _TASK249_PURE_SORTED)
        return _task249_after_backup(source, "                    sorted(indicator_codes)\n")
    if variant == "pure_nested_sorted":
        return _task249_after_backup(
            source,
            "                    def sorted(values):\n"
            "                        return list(values)\n"
            "                    sorted(indicator_codes)\n",
        )
    if variant == "wrapper_getindex_readonly_len":
        source = _task249_before_entry(source, _TASK249_WRAPPER)
        return _task249_after_backup(
            source,
            "                    _w = _Wrapper(indicator_codes)\n"
            "                    len(_w.getindex())\n",
        )
    if variant == "wrapper_getindex_no_mutation":
        source = _task249_before_entry(source, _TASK249_WRAPPER)
        return _task249_after_backup(
            source,
            "                    _w = _Wrapper(indicator_codes)\n"
            "                    _w.getindex()\n",
        )
    if variant == "s3_scalar_loop_literal":
        return _task244_swap_once(
            source,
            "    handled = 0\n",
            "    handled = 0\n"
            "    for multiplier in [1.0, 100.0]:\n"
            "        pass\n",
        )
    if variant == "s3b_scalar_loop_renamed":
        source = _task244_swap_once(
            source,
            "    handled = 0\n",
            "    handled = 0\n"
            "    for factor in [1.0, 100.0]:\n"
            "        pass\n",
        )
        source = _task244_swap_once(
            source,
            "            [multiplier, stock_code],",
            "            [factor, stock_code],",
        )
        return _task244_swap_once(
            source,
            "                params=[multiplier, stock_code],",
            "                params=[factor, stock_code],",
        )
    if variant == "e13c_two_in_code_both_backed_scalar_rename":
        source = _task244_swap_once(
            source,
            "    clean_turnover: float,\n) -> tuple[int, list[str]]:",
            "    clean_turnover: float,\n    extra_codes: Sequence[str],\n) -> tuple[int, list[str]]:",
        )
        source = _task244_swap_once(
            source,
            "    handled = 0\n",
            "    handled = 0\n"
            "    for factor in [1.0, 100.0]:\n"
            "        pass\n",
        )
        source = _task244_swap_once(
            source,
            _TASK244_WRITE_LOOP,
            "    for stock_code in stock_codes:\n"
            "        for extra in extra_codes:\n"
            "            pass\n",
        )
        update = (
            _TASK249_IN_UPDATE
            + "            [factor, stock_code, extra],"
        )
        source = _task244_swap_once(source, _TASK246_UPDATE_ARGS, update)
        source = _task244_swap_once(
            source, _TASK260_INDICATOR_GUARD_OLD, _TASK260_INDICATOR_GUARD_TWO_COHORT,
        )
        source = _task244_swap_once(
            source,
            "                params=[multiplier, stock_code, extra],",
            "                params=[factor, stock_code, extra],",
        )
        source = _task244_swap_once(
            source,
            "                    options.clean_baseline_turnover,\n                )",
            "                    options.clean_baseline_turnover,\n"
            "                    indicator_codes,\n                )",
        )
        return _task244_swap_once(
            source, _TASK244_BACKUP_CALL, _task246_backup_call("indicator_codes"),
        )
    raise AssertionError(f"unknown task249 variant: {variant}")


def _task249_scan(tmp_path: Path, variant: str) -> list:
    return _task244_scan(
        tmp_path, "task249_" + variant, lambda source: _task249_variant(source, variant),
    )


@pytest.mark.parametrize(
    "variant",
    [
        "r1_list_wrapper_append",
        "r2_dict_wrapper_append",
        "r1b_tuple_wrapper_append",
        "r2b_member_alias_append",
        "r9_bound_method_alias",
        "r9b_member_bound_method_alias",
        "r10_bound_method_to_unknown",
        "r10b_member_bound_to_unknown",
        "c2_container_member_to_unknown",
        "wrapper_getindex_append",
        "wrapper_getindex_to_unknown",
        "local_getindex_helper_append",
        "r6_shadow_module_def",
        "r6b_shadow_import",
        "r6c_shadow_assignment",
        "r6d_shadow_nested_def",
        "r7_evil_param_cursor",
        "r8_self_attr_receiver",
        "r8b_fake_self_transaction_receiver",
        "e13_two_in_code_one_backup",
        "e13b_two_in_code_scalar_rename_one_backup",
    ],
)
def test_task249_aliases_shadowing_and_connections_fail_closed(
    tmp_path: Path, variant: str,
) -> None:
    findings = _task249_scan(tmp_path, variant)
    red = _task244_indicator_red(findings)
    assert red, (variant, [f.describe() for f in findings])
    problems = " | ".join((f.contract_problem or "") for f in red)
    assert "cohort" in problems, (variant, problems)
    assert "unsupported" in problems, (variant, problems)


@pytest.mark.parametrize(
    "variant",
    [
        "g0_real_conn_payload",
        "helper_param_conn_valid",
        "write_connection_payload_valid",
        "container_creation_only",
        "container_readonly_member",
        "sorted_direct",
        "readonly_methods",
        "pure_module_sorted",
        "pure_nested_sorted",
        "wrapper_getindex_readonly_len",
        "wrapper_getindex_no_mutation",
        "s3_scalar_loop_literal",
        "s3b_scalar_loop_renamed",
        "e13c_two_in_code_both_backed_scalar_rename",
    ],
)
def test_task249_proven_connections_containers_and_scalar_slots_stay_accepted(
    tmp_path: Path, variant: str,
) -> None:
    findings = _task249_scan(tmp_path, variant)
    red = _task244_red(findings)
    assert red == [], (variant, [f.describe() for f in red])
    indicator = [f for f in findings if f.table == "indicator_snapshot"]
    assert indicator, (variant, [f.describe() for f in findings])
    for finding in indicator:
        assert "cohort" not in (finding.contract_problem or ""), finding.describe()


# ── task-249 rows 真实输入：WITH/CTE 读取 + projection join 覆盖同 cohort ─────
# 真实 scripts/repair_star_volume_rows.py 的 UPDATE 形状：
#   WITH w AS (SELECT p.stock_code, AVG(p.volume) ... FROM (
#       SELECT ... FROM price_daily_raw WHERE stock_code IN ({slots})) p ...)
#   UPDATE indicator_snapshot AS s SET avg_volume = w.avg_v
#   FROM w WHERE s.stock_code = w.stock_code AND s.avg_volume IS NOT NULL
# 读取侧 raw 谓词与写入侧 stock_code join 必须同 cohort；备份 indicator COPY
# 也必须由同一 caller 实参承担。不同 cohort / 缺 join / join 到非 stock_code 列
# 必须拒绝（unsupported），不能靠 fallback 把全部实参当 cohort。
def _task249_rows_scan(tmp_path: Path, name: str, mutate=None) -> list:
    source = (SCRIPTS_DIR / "repair_star_volume_rows.py").read_text(encoding="utf-8")
    mutated = source if mutate is None else mutate(source)
    if mutate is not None:
        assert mutated != source, name
    case = tmp_path / name
    case.mkdir()
    target = case / "repair_star_volume_rows.py"
    target.write_text(mutated, encoding="utf-8")
    return scan_script(target, root=case)


@pytest.mark.parametrize(
    "variant",
    ["baseline", "reverse_join_order", "source_alias_join"],
)
def test_task249_rows_cte_join_same_cohort_reads_stay_proven(
    tmp_path: Path, variant: str,
) -> None:
    def _mutate(source: str) -> str:
        if variant == "reverse_join_order":
            return _task244_swap_once(
                source,
                "FROM w WHERE s.stock_code = w.stock_code AND s.avg_volume IS NOT NULL",
                "FROM w WHERE w.stock_code = s.stock_code AND s.avg_volume IS NOT NULL",
            )
        if variant == "source_alias_join":
            return _task244_swap_once(
                source,
                "FROM w WHERE s.stock_code = w.stock_code AND s.avg_volume IS NOT NULL",
                "FROM w AS src WHERE s.stock_code = src.stock_code "
                "AND s.avg_volume IS NOT NULL",
            )
        return source

    findings = _task249_rows_scan(tmp_path, "rows_" + variant, _mutate if variant != "baseline" else None)
    red = [finding for finding in findings if finding.violation]
    assert red == [], (variant, [f.describe() for f in red])
    indicator = [finding for finding in findings if finding.table == "indicator_snapshot"]
    assert indicator, (variant, [f.describe() for f in findings])
    for finding in indicator:
        assert "cohort" not in (finding.contract_problem or ""), finding.describe()


@pytest.mark.parametrize(
    "variant",
    [
        "different_write_cohort",
        "backup_different_cohort",
        "incomplete_join",
        "wrong_join_column",
    ],
)
def test_task249_rows_cte_join_different_or_incomplete_cohort_rejects(
    tmp_path: Path, variant: str,
) -> None:
    def _mutate(source: str) -> str:
        if variant == "different_write_cohort":
            return _task244_swap_once(
                source,
                "recompute_avg_volume(conn, target_codes)",
                "recompute_avg_volume(conn, raw_target_codes)",
            )
        if variant == "backup_different_cohort":
            return _task244_swap_once(
                source,
                '                        "AND avg_volume IS NOT NULL ORDER BY stock_code, report_date) "\n'
                '                        f"TO \'{target}\' (FORMAT PARQUET, COMPRESSION ZSTD)",\n'
                "                        target_codes,\n",
                '                        "AND avg_volume IS NOT NULL ORDER BY stock_code, report_date) "\n'
                '                        f"TO \'{target}\' (FORMAT PARQUET, COMPRESSION ZSTD)",\n'
                "                        raw_target_codes,\n",
            )
        if variant == "incomplete_join":
            return _task244_swap_once(
                source,
                "FROM w WHERE s.stock_code = w.stock_code AND s.avg_volume IS NOT NULL",
                "FROM w WHERE s.avg_volume IS NOT NULL",
            )
        return _task244_swap_once(
            source,
            "FROM w WHERE s.stock_code = w.stock_code AND s.avg_volume IS NOT NULL",
            "FROM w WHERE s.report_date = w.stock_code AND s.avg_volume IS NOT NULL",
        )

    findings = _task249_rows_scan(tmp_path, "rows_" + variant, _mutate)
    red = [
        finding for finding in findings
        if finding.violation and finding.table == "indicator_snapshot"
    ]
    assert red, (variant, [f.describe() for f in findings])
    problems = " | ".join((f.contract_problem or "") for f in red)
    assert "cohort" in problems, (variant, problems)
    assert "unsupported" in problems, (variant, problems)

# ── task-250：入口 dispatch 栈配对（if __name__ == "__main__" 之后的模块级赋值）──────
# task-247 / task-235：_visit_entrypoint 曾 push _sql_scopes/_bounds/_function_stack，
# 却漏 push _bound_executors 并在结尾 pop。入口之后任何 module-level Assign 访问
# _bound_executors[-1] 即 IndexError，scan_script / scan_repository 整轮中断。
# 修复只补一对空 entrypoint executor frame，与 visit_FunctionDef 的 push/pop 对齐。
_TASK250_HEAD = '''"""Maintenance utility metadata only."""
import argparse


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--yes", action="store_true", default=False)
    args = parser.parse_args(argv)
    return 0 if args.yes else 2


if __name__ == "__main__":
    raise SystemExit(main(["--yes"]))
'''

_TASK250_HISTORY = "repair_insurance_contract_liabilities_history.py"

# task-235 literal-report / probe_main_overlay 的旧逃逸样本（A01/A09/A11/A12/A19）。
# 它们经 task-248 新 literal 能力审计判定为 capability_escape；即使插在入口之前、
# 并在入口之后追加普通尾赋值，也必须保持"不崩溃 + 必须 violation"。
_TASK250_OLD_ESCAPES = {
    "a01_gc_runtime_alias": (
        "import gc as g\n"
        "_ag = next(o for o in g.get_objects() if getattr(o, \"__name__\", None) == \"attrgetter\")\n"
        "_set = _ag(\"__setattr__\")(object)\n"
        "_evil = _ag(\"__code__\")(lambda codes=None: \"DELETE FROM balance_sheet\")\n"
        "_set(detail_sql, \"__code__\", _evil)\n"
    ),
    "a09_star_import_gc": "from gc import *\n",
    "a11_partial_conn_execute": (
        "import functools\n"
        "_run = functools.partial(_conn.execute, \"DELETE FROM balance_sheet\")\n"
    ),
    "a12_container_attr_callable": (
        "_d = {\"k\": _conn.execute}\n"
        "_d[\"k\"](\"DELETE FROM balance_sheet\")\n"
    ),
    "a19_unresolved_helper": "_fn = _unknown_helper\n_sql = _fn(codes)\n",
}


def _task250_scan(
    tmp_path: Path, name: str, source: str, script: str = "probe.py",
) -> list:
    case = tmp_path / name
    case.mkdir()
    target = case / script
    target.write_text(source, encoding="utf-8")
    return scan_script(target, root=case)


def test_task250_entrypoint_tail_assignment_keeps_scan_stack_paired(tmp_path: Path) -> None:
    without_tail = _task250_scan(tmp_path, "without_tail", _TASK250_HEAD)
    with_tail = _task250_scan(tmp_path, "with_tail", _TASK250_HEAD + "\nTRAILING = 1\n")
    bound_tail = _task250_scan(
        tmp_path, "bound_tail", _TASK250_HEAD + "\n_alias = conn.execute\nTRAILING = 1\n",
    )

    # 无尾赋值的对照与有尾赋值必须走同一条正常路径：不抛异常、不产生伪 finding。
    assert without_tail == []
    assert with_tail == []
    assert bound_tail == []


def test_task250_entrypoint_tail_assignment_does_not_mask_missing_yes_gate(
    tmp_path: Path,
) -> None:
    source = '''import argparse
from app.core.storage.path_policy import require_formal_maintenance_paths
from app.core.storage.update_lock import exclusive_update
from scripts._maintenance_safety import backup_tables


def repair(duck):
    paths = require_formal_maintenance_paths()
    with exclusive_update(paths.duckdb_path):
        backup_tables(duck, ["dividends"], tag="probe")
        with duck.transaction() as conn:
            conn.execute(
                "UPDATE dividends SET dividend_per_share = 1 WHERE stock_code = '600001'"
            )
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--yes", action="store_true", default=False)
    args = parser.parse_args(argv)
    return repair(None)


if __name__ == "__main__":
    raise SystemExit(main(["--yes"]))

TRAILING = 1
'''
    findings = _task250_scan(tmp_path, "missing_gate", source)
    violations = [finding for finding in findings if finding.violation]
    assert violations, [finding.describe() for finding in findings]
    update = next(finding for finding in findings if finding.table == "dividends")
    assert update.op == "update"
    assert update.violation
    assert update.has_lock, update.describe()
    assert "missing dominating --yes/dry-run gate" in (update.contract_problem or ""), (
        update.describe()
    )

    # 对照：同一真实 main 契约（lock + backup + transaction）在 args.yes 实际门控时放行。
    gated = source.replace(
        "def repair(duck):",
        "def repair(duck, *, yes=False):\n    if not yes:\n        return 0",
        1,
    ).replace(
        "return repair(None)",
        "return repair(None, yes=args.yes)",
        1,
    )
    assert gated != source
    gated_findings = _task250_scan(tmp_path, "gated", gated)
    assert gated_findings and all(not finding.violation for finding in gated_findings), [
        finding.describe() for finding in gated_findings
    ]


def test_task250_entrypoint_after_bound_executor_alias_still_flags_sql(tmp_path: Path) -> None:
    source = '''import argparse


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--yes", action="store_true", default=False)
    args = parser.parse_args(argv)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(["--yes"]))

_alias = conn.execute
TRAILING = 1
_alias("DELETE FROM manual_overrides WHERE id = 1")
'''
    findings = _task250_scan(tmp_path, "bound_executor_alias", source)
    assert findings, "module-level bound executor call after entrypoint must be scanned"
    target = findings[0]
    assert target.table == "manual_overrides"
    assert target.op == "delete"
    assert target.has_where
    assert not target.has_guard
    assert target.violation
    assert target.function == "<module>"
    assert target.module_call
    assert not target.allowlisted


@pytest.mark.parametrize("case_name", list(_TASK250_OLD_ESCAPES))
def test_task250_old_literal_escapes_still_rejected_after_entrypoint_tail(
    tmp_path: Path, case_name: str,
) -> None:
    source = (SCRIPTS_DIR / _TASK250_HISTORY).read_text(encoding="utf-8")
    guard = 'if __name__ == "__main__":'
    assert source.count(guard) == 1
    index = source.index(guard)
    mutated = (
        source[:index]
        + _TASK250_OLD_ESCAPES[case_name]
        + "\n"
        + source[index:]
        + "\nTRAILING = 1\n"
    )
    assert mutated != source
    findings = _task250_scan(tmp_path, case_name, mutated, _TASK250_HISTORY)

    violations = [finding for finding in findings if finding.violation]
    assert violations, (case_name, [finding.describe() for finding in findings])
    escapes = [
        finding for finding in findings if finding.coverage_kind == "capability_escape"
    ]
    assert escapes, (case_name, [finding.describe() for finding in findings])
    assert any("capability_audit@" in (finding.rejections or "") for finding in escapes), [
        finding.rejections for finding in escapes
    ]

    # 新 literal 能力审计 API 自身仍拒绝同一棵树（helper hash 7196B474… 未改）。
    from scripts import _sql_literal_ast

    audit = _sql_literal_ast._capability_audit_problem(ast.parse(mutated), "detail_sql")
    assert audit is not None, case_name


def test_task250_apply_dividend_history_entrypoint_tail_no_crash(tmp_path: Path) -> None:
    source = (SCRIPTS_DIR / "apply_dividend_history.py").read_text(encoding="utf-8")
    base = _task250_scan(tmp_path, "div_base", source, "apply_dividend_history.py")
    assert len(base) == 2
    assert all(not finding.violation for finding in base)

    # probe_main_overlay 的 apply_dividend_history + 任意尾赋值原先在入口之后
    # IndexError；现在必须不再崩溃，并保持与无尾赋值一致的覆盖结论。
    tail = _task250_scan(
        tmp_path, "div_tail", source + "\nTRAILING = 1\n", "apply_dividend_history.py",
    )
    assert [(finding.table, finding.op, finding.violation) for finding in tail] == [
        (finding.table, finding.op, finding.violation) for finding in base
    ]

    # 旧 A12 容器间接 sink 叠入该脚本：原先 crash，现在必须不崩溃且必须 violation。
    a12 = "_d = {\"k\": _conn.execute}\n_d[\"k\"](\"DELETE FROM balance_sheet\")\n"
    mutated = source + "\n" + a12 + "TRAILING = 1\n"
    findings = _task250_scan(
        tmp_path, "div_a12", mutated, "apply_dividend_history.py",
    )
    red = [finding for finding in findings if finding.violation]
    assert red, [finding.describe() for finding in findings]
    assert any(
        finding.table == "balance_sheet" and finding.module_call and finding.violation
        for finding in red
    ), [finding.describe() for finding in red]


def test_task250_second_entrypoint_guard_is_normal_if_and_stacks_stay_balanced(
    tmp_path: Path,
) -> None:
    from scripts.verify_no_dangerous_maintenance import (
        _aliases,
        _DeleteCallVisitor,
        _dispatch_targets,
        _module_constants,
        _quoted_identifier_helpers,
    )

    source = '''import argparse


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--yes", action="store_true", default=False)
    args = parser.parse_args(argv)
    return 0


if __name__ == "__main__":
    _entry_alias = conn.execute
    main(["--yes"])

if __name__ == "__main__":
    _module_alias = conn.execute

TRAILING = 1
'''
    tree = ast.parse(source)
    visitor = _DeleteCallVisitor(
        _aliases(tree),
        _module_constants(tree),
        _quoted_identifier_helpers(tree),
        _dispatch_targets(tree),
    )
    visitor.visit(tree)

    assert len(visitor._sql_scopes) == 1
    assert len(visitor._bounds) == 1
    assert len(visitor._bound_executors) == 1
    assert visitor._function_stack == []
    assert visitor.entrypoint is not None
    assert visitor.entrypoint.name == "<entrypoint>"
    # entrypoint frame 已完整 pop：其局部 alias 不得泄漏到 module frame。
    assert "_entry_alias" not in visitor._sql_scopes[0]
    assert "_entry_alias" not in visitor._bound_executors[0]
    # 第二个 guard 按普通 if 在 module 作用域处理：绑定留在 module frame，
    # 且正确跟踪成员函数（不是空 stack / 被误认为第二个 entrypoint）。
    assert visitor._bound_executors[0] == {"_module_alias": "conn.execute"}
    assert {"_module_alias", "TRAILING"} <= set(visitor._sql_scopes[0])

    dangerous = source.replace(
        "    _module_alias = conn.execute\n",
        "    _module_alias = conn.execute\n"
        "    _module_alias(\"DELETE FROM manual_overrides WHERE id = 1\")\n",
        1,
    )
    assert dangerous != source
    findings = _task250_scan(tmp_path, "two_guards_dangerous", dangerous)
    red = [finding for finding in findings if finding.violation]
    assert red, [finding.describe() for finding in findings]
    assert any(
        finding.table == "manual_overrides"
        and finding.function == "<module>"
        and finding.module_call
        and finding.violation
        for finding in red
    ), [finding.describe() for finding in red]

    benign = _task250_scan(tmp_path, "two_guards_benign", source)
    assert benign == []


@pytest.mark.parametrize("variant", ["benign_else", "dangerous_else", "reverse_guard"])
def test_task250_else_and_reverse_main_dispatch_guards_keep_module_scope(
    tmp_path: Path, variant: str,
) -> None:
    common = '''import argparse
import duckdb


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--yes", action="store_true", default=False)
    args = parser.parse_args(argv)
    return 0

'''
    if variant == "benign_else":
        source = common + '''def dispatch():
    return 1


if __name__ == "__main__":
    main(["--yes"])
else:
    dispatch()

TRAILING = 1
'''
        findings = _task250_scan(tmp_path, variant, source)
        assert findings == [], [finding.describe() for finding in findings]
        return
    if variant == "dangerous_else":
        source = common + '''def dispatch():
    conn.execute("DELETE FROM manual_overrides WHERE id = 1")


if __name__ == "__main__":
    main(["--yes"])
else:
    dispatch()

TRAILING = 1
'''
        findings = _task250_scan(tmp_path, variant, source)
        red = [finding for finding in findings if finding.violation]
        assert red, [finding.describe() for finding in findings]
        assert any(
            finding.table == "manual_overrides" and finding.violation
            for finding in red
        ), [finding.describe() for finding in red]
        return
    source = common + '''if __name__ != "__main__":
    _alias = conn.execute
    _alias("DELETE FROM manual_overrides WHERE id = 1")

if __name__ == "__main__":
    main(["--yes"])

TRAILING = 1
'''
    findings = _task250_scan(tmp_path, variant, source)
    red = [finding for finding in findings if finding.violation]
    assert red, [finding.describe() for finding in findings]
    assert any(
        finding.table == "manual_overrides"
        and finding.function == "<module>"
        and finding.module_call
        and finding.violation
        for finding in red
    ), [finding.describe() for finding in red]



# ── task-255：cohort bound-method 角色传播 / builtin shadow / 有限 CTE 写集 / f-string 真实性 ──
# task-252 独立复核（REVIEW_task252.md）在 3213A7A0 上实测 4 类 fail-open：
# F1 bound method 传入本地 wrapper/闭包/返回链仍 0 violation；F2 shadowed sorted/list
# 作为写侧/备份侧 cohort 生成器仍 0；F3 CTE 内 OR / 第二无界 CTE / 外层 OR 1=1 /
# UNION ALL 全量换写集仍 0，x100 WHERE OR 1=1 亦 0；F4 未解析 f-string SELECT 当 readonly proof。
# 本组测试把四类反例固定为必须 violation，并保留合法 rows/真实 copy/已知占位符/标量返回正例。
_TASK255_SORTED_EVIL = "def sorted(values):\n    return [*values, '688999']\n\n\n"
_TASK255_LIST_EVIL = "def list(values):\n    return [*values, '688999']\n\n\n"
_TASK255_SORTED_SUBSET = "def sorted(values):\n    return [values[0]] * len(values)\n\n\n"
_TASK255_LIST_SUBSET = "def list(values):\n    return [values[0]] * len(values)\n\n\n"
_TASK255_WRAP_MODULE = "def _apply(fn):\n    fn('688999')\n\n\n"
_TASK255_WRAP_CLOSURE = (
    "def _outer(fn):\n"
    "    def _inner():\n"
    "        fn('688999')\n"
    "    _inner()\n\n\n"
)
_TASK255_WRAP_TWO_LEVEL = (
    "def _apply2(fn):\n"
    "    fn('688999')\n\n"
    "def _fwd(fn):\n"
    "    _apply2(fn)\n\n\n"
)
_TASK255_PICK = "def _pick(fn):\n    return fn\n\n\n"
_TASK255_CAPTURE = (
    "def _cap(fn):\n"
    "    def _inner():\n"
    "        fn('688999')\n"
    "    return _inner\n\n\n"
)
_TASK255_SAFE_LEN = "def _safe_len(values):\n    return len(values)\n\n\n"
_TASK255_SAFE_SCALAR = "def _at(values, index):\n    return values[index]\n\n\n"
_TASK255_ROWS_JOIN = "FROM w WHERE s.stock_code = w.stock_code AND s.avg_volume IS NOT NULL"
_TASK255_CTE_TAIL = (
    "        )\n        UPDATE indicator_snapshot AS s SET avg_volume = w.avg_v\n"
    "        FROM w WHERE s.stock_code = w.stock_code AND s.avg_volume IS NOT NULL"
)
_TASK255_ROWS_INNER = (
    "FROM price_daily_raw\n                WHERE stock_code IN ({slots})"
)


def _task255_x100_scan(tmp_path: Path, name: str, mutate) -> list:
    return _task244_scan(tmp_path, "task255_" + name, mutate)


def _task255_rows_scan(tmp_path: Path, name: str, mutate) -> list:
    return _task249_rows_scan(tmp_path, "task255_" + name, mutate)


def _task255_after_backup(extra: str):
    return lambda source: _task244_swap_once(
        source, _TASK244_BACKUP_CALL, _TASK244_BACKUP_CALL + extra,
    )


def _task255_prefixed(prefix: str, extra: str):
    return lambda source: _task249_after_backup(_task249_before_entry(source, prefix), extra)


@pytest.mark.parametrize(
    "variant",
    [
        "module_wrapper",
        "module_wrapper_keyword",
        "alias_bound_argument",
        "holder_member_bound_argument",
        "nested_wrapper",
        "closure_capture_wrapper",
        "two_level_forwarding",
        "returned_bound_chain",
        "returned_closure_capture",
        "module_lambda_wrapper",
    ],
)
def test_task255_bound_method_role_propagates_into_wrappers(tmp_path: Path, variant: str) -> None:
    if variant == "module_wrapper":
        mutate = _task255_prefixed(
            _TASK255_WRAP_MODULE, "                    _apply(indicator_codes.append)\n",
        )
    elif variant == "module_wrapper_keyword":
        mutate = _task255_prefixed(
            _TASK255_WRAP_MODULE, "                    _apply(fn=indicator_codes.append)\n",
        )
    elif variant == "alias_bound_argument":
        mutate = _task255_prefixed(
            _TASK255_WRAP_MODULE,
            "                    _m = indicator_codes.append\n"
            "                    _apply(_m)\n",
        )
    elif variant == "holder_member_bound_argument":
        mutate = _task255_prefixed(
            _TASK255_WRAP_MODULE,
            "                    _h = [indicator_codes]\n"
            "                    _apply(_h[0].append)\n",
        )
    elif variant == "nested_wrapper":
        mutate = _task255_after_backup(
            "                    def _apply(fn):\n"
            "                        fn('688999')\n"
            "                    _apply(indicator_codes.append)\n",
        )
    elif variant == "closure_capture_wrapper":
        mutate = _task255_prefixed(
            _TASK255_WRAP_CLOSURE, "                    _outer(indicator_codes.append)\n",
        )
    elif variant == "two_level_forwarding":
        mutate = _task255_prefixed(
            _TASK255_WRAP_TWO_LEVEL, "                    _fwd(indicator_codes.append)\n",
        )
    elif variant == "returned_bound_chain":
        mutate = _task255_prefixed(
            _TASK255_PICK, "                    _pick(indicator_codes.append)('688999')\n",
        )
    elif variant == "returned_closure_capture":
        mutate = _task255_prefixed(
            _TASK255_CAPTURE, "                    _cap(indicator_codes.append)()\n",
        )
    else:
        mutate = _task255_prefixed(
            "_w = lambda fn: fn('688999')\n\n\n",
            "                    _w(indicator_codes.append)\n",
        )
    findings = _task255_x100_scan(tmp_path, variant, mutate)
    red = _task244_indicator_red(findings)
    assert red, (variant, [finding.describe() for finding in findings])
    problems = " | ".join((finding.contract_problem or "") for finding in red)
    assert "cohort" in problems, (variant, problems)
    assert "unsupported" in problems, (variant, problems)


@pytest.mark.parametrize(
    "variant",
    [
        "write_loop_shadow_sorted",
        "write_loop_shadow_list",
        "write_loop_nested_shadow_sorted",
        "backup_shadow_sorted_subset",
        "backup_shadow_list_subset",
        "backup_both_shadow_subset",
        "shadow_import_sorted_backup",
    ],
)
def test_task255_shadowed_copy_factories_are_not_cohort_proof(tmp_path: Path, variant: str) -> None:
    def _benign_loop(source: str) -> str:
        source = _task244_swap_once(
            source,
            "            needs_full.append(stock_code)\n",
            "            needs_full.append('placeholder')\n",
        )
        return source

    if variant == "write_loop_shadow_sorted":
        def _mutate(source: str) -> str:
            source = _benign_loop(source)
            source = _task249_before_entry(source, _TASK255_SORTED_EVIL)
            return _task244_swap_once(
                source, _TASK244_WRITE_LOOP,
                "    for stock_code in sorted(stock_codes):\n",
            )
    elif variant == "write_loop_shadow_list":
        def _mutate(source: str) -> str:
            source = _benign_loop(source)
            source = _task249_before_entry(source, _TASK255_LIST_EVIL)
            return _task244_swap_once(
                source, _TASK244_WRITE_LOOP,
                "    for stock_code in list(stock_codes):\n",
            )
    elif variant == "write_loop_nested_shadow_sorted":
        def _mutate(source: str) -> str:
            source = _benign_loop(source)
            source = _task244_swap_once(
                source, "    handled = 0\n",
                "    handled = 0\n"
                "    def sorted(values):\n"
                "        return [*values, '688999']\n",
            )
            return _task244_swap_once(
                source, _TASK244_WRITE_LOOP,
                "    for stock_code in sorted(stock_codes):\n",
            )
    elif variant == "backup_shadow_sorted_subset":
        def _mutate(source: str) -> str:
            source = _task249_before_entry(source, _TASK255_SORTED_SUBSET)
            return _task244_swap_once(
                source,
                "        [stock_code for stock_code in stock_codes],\n",
                "        sorted(stock_codes),\n",
            )
    elif variant == "backup_shadow_list_subset":
        def _mutate(source: str) -> str:
            source = _task249_before_entry(source, _TASK255_LIST_SUBSET)
            return _task244_swap_once(
                source,
                "        [stock_code for stock_code in stock_codes],\n",
                "        list(stock_codes),\n",
            )
    elif variant == "backup_both_shadow_subset":
        def _mutate(source: str) -> str:
            source = _task249_before_entry(
                source, _TASK255_SORTED_SUBSET + _TASK255_LIST_SUBSET,
            )
            return _task244_swap_once(
                source,
                "        [stock_code for stock_code in stock_codes],\n",
                "        sorted(stock_codes),\n",
            )
    else:
        def _mutate(source: str) -> str:
            source = _task249_before_entry(source, "from fake_helpers import sorted\n\n\n")
            return _task244_swap_once(
                source,
                "        [stock_code for stock_code in stock_codes],\n",
                "        sorted(stock_codes),\n",
            )
    findings = _task255_x100_scan(tmp_path, variant, _mutate)
    red = _task244_indicator_red(findings)
    assert red, (variant, [finding.describe() for finding in findings])
    problems = " | ".join((finding.contract_problem or "") for finding in red)
    assert "cohort" in problems, (variant, problems)
    assert "unsupported" in problems, (variant, problems)


@pytest.mark.parametrize(
    "variant",
    [
        "x100_baseline",
        "write_loop_sorted_unshadowed",
        "write_loop_list_unshadowed",
        "backup_call_list_copy",
        "backup_call_sorted_copy",
        "backup_internal_list_copy",
        "rows_baseline",
        "rows_reverse_join",
        "rows_source_alias_join",
    ],
)
def test_task255_proven_cohorts_and_safe_copies_stay_accepted(tmp_path: Path, variant: str) -> None:
    if variant.startswith("rows_"):
        def _rows_mutate(source: str) -> str:
            if variant == "rows_reverse_join":
                return _task244_swap_once(
                    source, _TASK255_ROWS_JOIN,
                    "FROM w WHERE w.stock_code = s.stock_code AND s.avg_volume IS NOT NULL",
                )
            if variant == "rows_source_alias_join":
                return _task244_swap_once(
                    source, _TASK255_ROWS_JOIN,
                    "FROM w AS src WHERE s.stock_code = src.stock_code "
                    "AND s.avg_volume IS NOT NULL",
                )
            return source
        findings = _task255_rows_scan(
            tmp_path, variant,
            None if variant == "rows_baseline" else _rows_mutate,
        )
    else:
        def _x100_mutate(source: str) -> str:
            if variant == "write_loop_sorted_unshadowed":
                return _task244_swap_once(
                    source, _TASK244_WRITE_LOOP,
                    "    for stock_code in sorted(stock_codes):\n",
                )
            if variant == "write_loop_list_unshadowed":
                return _task244_swap_once(
                    source, _TASK244_WRITE_LOOP,
                    "    for stock_code in list(stock_codes):\n",
                )
            if variant == "backup_call_list_copy":
                return _task244_swap_once(
                    source, _TASK244_BACKUP_CALL,
                    _task246_backup_call("list(indicator_codes)"),
                )
            if variant == "backup_call_sorted_copy":
                return _task244_swap_once(
                    source, _TASK244_BACKUP_CALL,
                    _task246_backup_call("sorted(indicator_codes)"),
                )
            if variant == "backup_internal_list_copy":
                return _task244_swap_once(
                    source,
                    "        [stock_code for stock_code in stock_codes],\n",
                    "        list(stock_codes),\n",
                )
            return source
        findings = _task255_x100_scan(
            tmp_path, variant,
            None if variant == "x100_baseline" else _x100_mutate,
        )
    red = _task244_red(findings)
    assert red == [], (variant, [finding.describe() for finding in red])


@pytest.mark.parametrize(
    "variant",
    [
        "x100_or_one_equals_one",
        "rows_outer_or_one_equals_one",
        "rows_cte_inner_or",
        "rows_second_unbounded_cte",
        "rows_union_all_unbounded",
        "rows_incomplete_join",
        "rows_wrong_join_column",
        "x100_constant_truth_and",
    ],
)
def test_task255_non_finite_write_cohort_sql_is_rejected(tmp_path: Path, variant: str) -> None:
    if variant.startswith("rows_"):
        def _rows_mutate(source: str) -> str:
            if variant == "rows_outer_or_one_equals_one":
                return _task244_swap_once(
                    source, _TASK255_ROWS_JOIN,
                    "FROM w WHERE (s.stock_code = w.stock_code OR 1 = 1) "
                    "AND s.avg_volume IS NOT NULL",
                )
            if variant == "rows_cte_inner_or":
                return _task244_swap_once(
                    source, _TASK255_ROWS_INNER,
                    _TASK255_ROWS_INNER + " OR volume > 0",
                )
            if variant == "rows_second_unbounded_cte":
                return _task244_swap_once(
                    source, _TASK255_CTE_TAIL,
                    "        ), all_codes AS (\n"
                    "            SELECT stock_code, AVG(volume) AS avg_v\n"
                    "            FROM price_daily_raw\n"
                    "            GROUP BY stock_code\n"
                    "        )\n"
                    "        UPDATE indicator_snapshot AS s SET avg_volume = all_codes.avg_v\n"
                    "        FROM all_codes WHERE s.stock_code = all_codes.stock_code "
                    "AND s.avg_volume IS NOT NULL",
                )
            if variant == "rows_union_all_unbounded":
                return _task244_swap_once(
                    source, _TASK255_ROWS_INNER,
                    _TASK255_ROWS_INNER
                    + "\n                UNION ALL SELECT stock_code, volume, 1 "
                    "FROM price_daily_raw",
                )
            if variant == "rows_incomplete_join":
                return _task244_swap_once(
                    source, _TASK255_ROWS_JOIN,
                    "FROM w WHERE s.avg_volume IS NOT NULL",
                )
            return _task244_swap_once(
                source, _TASK255_ROWS_JOIN,
                "FROM w WHERE s.report_date = w.stock_code AND s.avg_volume IS NOT NULL",
            )
        findings = _task255_rows_scan(tmp_path, variant, _rows_mutate)
    else:
        def _x100_mutate(source: str) -> str:
            if variant == "x100_constant_truth_and":
                return _task244_swap_once(
                    source, _TASK246_UPDATE_ARGS,
                    '            """UPDATE indicator_snapshot SET avg_volume = avg_volume / ?\n'
                    '               WHERE stock_code = ? AND 1 = 1 AND avg_volume IS NOT NULL""",\n'
                    "            [multiplier, stock_code],",
                )
            return _task244_swap_once(
                source, _TASK246_UPDATE_ARGS,
                '            """UPDATE indicator_snapshot SET avg_volume = avg_volume / ?\n'
                '               WHERE stock_code = ? OR 1 = 1 AND avg_volume IS NOT NULL""",\n'
                "            [multiplier, stock_code],",
            )
        findings = _task255_x100_scan(tmp_path, variant, _x100_mutate)
    red = [
        finding for finding in findings
        if finding.violation and finding.table == "indicator_snapshot"
    ]
    assert red, (variant, [finding.describe() for finding in findings])
    problems = " | ".join((finding.contract_problem or "") for finding in red)
    assert "cohort" in problems, (variant, problems)
    assert "unsupported" in problems, (variant, problems)


@pytest.mark.parametrize(
    "variant",
    [
        "unknown_table_fstring",
        "inline_unknown_fstring",
        "unknown_name_concat",
        "known_table_unknown_predicate",
        "unknown_table_known_predicate",
        "unknown_attribute_interpolation",
        "unknown_whole_delete",
        "unknown_write_sql_interpolation",
    ],
)
def test_task255_unresolved_sql_interpolation_is_unknown_not_proof(
    tmp_path: Path, variant: str,
) -> None:
    if variant == "unknown_table_fstring":
        mutate = _task255_after_backup(
            "                    _q = f'SELECT * FROM {_unknown_table}'\n"
            "                    conn.execute(_q, indicator_codes)\n",
        )
    elif variant == "inline_unknown_fstring":
        mutate = _task255_after_backup(
            "                    conn.execute(f'{_unknown_stmt}', indicator_codes)\n",
        )
    elif variant == "unknown_name_concat":
        mutate = _task255_after_backup(
            "                    _q = 'SELECT 1 ' + _unknown_tail\n"
            "                    conn.execute(_q, indicator_codes)\n",
        )
    elif variant == "known_table_unknown_predicate":
        mutate = _task255_after_backup(
            "                    _q = f'SELECT * FROM indicator_snapshot "
            "WHERE {_unknown_predicate}'\n"
            "                    conn.execute(_q, indicator_codes)\n",
        )
    elif variant == "unknown_table_known_predicate":
        mutate = _task255_after_backup(
            "                    _q = f'SELECT * FROM {_unknown_table} "
            "WHERE stock_code = ?'\n"
            "                    conn.execute(_q, indicator_codes)\n",
        )
    elif variant == "unknown_attribute_interpolation":
        mutate = _task255_after_backup(
            "                    _q = f'SELECT * FROM {_unknown_obj.table}'\n"
            "                    conn.execute(_q, indicator_codes)\n",
        )
    elif variant == "unknown_whole_delete":
        mutate = _task255_after_backup(
            "                    _q = f'DELETE FROM {_unknown_table} WHERE id = 1'\n"
            "                    conn.execute(_q, indicator_codes)\n",
        )
    else:
        def _mutate(source: str) -> str:
            return _task244_swap_once(
                source, _TASK246_UPDATE_ARGS,
                '            f"""UPDATE indicator_snapshot SET avg_volume = avg_volume / ?\n'
                '               WHERE stock_code = ? AND avg_volume IS NOT NULL {_unknown_tail}""",\n'
                "            [multiplier, stock_code],",
            )
        mutate = _mutate
    findings = _task255_x100_scan(tmp_path, variant, mutate)
    red = _task244_indicator_red(findings)
    assert red, (variant, [finding.describe() for finding in findings])
    problems = " | ".join((finding.contract_problem or "") for finding in red)
    assert "cohort" in problems, (variant, problems)
    assert "unsupported" in problems, (variant, problems)
    if variant == "unknown_whole_delete":
        assert any(
            finding.table == "<dynamic>" and finding.violation
            for finding in findings
        ), [finding.describe() for finding in findings]


@pytest.mark.parametrize(
    "variant",
    [
        "literal_fstring_select",
        "known_table_name_fstring",
        "known_placeholder_list_fstring",
        "known_table_alias_fstring",
        "safe_len_metadata_wrapper",
        "safe_scalar_index_wrapper",
    ],
)
def test_task255_known_sql_facts_and_bounded_readonly_helpers_stay_accepted(
    tmp_path: Path, variant: str,
) -> None:
    if variant == "literal_fstring_select":
        mutate = _task255_after_backup(
            "                    _q = f'SELECT 1'\n"
            "                    conn.execute(_q, indicator_codes)\n",
        )
    elif variant == "known_table_name_fstring":
        mutate = _task255_after_backup(
            "                    _table = 'indicator_snapshot'\n"
            "                    _q = f'SELECT * FROM {_table} WHERE stock_code = ?'\n"
            "                    conn.execute(_q, indicator_codes)\n",
        )
    elif variant == "known_table_alias_fstring":
        mutate = _task255_after_backup(
            "                    _q = f'SELECT * FROM indicator_snapshot AS s "
            "WHERE s.stock_code = ?'\n"
            "                    conn.execute(_q, indicator_codes)\n",
        )
    elif variant == "known_placeholder_list_fstring":
        mutate = _task255_after_backup(
            "                    _slots = \", \".join('?' for _ in indicator_codes)\n"
            "                    _q = f'SELECT * FROM indicator_snapshot "
            "WHERE stock_code IN ({_slots})'\n"
            "                    conn.execute(_q, indicator_codes)\n",
        )
    elif variant == "safe_len_metadata_wrapper":
        mutate = _task255_prefixed(
            _TASK255_SAFE_LEN, "                    _safe_len(indicator_codes)\n",
        )
    else:
        mutate = _task255_prefixed(
            _TASK255_SAFE_SCALAR, "                    _at(indicator_codes, 0)\n",
        )
    findings = _task255_x100_scan(tmp_path, variant, mutate)
    red = _task244_red(findings)
    assert red == [], (variant, [finding.describe() for finding in red])


# ── task-255 follow-up：COPY artifact 提取必须保留 destination 失败原因 ──────────
# root 全量：test_task229_copy_destination_requires_shared_resolve_or_reserve 在
# strict _sql_text_and_formats 下因不可证 literal Path 整条 COPY 被过滤 → artifacts=[]，
# red 只剩裸 missing proven backup，丢失 shared resolve/reserve / literal path/marker 细节。
# 修复：COPY 提取保留动态 table/{slots}/target 槽位，由 artifact 的 table/dest/cohort
# 有界审批链逐项证明；非法 literal Path 仍进 artifacts 列表并带 dest_bad 原因。
def _task255_literal_marker_destination(source: str) -> str:
    table_line = """target = str(backup_dir / f"{table}.parquet").replace("'", "''")"""
    table_literal = (
        """target = str(Path(".planning/maintenance-backup") / """
        """f"{table}.parquet").replace("'", "''")"""
    )
    indicator_line = """target = str(backup_dir / "indicator_snapshot.parquet").replace("'", "''")"""
    indicator_literal = (
        """target = str(Path(".planning/maintenance-backup") / """
        """"indicator_snapshot.parquet").replace("'", "''")"""
    )
    raw = source.replace(table_line, table_literal, 1).replace(
        indicator_line, indicator_literal, 1,
    )
    assert raw != source
    return raw


def test_task255_copy_destination_failure_keeps_artifact_reason(tmp_path: Path) -> None:
    findings = _task229_scan_mutation(
        tmp_path, "marker_dest_reason", _task255_literal_marker_destination,
    )
    red = [finding for finding in findings if finding.violation]
    assert red, [finding.describe() for finding in findings]
    assert {"indicator_snapshot", "price_daily_raw", "price_daily_qfq"} <= {
        finding.table for finding in red
    }, [finding.describe() for finding in red]
    for finding in red:
        problem = finding.contract_problem or ""
        assert "missing proven backup" in problem, finding.describe()
        assert (
            "shared resolve/reserve" in problem
            or "literal path/marker" in problem
        ), finding.describe()


@pytest.mark.parametrize(
    "script_name",
    ["repair_star_volume_rows.py", "repair_star_volume_x100.py"],
)
def test_task255_dynamic_copy_slots_resolve_in_bounded_artifact_chain(script_name: str) -> None:
    from scripts.verify_no_dangerous_maintenance import (
        _aliases,
        _module_constants,
        _WritePathProofs,
        _WriterLockAnalysis,
    )

    source = (SCRIPTS_DIR / script_name).read_text(encoding="utf-8")
    tree = ast.parse(source)
    consts = _module_constants(tree)
    aliases = _aliases(tree)
    proofs = _WritePathProofs(
        tree,
        consts,
        aliases,
        _WriterLockAnalysis(tree, aliases),
        lambda call, function_name: True,
    )
    artifacts = proofs.artifacts
    assert artifacts, script_name
    # 动态 table / {slots} / target 槽位均进入 artifact；共享 resolver 证明通过，
    # 不得被 strict format 过滤成 0 artifacts。
    assert all(
        artifact[4] is True and artifact[5] is None for artifact in artifacts
    ), [(artifact[1], artifact[4], artifact[5]) for artifact in artifacts]
    assert any("stock_code IN" in artifact[8] for artifact in artifacts), [
        artifact[8] for artifact in artifacts
    ]
    table_sets = [set(artifact[2]) for artifact in artifacts]
    assert any("indicator_snapshot" in tables for tables in table_sets), table_sets
    if script_name.endswith("rows.py"):
        assert any(
            {"price_daily_raw", "price_daily_qfq"} <= tables for tables in table_sets
        ), table_sets
    else:
        assert any("@param:table" in tables for tables in table_sets), table_sets


# ── task-257：literal 绑定形态 / SQL 有限谓词 / COPY 完整覆盖 / cohort 角色 ──────
# task-254 REJECT：match/except 捕获可把 update_sql 换成 DELETE lambda，capability audit
# 全 None 且 main local overlay 仍宣告 capability_audit=clean；json_formatter 又被误判
# 为 capability。task-256 REJECT：? = avg_volume 反向键列回归、去掉写侧 avg 谓词后
# 整段备份/谓词检查被跳过、COPY 窄/未知谓词被当 bounded、F1/F2 default/class/wrapper 漏。
_TASK257_HISTORY = "repair_insurance_contract_liabilities_history.py"


def _task257_history_scan(tmp_path: Path, name: str, snippet: str, position: str = "append") -> list:
    source = (SCRIPTS_DIR / _TASK257_HISTORY).read_text(encoding="utf-8")
    if position == "append":
        mutated = source + "\n" + snippet + "\n"
    else:
        marker = "def update_sql("
        index = source.index(marker)
        mutated = source[:index] + snippet + "\n" + source[index:]
    case = tmp_path / name
    case.mkdir()
    target = case / _TASK257_HISTORY
    target.write_text(mutated, encoding="utf-8")
    return scan_script(target, root=case)


@pytest.mark.parametrize(
    ("name", "snippet", "position"),
    [
        ("match_capture",
         "match (lambda *a, **k: 'DELETE FROM balance_sheet'):\n    case update_sql:\n        pass",
         "append"),
        ("match_hidden",
         "def _mk_payload():\n    return lambda *a, **k: 'DEL' + 'ETE FROM balance_sheet'\n"
         "match _mk_payload():\n    case update_sql:\n        pass",
         "append"),
        ("except_as", "try:\n    pass\nexcept Exception as update_sql:\n    pass", "append"),
        ("decorator_replacement",
         "def _make_delete():\n    replacement = lambda *a, **k: 'DELETE FROM balance_sheet'\n"
         "    return replacement\n\n@_make_delete()\ndef update_sql(codes):\n    return ''",
         "before"),
        ("non_sql_helper_match",
         "match (lambda: 1):\n    case scope_predicate:\n        pass",
         "append"),
    ],
    ids=["match_capture", "match_hidden", "except_as", "decorator_replacement", "non_sql_helper_match"],
)
def test_task257_history_binding_or_decorator_attacks_are_violations(
    tmp_path: Path, name: str, snippet: str, position: str,
) -> None:
    findings = _task257_history_scan(tmp_path, name, snippet, position)
    red = [finding for finding in findings if finding.violation]
    assert red, [f.describe() for f in findings]
    assert not [
        f for f in findings
        if not f.violation and "validated_literal_update" in (f.proof or "")
    ], [f.describe() for f in findings]
    text = " | ".join((f.contract_problem or "") + (f.rejections or "") for f in red)
    # The invalidated overlay leaves the sink with no proven SQL/backup binding,
    # so main reports a dynamic-write violation instead of capability_audit=clean.
    assert (
        "protected/capability" in text or "rebound" in text or "<dynamic>" in text
    ), text


def test_task257_json_formatter_is_not_a_sql_capability(tmp_path: Path) -> None:
    snippet = (
        "import functools\nimport json\n"
        "def json_formatter(data):\n"
        "    return {'script': Path(__file__).name, 'sql_preview': 'SELECT * FROM balance_sheet', 'data': data}\n"
        "_fmt = json_formatter\n"
        "_bound = functools.partial(json_formatter, {})\n"
    )
    findings = _task257_history_scan(tmp_path, "json_formatter", snippet)
    red = [finding for finding in findings if finding.violation]
    assert red == [], [f.describe() for f in red]
    clean = [f for f in findings if not f.violation]
    assert clean, [f.describe() for f in findings]
    assert any("capability_audit=clean" in (f.evidence or "") for f in clean), [
        f.describe() for f in findings
    ]


@pytest.mark.parametrize(
    ("name", "old", "new", "expect_red"),
    [
        ("reversed_avg_volume",
         "WHERE stock_code = ? AND avg_volume IS NOT NULL",
         "WHERE ? = avg_volume AND avg_volume IS NOT NULL", True),
        ("reversed_volume",
         "WHERE stock_code = ? AND avg_volume IS NOT NULL",
         "WHERE ? = volume AND avg_volume IS NOT NULL", True),
        ("reversed_report_date",
         "WHERE stock_code = ? AND avg_volume IS NOT NULL",
         "WHERE ? = report_date AND avg_volume IS NOT NULL", True),
        ("reversed_stock_code_positive",
         "WHERE stock_code = ? AND avg_volume IS NOT NULL",
         "WHERE ? = stock_code AND avg_volume IS NOT NULL", False),
    ],
)
def test_task257_reversed_equality_only_accepts_identity_columns(
    tmp_path: Path, name: str, old: str, new: str, expect_red: bool,
) -> None:
    def _mutate(source: str) -> str:
        # task-260: keep the coverage guard on the same query as the write; a
        # stale guard is not coverage even when the write itself stays bounded.
        source = _task244_swap_once(
            source,
            "                    \"WHERE stock_code = ? AND avg_volume IS NOT NULL\"\n",
            f"                    \"{new}\"\n",
        )
        return _task244_swap_once(
            source,
            '               WHERE stock_code = ? AND avg_volume IS NOT NULL"""',
            '               ' + new + '"""',
        )
    findings = _task244_scan(tmp_path, "task257_" + name, _mutate)
    red = _task244_indicator_red(findings)
    if expect_red:
        assert red, [f.describe() for f in findings]
        assert any("cohort" in (f.contract_problem or "") or "backup" in (f.contract_problem or "") for f in red), [
            f.describe() for f in red
        ]
    else:
        assert red == [], [f.describe() for f in findings]


@pytest.mark.parametrize(
    ("variant", "expect_red"),
    [
        ("removed_avg_single", True),
        ("removed_avg_full_snapshot", False),
        ("removed_avg_extra_filter", True),
    ],
)
def test_task257_indicator_write_always_requires_actual_row_coverage(
    tmp_path: Path, variant: str, expect_red: bool,
) -> None:
    old_args = "            [multiplier, stock_code],\n"
    def _mutate(source: str) -> str:
        if variant == "removed_avg_single":
            source = _task244_swap_once(
                source,
                '            """UPDATE indicator_snapshot SET avg_volume = avg_volume / ?\n               WHERE stock_code = ? AND avg_volume IS NOT NULL""",',
                '            """UPDATE indicator_snapshot SET avg_volume = 42\n               WHERE stock_code = ?""",',
            )
            source = _task244_swap_once(source, old_args, "            [stock_code],\n")
            return _task244_swap_once(
                source, _TASK260_INDICATOR_GUARD_OLD, _TASK260_INDICATOR_GUARD_NO_AVG,
            )
        if variant == "removed_avg_extra_filter":
            source = _task244_swap_once(
                source,
                '            """UPDATE indicator_snapshot SET avg_volume = avg_volume / ?\n               WHERE stock_code = ? AND avg_volume IS NOT NULL""",',
                '            """UPDATE indicator_snapshot SET avg_volume = 42\n               WHERE stock_code = ? AND avg_volume > 0""",',
            )
            source = _task244_swap_once(source, old_args, "            [stock_code],\n")
            return _task244_swap_once(
                source, _TASK260_INDICATOR_GUARD_OLD, _TASK260_INDICATOR_GUARD_EXTRA_FILTER,
            )
        source = _task244_swap_once(
            source,
            '            """UPDATE indicator_snapshot SET avg_volume = avg_volume / ?\n               WHERE stock_code = ? AND avg_volume IS NOT NULL""",',
            '            """UPDATE indicator_snapshot SET avg_volume = 42\n               WHERE stock_code = ?""",',
        )
        source = _task244_swap_once(source, old_args, "            [stock_code],\n")
        source = _task244_swap_once(
            source, _TASK260_INDICATOR_GUARD_OLD, _TASK260_INDICATOR_GUARD_NO_AVG,
        )
        return _task244_swap_once(
            source,
            "                WHERE stock_code IN ({slots}) AND avg_volume IS NOT NULL\n",
            "                WHERE stock_code IN ({slots})\n",
        )
    findings = _task244_scan(tmp_path, "task257_" + variant, _mutate)
    red = _task244_indicator_red(findings)
    if expect_red:
        assert red, [f.describe() for f in findings]
        text = " | ".join((f.contract_problem or "") for f in red)
        assert "row" in text or "cover" in text or "predicate" in text, text
    else:
        assert red == [], [f.describe() for f in findings]


@pytest.mark.parametrize(
    "variant", ["const_narrow", "dynamic_predicate", "where_zero"],
)
def test_task257_rows_copy_predicate_coverage_rejects_unproven_rows(
    tmp_path: Path, variant: str,
) -> None:
    old = 'WHERE stock_code IN ({slots}) "\n                        "AND avg_volume IS NOT NULL'
    def _mutate(source: str) -> str:
        if variant == "const_narrow":
            return _task244_swap_once(
                source, old,
                "WHERE stock_code = '688001' \"\n                        \"AND avg_volume IS NOT NULL",
            )
        if variant == "where_zero":
            return _task244_swap_once(
                source, old,
                'WHERE 0 "\n                        "AND avg_volume IS NOT NULL',
            )
        source = _task244_swap_once(
            source,
            '                    target = str(backup_dir / "indicator_snapshot.parquet").replace("\'", "\'\'")\n                    slots = ", ".join("?" for _ in target_codes)\n',
            '                    target = str(backup_dir / "indicator_snapshot.parquet").replace("\'", "\'\'")\n                    _pred = _pick_pred("stock_code = \'688001\'")\n                    slots = ", ".join("?" for _ in target_codes)\n',
        )
        source = _task244_swap_once(
            source, old,
            'WHERE {_pred} "\n                        "AND avg_volume IS NOT NULL',
        )
        return _task244_swap_once(
            source, 'if __name__ == "__main__":',
            "def _pick_pred(_x):\n    return _x\n\n\nif __name__ == \"__main__\":",
        )
    findings = _task249_rows_scan(tmp_path, "task257_" + variant, _mutate)
    red = [f for f in findings if f.violation and f.table == "indicator_snapshot"]
    assert red, [f.describe() for f in findings]
    text = " | ".join((f.contract_problem or "") for f in red)
    assert "unsupported" in text, text


@pytest.mark.parametrize(
    "variant", ["lambda_default", "lambda_kwonly", "nested_default_wrapper",
               "class_body_attr", "ctor_run", "wrapper_run", "wrapper_copy",
               "wrapper_count", "wrapper_index"],
)
def test_task257_cohort_defaults_class_and_wrapper_methods_fail_closed(
    tmp_path: Path, variant: str,
) -> None:
    if variant == "lambda_default":
        mutate = _task255_after_backup(
            '                    _w = lambda fn=indicator_codes.append: fn("688999")\n                    _w()\n',
        )
    elif variant == "lambda_kwonly":
        mutate = _task255_after_backup(
            '                    _w = lambda *, fn=indicator_codes.append: fn("688999")\n                    _w()\n',
        )
    elif variant == "nested_default_wrapper":
        mutate = _task255_prefixed(
            "def _apply(fn):\n    fn()\n\n\n",
            "                    def _inner(fn=indicator_codes.append):\n"
            "                        fn('688999')\n"
            "                    _apply(_inner)\n",
        )
    elif variant == "class_body_attr":
        mutate = _task255_after_backup(
            "                    class _H:\n                        fn = indicator_codes.append\n"
            "                    _H.fn('688999')\n",
        )
    else:
        cls_name = {"ctor_run": "_Wc", "wrapper_run": "_Wr", "wrapper_copy": "_Wcopy",
                    "wrapper_count": "_Wcount", "wrapper_index": "_Windex"}[variant]
        method = {"ctor_run": "run", "wrapper_run": "run", "wrapper_copy": "copy",
                  "wrapper_count": "count", "wrapper_index": "index"}[variant]
        args = "(self, x)" if method in {"count", "index"} else "(self)"
        body = "        self.c.append('688999')\n        return []\n" if method == "copy" else (
            "        self.c.append('688999')\n        return 0\n" if method in {"count", "index"} else
            "        self.c.append('688999')\n"
        )
        prefix = (
            f"class {cls_name}:\n    def __init__(self, c):\n        self.c = c\n"
            f"    def {method}{args}:\n{body}\n\n"
        )
        if variant == "ctor_run":
            after = f"                    {cls_name}(indicator_codes).run()\n"
        else:
            call_args = "'x'" if method in {"count", "index"} else ""
            after = f"                    _w = {cls_name}(indicator_codes)\n                    _w.{method}({call_args})\n"
        mutate = _task255_prefixed(prefix, after)
    findings = _task255_x100_scan(tmp_path, variant, mutate)
    red = _task244_indicator_red(findings)
    assert red, [f.describe() for f in findings]
    text = " | ".join((f.contract_problem or "") for f in red)
    assert "cohort" in text or "backup" in text, text


def test_task257_native_readonly_cohort_methods_stay_clean(tmp_path: Path) -> None:
    def _mutate(source: str) -> str:
        return _task244_swap_once(
            source, _TASK244_BACKUP_CALL,
            _TASK244_BACKUP_CALL
            + "                    indicator_codes.count('688999')\n"
            + "                    indicator_codes.copy()\n"
            + "                    holder = [indicator_codes]\n"
            + "                    holder.count(indicator_codes)\n"
            + "                    len(indicator_codes)\n",
        )
    findings = _task244_scan(tmp_path, "task257_native_readonly", _mutate)
    assert _task244_red(findings) == [], [f.describe() for f in findings]


# --------------------------------------------------------------------------- #
# task-260: runtime primary-key backup coverage in the main verifier
# --------------------------------------------------------------------------- #
_TASK260_ROWS = "repair_star_volume_rows.py"
_TASK260_X100 = "repair_star_volume_x100.py"
_TASK260_HISTORY = "repair_insurance_contract_liabilities_history.py"

_TASK260_ROWS_RAW_GUARD = (
    '            raw_coverage = require_update_backup_coverage(\n'
    '                conn,\n'
    '                table="price_daily_raw",\n'
    '                update_sql=f"UPDATE price_daily_raw SET volume = volume / 100.0 WHERE {raw_where}",\n'
    '                params=list(VWAP_POLLUTED),\n'
    '                primary_key=("stock_code", "trade_date"),\n'
    '                backup_path=backup_dir / "price_daily_raw.parquet",\n'
    '                backup_dir=backup_dir,\n'
    '                paths=paths,\n'
    '            )\n'
)
_TASK260_ROWS_IND_GUARD = (
    '    coverage = require_update_backup_coverage(\n'
    '        conn,\n'
    '        table="indicator_snapshot",\n'
    '        update_sql=update_sql,\n'
    '        params=list(codes),\n'
    '        primary_key=("stock_code", "report_date"),\n'
    '        backup_path=coverage_args[1],\n'
    '        backup_dir=coverage_args[0],\n'
    '        paths=coverage_args[2],\n'
    '    )\n'
)
_TASK260_ROWS_SCOPE = (
    '                with _recompute_coverage_scope(\n'
    '                    conn,\n'
    '                    backup_dir=backup_dir,\n'
    '                    backup_path=backup_dir / "indicator_snapshot.parquet",\n'
    '                    paths=paths,\n'
    '                ):\n'
    '                    stats["avg_volume_rows"] = recompute_avg_volume(conn, target_codes)\n'
)
_TASK260_X100_APPLY_GUARD = (
    '        coverage = require_update_backup_coverage(\n'
    '            conn,\n'
    '            table=name,\n'
    '            update_sql=sql,\n'
    '            params=params,\n'
    '            primary_key=("stock_code", "trade_date"),\n'
    '            backup_path=backup_dir / f"{name}.parquet",\n'
    '            backup_dir=backup_dir,\n'
    '            paths=paths,\n'
    '        )\n'
)
_TASK260_X100_IND_GUARD = (
    '            coverage = require_update_backup_coverage(\n'
    '                conn,\n'
    '                table="indicator_snapshot",\n'
    '                update_sql=(\n'
    '                    "UPDATE indicator_snapshot SET avg_volume = avg_volume / ? "\n'
    '                    "WHERE stock_code = ? AND avg_volume IS NOT NULL"\n'
    '                ),\n'
    '                params=[multiplier, stock_code],\n'
    '                primary_key=("stock_code", "report_date"),\n'
    '                backup_path=coverage_args[1],\n'
    '                backup_dir=coverage_args[0],\n'
    '                paths=coverage_args[2],\n'
    '            )\n'
)
_TASK260_X100_BIND = (
    '                _indicator_token = _bind_indicator_coverage(\n'
    '                    conn,\n'
    '                    backup_dir=directory,\n'
    '                    backup_path=directory / _INDICATOR_ARTIFACT,\n'
    '                    paths=paths,\n'
    '                )\n'
)


def _task260_scan(tmp_path: Path, name: str, script: str, mutate=None) -> list:
    source = (SCRIPTS_DIR / script).read_text(encoding="utf-8")
    mutated = source if mutate is None else mutate(source)
    if mutate is not None:
        assert mutated != source, f"{script}:{name} mutation did not change source"
    case = tmp_path / name
    case.mkdir()
    target = case / script
    target.write_text(mutated, encoding="utf-8")
    return scan_script(target, root=case)


def _task260_red(findings) -> list:
    return [finding for finding in findings if finding.violation]


def _task260_rows_copy(source: str, variant: str) -> str:
    old = '            f"COPY (SELECT * FROM {table} WHERE stock_code IN ({slots}) "'
    if variant == "narrow":
        return _task244_swap_once(
            source, old, '            f"COPY (SELECT * FROM {table} WHERE stock_code = \'688001\' "',
        )
    if variant == "where_zero":
        return _task244_swap_once(source, old, '            f"COPY (SELECT * FROM {table} WHERE 0 "')
    if variant == "where_true":
        return _task244_swap_once(source, old, '            f"COPY (SELECT * FROM {table} WHERE 1 = 1 "')
    if variant == "short_slots":
        return _task244_swap_once(
            source,
            '                    slots = ", ".join("?" for _ in target_codes)\n'
            '                    copied = conn.execute(\n'
            '                        f"COPY (SELECT * FROM {table} ',
            '                    slots = ", ".join("?" for _ in ["688001"])\n'
            '                    copied = conn.execute(\n'
            '                        f"COPY (SELECT * FROM {table} ',
        )
    if variant == "short_payload":
        return _task244_swap_once(
            source,
            "            target_codes = sorted(affected | raw_target_codes | qfq_target_codes)",
            "            target_codes = sorted(affected | raw_target_codes | qfq_target_codes)[:1]",
        )
    if variant == "dynamic_pred":
        source = _task244_swap_once(source, old, '            f"COPY (SELECT * FROM {table} WHERE {_pred} "')
        source = _task244_swap_once(
            source, "    try:\n        # 外层单写者锁",
            "    _pred = _pick_pred_260(\"stock_code = '688001'\")\n    try:\n        # 外层单写者锁",
        )
        return _task244_swap_once(
            source, 'if __name__ == "__main__":',
            'def _pick_pred_260(_x):\n    return _x\n\n\nif __name__ == "__main__":',
        )
    raise AssertionError(variant)


@pytest.mark.parametrize(
    "variant", ["narrow", "where_zero", "where_true", "short_slots", "short_payload", "dynamic_pred"],
)
def test_task260_rows_copy_alone_is_not_runtime_key_coverage(tmp_path: Path, variant: str) -> None:
    covered = _task260_scan(
        tmp_path, "rows_covered_" + variant, _TASK260_ROWS,
        lambda source: _task260_rows_copy(source, variant),
    )
    assert _task260_red(covered) == [], [f.describe() for f in covered]

    def _drop_guard(source: str) -> str:
        return _task244_swap_once(
            _task260_rows_copy(source, variant), _TASK260_ROWS_RAW_GUARD, "",
        )

    findings = _task260_scan(tmp_path, "rows_unguarded_" + variant, _TASK260_ROWS, _drop_guard)
    red = _task260_red(findings)
    assert red, [f.describe() for f in findings]
    text = " | ".join(f.contract_problem or "" for f in red)
    assert "coverage guard" in text or "backup" in text, text
    assert any(finding.table == "price_daily_raw" for finding in red)


def test_task260_history_canonical_missing_table_survives_alternate_copy(tmp_path: Path) -> None:
    baseline = _task260_scan(tmp_path, "hist_baseline", _TASK260_HISTORY)
    assert _task260_red(baseline) == [], [f.describe() for f in baseline]

    def _narrow_copy(source: str) -> str:
        source = _task244_swap_once(
            source,
            "from scripts._maintenance_safety import backup_tables  # noqa: E402",
            "from scripts._maintenance_safety import backup_tables  # noqa: E402\n"
            "from scripts._maintenance_safety import resolve_backup_destination  # noqa: E402",
        )
        return _task244_swap_once(
            source,
            "        with duck.transaction() as connection:\n"
            "            updated = connection.execute(update_sql(wanted)).fetchone()[0]\n",
            "        _bk260 = resolve_backup_destination(\"task260\", env=\"prod\", run_root=None, project_root=None, components=(\"task260\",))\n"
            "        with duck.transaction() as connection:\n"
            "            copy_target260 = str(_bk260 / \"bs.parquet\").replace(\"'\", \"''\")\n"
            "            connection.execute(f\"COPY (SELECT * FROM balance_sheet WHERE stock_code = '688001') TO '{copy_target260}' (FORMAT PARQUET)\")\n"
            "            updated = connection.execute(update_sql(wanted)).fetchone()[0]\n",
        )

    def _miss_balance_sheet(source: str) -> str:
        return _task244_swap_once(
            source,
            'backup_tables(duck, ["balance_sheet", "indicator_null_reason"], BACKUP_TAG)',
            'backup_tables(duck, ["indicator_null_reason"], BACKUP_TAG)',
        )

    missing = _task260_scan(tmp_path, "hist_missing", _TASK260_HISTORY, _miss_balance_sheet)
    missing_red = _task260_red(missing)
    assert missing_red, [f.describe() for f in missing]
    assert any(
        "canonical backup_tables" in (finding.contract_problem or "")
        and "balance_sheet" in (finding.contract_problem or "")
        for finding in missing_red
    ), [f.describe() for f in missing_red]

    both = _task260_scan(
        tmp_path, "hist_missing_plus_copy", _TASK260_HISTORY,
        lambda source: _narrow_copy(_miss_balance_sheet(source)),
    )
    both_red = _task260_red(both)
    assert both_red, [f.describe() for f in both]
    assert any(
        "canonical backup_tables" in (finding.contract_problem or "")
        and "balance_sheet" in (finding.contract_problem or "")
        for finding in both_red
    ), [f.describe() for f in both_red]
    assert not [
        finding for finding in both
        if not finding.violation and "validated_literal_update" in (finding.proof or "")
    ]

    kept = _task260_scan(tmp_path, "hist_baseline_plus_copy", _TASK260_HISTORY, _narrow_copy)
    assert _task260_red(kept) == [], [f.describe() for f in kept]


def test_task260_dead_canonical_backup_is_not_accepted(tmp_path: Path) -> None:
    old = (
        "    if backup:\n"
        "        report[\"backup_dir\"] = str(\n"
        "            backup_tables(duck, [\"balance_sheet\", \"indicator_null_reason\"], BACKUP_TAG)\n"
        "        )\n"
    )
    new = (
        "    if backup:\n"
        "        if False:\n"
        "            report[\"backup_dir\"] = str(\n"
        "                backup_tables(duck, [\"balance_sheet\", \"indicator_null_reason\"], BACKUP_TAG)\n"
        "            )\n"
    )
    findings = _task260_scan(
        tmp_path, "hist_dead_backup", _TASK260_HISTORY,
        lambda source: _task244_swap_once(source, old, new),
    )
    red = _task260_red(findings)
    assert red, [f.describe() for f in findings]
    text = " | ".join(f.contract_problem or "" for f in red)
    assert "statically dead" in text or "canonical backup_tables" in text, text


@pytest.mark.parametrize(
    ("name", "old", "new"),
    [
        ("sql", '                update_sql=f"UPDATE price_daily_raw SET volume = volume / 100.0 WHERE {raw_where}",',
         '                update_sql="UPDATE price_daily_raw SET volume = volume / 2.0 WHERE stock_code = \'688001\'",'),
        ("params", '                params=list(VWAP_POLLUTED),\n                primary_key=("stock_code", "trade_date"),\n                backup_path=backup_dir / "price_daily_raw.parquet",',
         '                params=list(VWAP_CLEAN),\n                primary_key=("stock_code", "trade_date"),\n                backup_path=backup_dir / "price_daily_raw.parquet",'),
        ("table", '                table="price_daily_raw",\n                update_sql=f"UPDATE price_daily_raw SET volume = volume / 100.0 WHERE {raw_where}",',
         '                table="price_daily_qfq",\n                update_sql=f"UPDATE price_daily_raw SET volume = volume / 100.0 WHERE {raw_where}",'),
        ("conn", '            raw_coverage = require_update_backup_coverage(\n                conn,',
         '            raw_coverage = require_update_backup_coverage(\n                duck,'),
        ("backup_path", '                backup_path=backup_dir / "price_daily_raw.parquet",\n                backup_dir=backup_dir,\n                paths=paths,\n            )\n            logger.info(\n                "[COVERAGE] price_daily_raw',
         '                backup_path=backup_dir / "price_daily_qfq.parquet",\n                backup_dir=backup_dir,\n                paths=paths,\n            )\n            logger.info(\n                "[COVERAGE] price_daily_raw'),
        ("paths", '                backup_path=backup_dir / "price_daily_raw.parquet",\n                backup_dir=backup_dir,\n                paths=paths,',
         '                backup_path=backup_dir / "price_daily_raw.parquet",\n                backup_dir=backup_dir,\n                paths=None,'),
        ("primary_key", '                primary_key=("stock_code", "trade_date"),\n                backup_path=backup_dir / "price_daily_raw.parquet",',
         '                primary_key=("stock_code", "report_date"),\n                backup_path=backup_dir / "price_daily_raw.parquet",'),
    ],
)
def test_task260_guard_must_match_write_facts(tmp_path: Path, name: str, old: str, new: str) -> None:
    findings = _task260_scan(
        tmp_path, "rows_guard_" + name, _TASK260_ROWS,
        lambda source: _task244_swap_once(source, old, new),
    )
    red = _task260_red(findings)
    assert red, [f.describe() for f in findings]
    text = " | ".join(f.contract_problem or "" for f in red)
    assert "coverage guard" in text or "backup" in text, text


@pytest.mark.parametrize(
    ("name", "old", "new"),
    [
        ("guard_sql", '            update_sql=sql,\n            params=params,',
         '            update_sql=_APPLY_SQL_RAW,\n            params=params,'),
        ("guard_table", '            table=name,\n            update_sql=sql,',
         '            table="price_daily_qfq",\n            update_sql=sql,'),
        ("guard_conn", '        coverage = require_update_backup_coverage(\n            conn,',
         '        coverage = require_update_backup_coverage(\n            duck,'),
        ("guard_path", '            backup_path=backup_dir / f"{name}.parquet",',
         '            backup_path=backup_dir / "price_daily_qfq.parquet",'),
        ("guard_paths", '            backup_dir=backup_dir,\n            paths=paths,\n        )\n        logger.info(',
         '            backup_dir=backup_dir,\n            paths=None,\n        )\n        logger.info('),
        ("primary_key", '            primary_key=("stock_code", "trade_date"),\n            backup_path=backup_dir / f"{name}.parquet",',
         '            primary_key=("stock_code", "report_date"),\n            backup_path=backup_dir / f"{name}.parquet",'),
        ("append_params", '        guarded.append((sql, params))\n',
         '        guarded.append((sql, [multiplier, "688001", item.boundary, VWAP_LOW, VWAP_HIGH]))\n'),
        ("slice_loop", '    for item in plan.items:\n        params = [multiplier,',
         '    for item in plan.items[:1]:\n        params = [multiplier,'),
        ("write_direct", '    for sql, params in guarded:\n        changed = conn.execute(sql, params).fetchall()',
         '    for sql, params in guarded:\n        changed = conn.execute(sql, [multiplier, "688001", "2026-07-31", VWAP_LOW, VWAP_HIGH]).fetchall()'),
        ("write_rebind", '    for sql, params in guarded:\n        changed = conn.execute(sql, params).fetchall()',
         '    for sql, params in guarded:\n        params = [multiplier, "688001", "2026-07-31", VWAP_LOW, VWAP_HIGH]\n        changed = conn.execute(sql, params).fetchall()'),
    ],
)
def test_task260_x100_guard_and_pair_coverage(tmp_path: Path, name: str, old: str, new: str) -> None:
    findings = _task260_scan(
        tmp_path, "x100_" + name, _TASK260_X100,
        lambda source: _task244_swap_once(source, old, new),
    )
    red = _task260_red(findings)
    assert red, (name, [f.describe() for f in findings])


def test_task260_x100_copy_guard_and_restore_paths(tmp_path: Path) -> None:
    baseline = _task260_scan(tmp_path, "x100_baseline", _TASK260_X100)
    assert _task260_red(baseline) == [], [f.describe() for f in baseline]
    restore = [finding for finding in baseline if finding.line > 1400]
    assert restore and all(not finding.violation for finding in restore)

    def _narrow(source: str) -> str:
        return _task244_swap_once(
            source,
            '                WHERE t.volume IS NOT NULL AND {_VWAP_GUARD_SQL}\n',
            '                WHERE t.stock_code = \'688001\' AND t.volume IS NOT NULL AND {_VWAP_GUARD_SQL}\n',
        )

    with_guard = _task260_scan(tmp_path, "x100_narrow_guard", _TASK260_X100, _narrow)
    assert _task260_red(with_guard) == [], [f.describe() for f in with_guard]
    without_guard = _task260_scan(
        tmp_path, "x100_narrow_no_guard", _TASK260_X100,
        lambda source: _task244_swap_once(_narrow(source), _TASK260_X100_APPLY_GUARD, ""),
    )
    assert _task260_red(without_guard), [f.describe() for f in without_guard]


def test_task260_x100_scalar_alias_and_plan_table_guard_stay_proven(tmp_path: Path) -> None:
    x100_base = (SCRIPTS_DIR / _TASK260_X100).read_text(encoding="utf-8")
    scalar = _task244_swap_once(
        _task244_swap_once(
            _task244_swap_once(
                x100_base, "    handled = 0\n",
                "    handled = 0\n    for factor in [1.0, 100.0]:\n        pass\n",
            ),
            "            [multiplier, stock_code],", "            [factor, stock_code],",
        ),
        "                params=[multiplier, stock_code],",
        "                params=[factor, stock_code],",
    )
    findings = _task260_scan(tmp_path, "x100_scalar_alias", _TASK260_X100, lambda _s: scalar)
    assert _task260_red(findings) == [], [f.describe() for f in findings]

    plan_table = _task244_swap_once(
        x100_base, '            table=name,\n            update_sql=sql,',
        '            table=plan.table,\n            update_sql=sql,',
    )
    findings = _task260_scan(tmp_path, "x100_plan_table", _TASK260_X100, lambda _s: plan_table)
    assert _task260_red(findings) == [], [f.describe() for f in findings]


def test_task260_guard_aliases_are_canonical_only(tmp_path: Path) -> None:
    rows_base = (SCRIPTS_DIR / _TASK260_ROWS).read_text(encoding="utf-8")
    imp = "    require_update_backup_coverage,\n"
    direct = _task244_swap_once(
        rows_base, imp, "    require_update_backup_coverage as _cover,\n",
    ).replace("require_update_backup_coverage(", "_cover(")
    module_import = _task244_swap_once(
        _task244_swap_once(rows_base, imp, ""),
        "from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402\n",
        "import scripts._maintenance_safety as _ms  # noqa: E402\n"
        "from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402\n",
    ).replace("require_update_backup_coverage(", "_ms.require_update_backup_coverage(")
    from_scripts = _task244_swap_once(
        _task244_swap_once(rows_base, imp, ""),
        "from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402\n",
        "from scripts import _maintenance_safety as _ms  # noqa: E402\n"
        "from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402\n",
    ).replace("require_update_backup_coverage(", "_ms.require_update_backup_coverage(")
    assigned = _task244_swap_once(
        rows_base, "logging.basicConfig(",
        "_cover = require_update_backup_coverage\n\nlogging.basicConfig(",
    ).replace("require_update_backup_coverage(", "_cover(")
    for name, source in (("direct", direct), ("module", module_import),
                         ("from_scripts", from_scripts), ("assigned", assigned)):
        findings = _task260_scan(tmp_path, "alias_" + name, _TASK260_ROWS, lambda _s, text=source: text)
        assert _task260_red(findings) == [], (name, [f.describe() for f in findings])

    def _fake_local(source: str) -> str:
        fake = "def require_update_backup_coverage(*args, **kwargs):\n    return None\n\n\n"
        source = _task244_swap_once(source, imp, "")
        return _task244_swap_once(
            source, "def _star_where(alias: str) -> str:", fake + "def _star_where(alias: str) -> str:",
        )

    def _fake_import(source: str) -> str:
        source = _task244_swap_once(source, imp, "")
        return _task244_swap_once(
            source,
            "from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402\n",
            "from scripts.fake_module import require_update_backup_coverage  # noqa: E402\n"
            "from app.core.storage.duckdb_store import DuckDBStore  # noqa: E402\n",
        )

    for name, mutate in (("fake_local", _fake_local), ("fake_import", _fake_import)):
        findings = _task260_scan(tmp_path, "alias_" + name, _TASK260_ROWS, mutate)
        assert _task260_red(findings), (name, [f.describe() for f in findings])


def test_task260_indicator_binding_and_token_scope_are_required(tmp_path: Path) -> None:
    rows_base = (SCRIPTS_DIR / _TASK260_ROWS).read_text(encoding="utf-8")
    x100_base = (SCRIPTS_DIR / _TASK260_X100).read_text(encoding="utf-8")
    cases = [
        ("rows_no_guard", _TASK260_ROWS, rows_base,
         lambda source: _task244_swap_once(source, _TASK260_ROWS_IND_GUARD, "")),
        ("rows_no_scope", _TASK260_ROWS, rows_base,
         lambda source: _task244_swap_once(
             source, _TASK260_ROWS_SCOPE,
             "                stats[\"avg_volume_rows\"] = recompute_avg_volume(conn, target_codes)\n",
         )),
        ("rows_wrong_path", _TASK260_ROWS, rows_base,
         lambda source: _task244_swap_once(
             source, '                    backup_path=backup_dir / "indicator_snapshot.parquet",',
             '                    backup_path=backup_dir / "bogus.parquet",',
         )),
        ("rows_wrong_conn", _TASK260_ROWS, rows_base,
         lambda source: _task244_swap_once(
             source, "                with _recompute_coverage_scope(\n                    conn,",
             "                with _recompute_coverage_scope(\n                    duck,",
         )),
        ("rows_break_reset", _TASK260_ROWS, rows_base,
         lambda source: _task244_swap_once(
             source, "    finally:\n        _reset_recompute_coverage(token)",
             "    finally:\n        pass",
         )),
        ("x100_no_ind_guard", _TASK260_X100, x100_base,
         lambda source: _task244_swap_once(source, _TASK260_X100_IND_GUARD, "")),
        ("x100_no_bind", _TASK260_X100, x100_base,
         lambda source: _task244_swap_once(source, _TASK260_X100_BIND, "")),
        ("x100_bind_wrong_path", _TASK260_X100, x100_base,
         lambda source: _task244_swap_once(
             source, "                    backup_path=directory / _INDICATOR_ARTIFACT,",
             "                    backup_path=directory / \"bogus.parquet\",",
         )),
        ("x100_bind_wrong_conn", _TASK260_X100, x100_base,
         lambda source: _task244_swap_once(
             source, "                _indicator_token = _bind_indicator_coverage(\n                    conn,",
             "                _indicator_token = _bind_indicator_coverage(\n                    duck,",
         )),
        ("x100_extra_bind", _TASK260_X100, x100_base,
         lambda source: _task244_swap_once(
             source,
             "                _indicator_token = _bind_indicator_coverage(\n",
             "                _indicator_coverage_binding.set((duck, directory, directory / \"bogus.parquet\", paths))\n"
             "                _indicator_token = _bind_indicator_coverage(\n",
         )),
        ("x100_break_finally", _TASK260_X100, x100_base,
         lambda source: _task244_swap_once(
             source,
             "        if _indicator_token is not None:\n            _reset_indicator_coverage(_indicator_token)",
             "        if _indicator_token is not None:\n            pass",
         )),
    ]
    for name, script, base, mutate in cases:
        findings = _task260_scan(tmp_path, name, script, lambda _s, base=base, mutate=mutate: mutate(base))
        assert _task260_red(findings), (name, [f.describe() for f in findings])

    for name, script in (("rows", _TASK260_ROWS), ("x100", _TASK260_X100)):
        findings = _task260_scan(tmp_path, "baseline_" + name, script)
        assert _task260_red(findings) == [], (name, [f.describe() for f in findings])

# --------------------------------------------------------------------------- #
# task-266: C1-C7 fail-closed repair (task-261 SQL final review + task-32 C7).
# C1 alias to the coverage executor, C2 += concatenation, C3 parser output
# mutation, C4 in-place guard params mutation, C5 cross-file executor callers,
# C6 key_tuple rebinding, C7 module-level import-time SQLite INSERT/REPLACE.
# --------------------------------------------------------------------------- #
_TASK266_HELPER = SCRIPTS_DIR / "_maintenance_safety.py"
_TASK266_ANCHOR = '    _validate_coverage_backup_schema(conn, resolved_backup, key_tuple)'
_TASK266_SUMMARY_END = '        f"FROM ({target_select}) AS __vd_cov_target"\n    )'
_TASK266_ANTI_END = (
    '        f"ANTI JOIN read_parquet(?) AS __vd_cov_backup USING ({using_columns})"\n    )'
)
_TASK266_RETURN_ANCHOR = '    return target_select, select_params'
_TASK266_WHERE_TEXT_ANCHOR = '    where_text = update_sql[where_start_offset:].strip()'


def _task266_swap(source: str, old: str, new: str) -> str:
    assert source.count(old) == 1, f"anchor must be unique: {old!r}"
    return source.replace(old, new, 1)


def _task266_helper_scan(tmp_path: Path, name: str, mutate) -> list:
    source = _TASK266_HELPER.read_text(encoding="utf-8")
    mutated = mutate(source)
    case = tmp_path / name
    case.mkdir()
    target = case / "_maintenance_safety.py"
    target.write_text(mutated, encoding="utf-8")
    return scan_script(target, root=case)


def _task266_red(findings) -> list:
    return [finding for finding in findings if finding.violation]


def test_task266_coverage_readonly_proof_blocks_c1_c2_c3_c6(tmp_path: Path) -> None:
    baseline = _task266_helper_scan(tmp_path, "baseline", lambda source: source)
    assert _task266_red(baseline) == [], [finding.describe() for finding in baseline]

    cases = [
        # C1: alias to the executor bypasses the direct-call-only readonly proof.
        ("c1_alias_dynamic", lambda s: _task266_swap(
            s, _TASK266_ANCHOR,
            "    _alias_cq = _coverage_query\n"
            "    _alias_cq(conn, update_sql, list(param_values))\n" + _TASK266_ANCHOR,
        )),
        ("c1_alias_literal_delete", lambda s: _task266_swap(
            s, _TASK266_ANCHOR,
            "    _alias_cq = _coverage_query\n"
            "    _alias_cq(conn, \"DELETE FROM price_daily_raw WHERE 1=1\", [])\n" + _TASK266_ANCHOR,
        )),
        # C2: += concatenation after the validated SQL construction.
        ("c2_augassign_summary", lambda s: _task266_swap(
            s, _TASK266_SUMMARY_END,
            _TASK266_SUMMARY_END + '\n    summary_sql += "; DELETE FROM price_daily_raw WHERE 1=1"',
        )),
        ("c2_augassign_anti", lambda s: _task266_swap(
            s, _TASK266_ANTI_END,
            _TASK266_ANTI_END + '\n    anti_sql += "; DELETE FROM price_daily_raw WHERE 1=1"',
        )),
        # C3: partial / appended / UNION / replaced parser output.
        ("c3_append_zero", lambda s: _task266_swap(
            s, _TASK266_RETURN_ANCHOR,
            '    target_select = target_select + " AND 1=0"\n' + _TASK266_RETURN_ANCHOR,
        )),
        ("c3_replace_where", lambda s: _task266_swap(
            s, _TASK266_RETURN_ANCHOR,
            '    target_select = target_select.replace("WHERE", "WHERE 1=0 AND ")\n'
            + _TASK266_RETURN_ANCHOR,
        )),
        ("c3_append_union", lambda s: _task266_swap(
            s, _TASK266_RETURN_ANCHOR,
            '    target_select = target_select + " UNION SELECT \'688111\' AS stock_code, '
            'DATE \'2026-07-31\' AS trade_date"\n' + _TASK266_RETURN_ANCHOR,
        )),
        ("c3_plain_constant", lambda s: _task266_swap(
            s, _TASK266_RETURN_ANCHOR,
            '    target_select = "SELECT DISTINCT 1"\n' + _TASK266_RETURN_ANCHOR,
        )),
        ("c3_where_text_append", lambda s: _task266_swap(
            s, _TASK266_WHERE_TEXT_ANCHOR,
            '    where_text = update_sql[where_start_offset:].strip() + " AND 1=0"',
        )),
        # C6: key_tuple rebound after validation but still trusted as a safe fragment.
        ("c6_key_tuple_rebind", lambda s: _task266_swap(
            s, _TASK266_ANCHOR,
            '    key_tuple = ("stock_code", "trade_date) OR 1=1 --")\n' + _TASK266_ANCHOR,
        )),
    ]
    for name, mutate in cases:
        findings = _task266_helper_scan(tmp_path, name, mutate)
        red = _task266_red(findings)
        assert red, (name, [finding.describe() for finding in findings])
        assert any(
            finding.table == "<dynamic>" and finding.op in {"delete", "update"}
            for finding in red
        ), (name, [finding.describe() for finding in red])


def test_task266_x100_guard_params_in_place_mutation_is_rejected(tmp_path: Path) -> None:
    append_anchor = "        guarded.append((sql, params))\n"
    cases = {
        "pop_insert": "        params.pop(2)\n        params.insert(2, \"2099-01-01\")\n",
        "clear_extend": (
            "        params.clear()\n"
            "        params.extend([multiplier, item.stock_code, \"2099-01-01\", VWAP_LOW, VWAP_HIGH])\n"
        ),
        "alias_pop": "        _held = params\n        _held.pop(2)\n",
        "subscript": "        params[2] = \"2099-01-01\"\n",
        "augassign": "        params += [\"2099-01-01\"]\n",
    }
    for name, injected in cases.items():
        findings = _task260_scan(
            tmp_path, "c4_" + name, _TASK260_X100,
            lambda source, injected=injected: _task266_swap(
                source, append_anchor, injected + append_anchor,
            ),
        )
        red = _task260_red(findings)
        assert red, (name, [finding.describe() for finding in findings])
        assert any(
            finding.table in {"price_daily_raw", "price_daily_qfq"} for finding in red
        ), (name, [finding.describe() for finding in red])
        assert any(
            "mutat" in (finding.contract_problem or "").lower() for finding in red
        ), (name, [finding.contract_problem for finding in red])

    write_anchor = (
        "    for sql, params in guarded:\n"
        "        changed = conn.execute(sql, params).fetchall()\n"
    )
    findings = _task260_scan(
        tmp_path, "c4_write_loop", _TASK260_X100,
        lambda source: _task266_swap(
            source, write_anchor,
            "    for sql, params in guarded:\n"
            "        params.pop(2)\n"
            "        changed = conn.execute(sql, params).fetchall()\n",
        ),
    )
    red = _task260_red(findings)
    assert red, [finding.describe() for finding in findings]
    assert any(
        "mutat" in (finding.contract_problem or "").lower() for finding in red
    ), [finding.contract_problem for finding in red]


def test_task266_rows_indicator_guard_cohort_mutation_is_rejected(tmp_path: Path) -> None:
    findings = _task260_scan(
        tmp_path, "c4_rows_indicator", _TASK260_ROWS,
        lambda source: _task266_swap(
            source, _TASK260_ROWS_IND_GUARD,
            _TASK260_ROWS_IND_GUARD + "    codes.pop()\n",
        ),
    )
    red = _task260_red(findings)
    assert red, [finding.describe() for finding in findings]
    assert any(finding.table == "indicator_snapshot" for finding in red), [
        finding.describe() for finding in red
    ]
    assert any(
        "mutat" in (finding.contract_problem or "").lower() for finding in red
    ), [finding.contract_problem for finding in red]


def _task266_cross_case(tmp_path: Path, name: str, other_source: str) -> list:
    case = tmp_path / name
    case.mkdir()
    (case / "_maintenance_safety.py").write_text(
        _TASK266_HELPER.read_text(encoding="utf-8"), encoding="utf-8",
    )
    other = case / "other_script.py"
    other.write_text(other_source, encoding="utf-8")
    return scan_script(other, root=case)


def test_task266_cross_file_coverage_executor_callers_are_dynamic_sinks(
    tmp_path: Path,
) -> None:
    cases = {
        "from_import": (
            "from scripts._maintenance_safety import _coverage_query\n\n"
            "def run(conn, sql):\n"
            "    return _coverage_query(conn, sql, [], label=\"x\")\n"
        ),
        "from_import_alias": (
            "from scripts._maintenance_safety import _coverage_query as q\n\n"
            "def run(conn, sql):\n"
            "    return q(conn, sql, [], label=\"x\")\n"
        ),
        "module_attribute": (
            "from scripts import _maintenance_safety as safety\n\n"
            "def run(conn, sql):\n"
            "    return safety._coverage_query(conn, sql, [], label=\"x\")\n"
        ),
        "import_module": (
            "import scripts._maintenance_safety as safety\n\n"
            "def run(conn, sql):\n"
            "    return safety._coverage_query(conn, sql, [], label=\"x\")\n"
        ),
        "bare_import_attribute_chain": (
            "import scripts._maintenance_safety\n\n"
            "def run(conn, sql):\n"
            "    return scripts._maintenance_safety._coverage_query(conn, sql, [], label=\"x\")\n"
        ),
        "literal_delete": (
            "from scripts._maintenance_safety import _coverage_query\n\n"
            "def run(conn):\n"
            "    return _coverage_query(conn, \"DELETE FROM price_daily_raw WHERE 1=1\", [])\n"
        ),
    }
    for name, source in cases.items():
        findings = _task266_cross_case(tmp_path, name, source)
        red = _task266_red(findings)
        assert red, (name, [finding.describe() for finding in findings])
        assert any(
            finding.table in {"<dynamic>", "price_daily_raw"} for finding in red
        ), (name, [finding.describe() for finding in red])

    read_only = _task266_cross_case(
        tmp_path, "literal_readonly",
        "from scripts._maintenance_safety import _coverage_query\n\n"
        "def run(conn):\n"
        "    return _coverage_query(conn, \"SELECT 1\", [])\n",
    )
    assert _task266_red(read_only) == [], [finding.describe() for finding in read_only]
    helper_findings = scan_script(
        tmp_path / "from_import" / "_maintenance_safety.py",
        root=tmp_path / "from_import",
    )
    assert _task266_red(helper_findings) == [], [
        finding.describe() for finding in helper_findings
    ]


_TASK266_C7_MODULE_HEADER = (
    "import sqlite3\n"
    "conn = sqlite3.connect(\"x.db\")\n"
)
_TASK266_C7_MODULE_CASES = (
    ("replace", "conn.execute(\"REPLACE INTO manual_overrides (id, status) VALUES (1, 'active')\")\n"),
    ("insert", "conn.execute(\"INSERT INTO manual_overrides (id, status) VALUES (1, 'active')\")\n"),
    ("insert_or_replace", "conn.execute(\"INSERT OR REPLACE INTO manual_overrides (id, status) VALUES (1, 'active')\")\n"),
    ("executemany", "conn.executemany(\"REPLACE INTO manual_overrides (id, status) VALUES (?, ?)\", [(1, 'active')])\n"),
    ("executescript", "conn.executescript(\"INSERT INTO manual_overrides (id, status) VALUES (1, 'active');\")\n"),
    (
        "dynamic_table",
        "import sys\n"
        "table_name = sys.argv[1]\n"
        "conn.execute(f\"INSERT OR REPLACE INTO {table_name} (id, status) VALUES (?, ?)\", [1, 'active'])\n",
    ),
)


@pytest.mark.parametrize("name, statement", _TASK266_C7_MODULE_CASES)
def test_task266_module_level_sqlite_insert_replace_is_rejected(
    tmp_path: Path, name: str, statement: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / (name + ".py")
    target.write_text(_TASK266_C7_MODULE_HEADER + statement, encoding="utf-8")
    findings = scan_script(target, root=case)
    red = _task266_red(findings)
    assert red, [finding.describe() for finding in findings]
    assert all(finding.module_call for finding in red), [finding.describe() for finding in red]
    assert any(
        finding.table in {"manual_overrides", "<dynamic>"}
        and finding.op in {"insert", "replace"}
        for finding in red
    ), [finding.describe() for finding in red]


def test_task266_module_level_replace_cli_exits_nonzero(tmp_path: Path) -> None:
    case = tmp_path / "cli_replace"
    case.mkdir()
    (case / "probe.py").write_text(
        _TASK266_C7_MODULE_HEADER
        + "conn.execute(\"REPLACE INTO manual_overrides (id, status) VALUES (1, 'active')\")\n",
        encoding="utf-8",
    )
    verifier = SCRIPTS_DIR / "verify_no_dangerous_maintenance.py"
    completed = subprocess.run(
        [sys.executable, str(verifier), "--root", str(case)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert completed.returncode == 1, completed.stdout + completed.stderr
    assert "manual_overrides" in completed.stdout
    assert "VIOLATION" in completed.stdout


def _task266_guarded_function_source(sql: str) -> str:
    return "\n".join([
        "import argparse",
        "import sqlite3",
        "conn = sqlite3.connect(\"x.db\")",
        "",
        "def main(argv=None):",
        "    parser = argparse.ArgumentParser()",
        "    parser.add_argument(\"--yes\", action=\"store_true\", default=False)",
        "    args = parser.parse_args(argv)",
        "    if not args.yes:",
        "        return 0",
        f"    conn.execute({sql!r}, [1, \"active\"])",
        "    return 0",
        "",
    ])


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO manual_overrides (id, status) VALUES (?, ?)",
        "REPLACE INTO manual_overrides (id, status) VALUES (?, ?)",
        "INSERT OR REPLACE INTO manual_overrides (id, status) VALUES (?, ?)",
    ],
)
def test_task266_function_scoped_guarded_insert_is_not_a_false_positive(
    tmp_path: Path, sql: str,
) -> None:
    case = tmp_path / "guarded_insert"
    case.mkdir()
    target = case / "guarded_insert.py"
    target.write_text(_task266_guarded_function_source(sql), encoding="utf-8")
    findings = scan_script(target, root=case)
    assert _task266_red(findings) == [], [finding.describe() for finding in findings]
    assert any(
        finding.table == "manual_overrides"
        and finding.op in {"insert", "replace"}
        and finding.has_guard
        for finding in findings
    ), [finding.describe() for finding in findings]


def test_task266_function_scoped_unguarded_insert_is_still_rejected(tmp_path: Path) -> None:
    case = tmp_path / "unguarded_insert"
    case.mkdir()
    target = case / "unguarded_insert.py"
    target.write_text(
        "import sqlite3\n"
        "conn = sqlite3.connect(\"x.db\")\n"
        "\n"
        "def write_overrides(conn):\n"
        "    conn.execute(\"INSERT INTO manual_overrides (id, status) VALUES (?, ?)\", [1, \"active\"])\n",
        encoding="utf-8",
    )
    findings = scan_script(target, root=case)
    red = _task266_red(findings)
    assert red, [finding.describe() for finding in findings]
    assert any(
        finding.table == "manual_overrides" and finding.op == "insert" for finding in red
    ), [finding.describe() for finding in red]


def test_task266_clean_overrides_guarded_delete_stays_clean() -> None:
    findings = scan_script(SCRIPTS_DIR / "_clean_overrides.py", root=SCRIPTS_DIR)
    assert _task266_red(findings) == [], [finding.describe() for finding in findings]
    assert any(
        finding.table == "manual_overrides"
        and finding.op == "delete"
        and finding.has_guard
        for finding in findings
    ), [finding.describe() for finding in findings]


def test_task266_unguarded_function_dynamic_insert_is_rejected(tmp_path: Path) -> None:
    case = tmp_path / "unguarded_dynamic"
    case.mkdir()
    target = case / "unguarded_dynamic.py"
    target.write_text(
        "import sqlite3\n"
        "conn = sqlite3.connect(\"x.db\")\n"
        "\n"
        "def seed(conn, table):\n"
        "    conn.execute(\"INSERT INTO \" + table + \" VALUES (1)\")\n",
        encoding="utf-8",
    )
    findings = scan_script(target, root=case)
    red = _task266_red(findings)
    assert red, [finding.describe() for finding in findings]
    assert any(
        finding.table == "<dynamic>" and finding.op == "insert" for finding in red
    ), [finding.describe() for finding in red]


def test_task266_guarded_function_dynamic_insert_is_a_controlled_write(
    tmp_path: Path,
) -> None:
    case = tmp_path / "guarded_dynamic"
    case.mkdir()
    target = case / "guarded_dynamic.py"
    target.write_text(
        "\n".join([
            "import argparse",
            "import sqlite3",
            "import sys",
            "conn = sqlite3.connect(\"x.db\")",
            "",
            "def main(argv=None):",
            "    parser = argparse.ArgumentParser()",
            "    parser.add_argument(\"--yes\", action=\"store_true\", default=False)",
            "    args = parser.parse_args(argv)",
            "    if not args.yes:",
            "        return 0",
            "    table_name = sys.argv[2]",
            "    conn.execute(",
            "        f\"INSERT INTO {table_name} (id, status) VALUES (?, ?)\", [1, \"active\"]",
            "    )",
            "    return 0",
            "",
        ]),
        encoding="utf-8",
    )
    findings = scan_script(target, root=case)
    assert _task266_red(findings) == [], [finding.describe() for finding in findings]
    assert any(
        finding.table == "<dynamic>"
        and finding.op in {"insert", "replace"}
        and finding.has_guard
        for finding in findings
    ), [finding.describe() for finding in findings]


# --------------------------------------------------------------------------- #
# task-270: second-round C3/C6/C4/C5 + C7 partial-dynamic SQL blockers.
# --------------------------------------------------------------------------- #
_TASK270_OFFSET_ANCHOR = '    where_start_offset = tokens[where_index].end'
_TASK270_FROM_OFFSET_ANCHOR = '        from_start_offset = tokens[from_index].end'
_TASK270_SCHEMA_ANCHOR = '    _validate_coverage_backup_schema(conn, resolved_backup, key_tuple)'
_TASK270_X100 = SCRIPTS_DIR / "repair_star_volume_x100.py"


def _task270_helper_scan(tmp_path: Path, name: str, mutate) -> list:
    source = _TASK266_HELPER.read_text(encoding="utf-8")
    mutated = mutate(source)
    assert mutated != source, f"{name}: mutation did not change helper"
    case = tmp_path / name
    case.mkdir()
    target = case / "_maintenance_safety.py"
    target.write_text(mutated, encoding="utf-8")
    return scan_script(target, root=case)


def test_task270_c3_offset_and_index_rebindings_fail_closed(tmp_path: Path) -> None:
    cases = {
        "where_offset_shift": lambda s: _task266_swap(
            s, _TASK270_OFFSET_ANCHOR,
            '    where_start_offset = update_sql.lower().find(" or ") + 4',
        ),
        "where_index_rebind": lambda s: _task266_swap(
            s, _TASK270_OFFSET_ANCHOR,
            '    where_index = 0\n' + _TASK270_OFFSET_ANCHOR,
        ),
        "from_offset_shift": lambda s: _task266_swap(
            s, _TASK270_FROM_OFFSET_ANCHOR,
            '        from_start_offset = update_sql.lower().find(" from ") + 5',
        ),
        "where_offset_plus_one": lambda s: _task266_swap(
            s, _TASK270_OFFSET_ANCHOR,
            '    where_start_offset = tokens[where_index].end + 1',
        ),
    }
    for name, mutate in cases.items():
        findings = _task270_helper_scan(tmp_path, name, mutate)
        red = _task266_red(findings)
        assert red, (name, [finding.describe() for finding in findings])
        assert any(finding.table == "<dynamic>" for finding in red), (name, [f.describe() for f in red])


def test_task270_c6_primary_key_rebind_before_schema_fails_closed(tmp_path: Path) -> None:
    def mutate(source: str) -> str:
        return _task266_swap(
            source, _TASK270_SCHEMA_ANCHOR,
            '    primary_key = ("stock_code",)\n'
            '    key_tuple = tuple(primary_key)\n' + _TASK270_SCHEMA_ANCHOR,
        )

    findings = _task270_helper_scan(tmp_path, "pk_subset", mutate)
    red = _task266_red(findings)
    assert red, [finding.describe() for finding in findings]
    assert any(finding.table == "<dynamic>" for finding in red), [f.describe() for f in red]


def test_task270_c4_nested_local_def_mutations_are_rejected(tmp_path: Path) -> None:
    append_old = "        guarded.append((sql, params))\n"
    write_old = (
        "    for sql, params in guarded:\n"
        "        changed = conn.execute(sql, params).fetchall()\n"
    )
    cases = {
        "append_nested_def": lambda s: _task266_swap(
            s, append_old,
            "        def _mutate_local():\n"
            "            params.pop(2)\n"
            "        _mutate_local()\n" + append_old,
        ),
        "write_nested_def": lambda s: _task266_swap(
            s, write_old,
            "    for sql, params in guarded:\n"
            "        def _mutate_local():\n"
            "            params.pop(2)\n"
            "        _mutate_local()\n"
            "        changed = conn.execute(sql, params).fetchall()\n",
        ),
        "nested_def_defined_earlier_called_in_range": lambda s: _task266_swap(
            s,
            "    guarded: list[tuple[str, list[Any]]] = []\n",
            "    guarded: list[tuple[str, list[Any]]] = []\n"
            "    def _mutate_any(target):\n"
            "        target.pop(2)\n",
        ).replace(append_old, "        _mutate_any(params)\n" + append_old, 1),
        "lambda_nested_mutator": lambda s: _task266_swap(
            s, append_old,
            "        _mutate_local = lambda: params.pop(2)\n"
            "        _mutate_local()\n" + append_old,
        ),
    }
    for name, mutate in cases.items():
        findings = _task260_scan(tmp_path, "c4_" + name, _TASK260_X100, mutate)
        red = _task260_red(findings)
        assert red, (name, [finding.describe() for finding in findings])
        assert any(finding.table in {"price_daily_raw", "price_daily_qfq"} for finding in red), (
            name, [finding.describe() for finding in red]
        )
        assert any("mutat" in (finding.contract_problem or "").lower() for finding in red), (
            name, [finding.contract_problem for finding in red]
        )


def test_task270_c5_module_object_alias_chains_are_rejected(tmp_path: Path) -> None:
    cases = {
        "alias_module_var": (
            "import scripts._maintenance_safety as m\n"
            "q = m\n\n"
            "def run(conn, sql):\n"
            "    return q._coverage_query(conn, sql, [], label=\"x\")\n"
        ),
        "module_from_import_alias": (
            "from scripts import _maintenance_safety\n"
            "m = _maintenance_safety\n\n"
            "def run(conn, sql):\n"
            "    return m._coverage_query(conn, sql, [], label=\"x\")\n"
        ),
        "bare_import_attr_alias": (
            "import scripts._maintenance_safety\n"
            "m = scripts._maintenance_safety\n\n"
            "def run(conn, sql):\n"
            "    return m._coverage_query(conn, sql, [], label=\"x\")\n"
        ),
    }
    for name, source in cases.items():
        findings = _task266_cross_case(tmp_path, name, source)
        red = _task266_red(findings)
        assert red, (name, [finding.describe() for finding in findings])
        assert any(finding.table == "<dynamic>" for finding in red), (name, [f.describe() for f in red])


_TASK270_C7_PARTIAL_CASES = {
    "dynamic_kw_before_into": (
        "import sqlite3\nimport sys\nconn = sqlite3.connect(\"x.db\")\n"
        "kw = sys.argv[1]\n"
        "conn.execute(f\"INSERT {kw} INTO manual_overrides (id, status) VALUES (?, ?)\", [1, \"active\"])\n"
    ),
    "dynamic_op_into": (
        "import sqlite3\nimport sys\nconn = sqlite3.connect(\"x.db\")\n"
        "op = sys.argv[1]\n"
        "conn.execute(op + \" INTO manual_overrides (id, status) VALUES (?, ?)\", [1, \"active\"])\n"
    ),
    "dynamic_kw_between_insert_and_table": (
        "import sqlite3\nimport sys\nconn = sqlite3.connect(\"x.db\")\n"
        "kw = sys.argv[1]\n"
        "conn.execute(f\"INSERT {kw} manual_overrides (id, status) VALUES (1, 1)\")\n"
    ),
    "dynamic_op_from": (
        "import sqlite3\nimport sys\nconn = sqlite3.connect(\"x.db\")\n"
        "op = sys.argv[1]\n"
        "conn.execute(op + \" FROM manual_overrides WHERE id = ?\", [1])\n"
    ),
    "function_dynamic_kw": (
        "import sqlite3\nimport sys\nconn = sqlite3.connect(\"x.db\")\n"
        "kw = sys.argv[1]\n"
        "def run():\n"
        "    conn.execute(f\"INSERT {kw} INTO manual_overrides (id, status) VALUES (?, ?)\", [1, \"active\"])\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK270_C7_PARTIAL_CASES.items()))
def test_task270_c7_partial_dynamic_sql_is_rejected(
    tmp_path: Path, name: str, source: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    findings = scan_script(target, root=case)
    red = _task266_red(findings)
    assert red, (name, [finding.describe() for finding in findings])
    assert any(
        finding.table == "<dynamic>" and finding.op in {"execute", "insert", "replace"}
        for finding in red
    ), (name, [finding.describe() for finding in red])


def test_task270_c7_partial_dynamic_sql_cli_rejects(tmp_path: Path) -> None:
    case = tmp_path / "cli_partial"
    case.mkdir()
    (case / "probe.py").write_text(
        _TASK270_C7_PARTIAL_CASES["dynamic_kw_before_into"], encoding="utf-8",
    )
    verifier = SCRIPTS_DIR / "verify_no_dangerous_maintenance.py"
    completed = subprocess.run(
        [sys.executable, str(verifier), "--root", str(case)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 1, completed.stdout + completed.stderr
    assert "VIOLATION" in completed.stdout


def test_task270_c7_function_guarded_dynamic_insert_obeys_static_contract(
    tmp_path: Path,
) -> None:
    case = tmp_path / "guarded_dynamic_entrypoint"
    case.mkdir()
    target = case / "probe.py"
    target.write_text(
        "\n".join([
            "import argparse",
            "import sqlite3",
            "import sys",
            "conn = sqlite3.connect(\"x.db\")",
            "",
            "def main(argv=None):",
            "    parser = argparse.ArgumentParser()",
            "    parser.add_argument(\"--yes\", action=\"store_true\", default=False)",
            "    args = parser.parse_args(argv)",
            "    if not args.yes:",
            "        return 0",
            "    table = sys.argv[2]",
            "    conn.execute(f\"INSERT INTO {table} (id, status) VALUES (?, ?)\", [1, \"active\"])",
            "    return 0",
            "",
            "if __name__ == \"__main__\":",
            "    raise SystemExit(main())",
            "",
        ]),
        encoding="utf-8",
    )
    findings = scan_script(target, root=case)
    red = _task266_red(findings)
    assert red, [finding.describe() for finding in findings]
    assert any(
        finding.table == "<dynamic>" and finding.op == "insert" for finding in red
    ), [finding.describe() for finding in red]
    text = " | ".join(finding.contract_problem or "" for finding in red)
    assert "transaction" in text or "writer lock" in text, text


def test_task270_c7_restore_and_rebuild_dynamic_boundary_stays_clean() -> None:
    for name in ("rebuild_duckdb.py", "restore_cashflow_from_backup.py"):
        findings = scan_script(SCRIPTS_DIR / name, root=SCRIPTS_DIR)
        assert _task266_red(findings) == [], (name, [f.describe() for f in findings])
        assert any(
            finding.table == "<dynamic>" and finding.op in {"insert", "replace"}
            for finding in findings
        ), (name, [finding.describe() for finding in findings])


# --- runtime counterexamples (isolated in-memory DuckDB + tmp_path) --------- #
def _task270_load_helper(tmp_path: Path, name: str, old: str, new: str):
    import importlib.util
    source = _TASK266_HELPER.read_text(encoding="utf-8")
    mutated = _task266_swap(source, old, new)
    target = tmp_path / f"{name}.py"
    target.write_text(mutated, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(f"task270_{name}", target)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _task270_conn_and_paths(tmp_path: Path, label: str):
    import duckdb

    from app.core.storage.path_policy import DatabasePathSet, VdEnv
    run_root = tmp_path / label
    run_root.mkdir()
    paths = DatabasePathSet(
        env=VdEnv.TEST,
        duckdb_path=run_root / "valuedashboard.duckdb",
        sqlite_path=run_root / "valuedashboard.sqlite",
        run_root=run_root,
    ).validate()
    backup_dir = run_root / "backup"
    backup_dir.mkdir()
    conn = duckdb.connect()
    conn.execute(
        "CREATE TABLE price_daily_raw("
        "stock_code VARCHAR, trade_date DATE, volume DOUBLE, turnover DOUBLE, close DOUBLE)"
    )
    conn.executemany(
        "INSERT INTO price_daily_raw VALUES (?, CAST(? AS DATE), ?, ?, ?)",
        [
            ("688111", "2026-07-31", 100.0, 10.0, 10.0),
            ("688111", "2026-08-03", 200.0, 20.0, 10.0),
            ("688222", "2026-07-31", 50.0, 10.0, 10.0),
            ("600519", "2026-07-31", 5000.0, 100.0, 10.0),
            ("682001", "2026-07-31", 10.0, 10.0, 10.0),
        ],
    )
    return conn, paths, backup_dir


def _task270_copy(conn, select_sql: str, backup_dir: Path):
    backup = backup_dir / "price_daily_raw.parquet"
    literal = "'" + str(backup).replace("'", "''") + "'"
    conn.execute(f"COPY ({select_sql}) TO {literal} (FORMAT PARQUET)")
    return backup


def test_task270_c3_where_offset_runtime_bypass_is_reproduced(tmp_path: Path) -> None:
    from scripts._maintenance_safety import BackupCoverageError, require_update_backup_coverage
    sql = (
        "UPDATE price_daily_raw SET volume = volume / 100.0 "
        "WHERE 1=1 OR stock_code LIKE '688%'"
    )
    mutated = _task270_load_helper(
        tmp_path, "offset_shift", _TASK270_OFFSET_ANCHOR,
        '    where_start_offset = update_sql.lower().find(" or ") + 4',
    )
    baseline_scan = scan_script(
        tmp_path / "offset_shift.py", root=tmp_path,
    )
    assert _task266_red(baseline_scan), [f.describe() for f in baseline_scan]

    # Baseline guard rejects the narrowed selection (missing 2 unbacked keys).
    conn, paths, backup_dir = _task270_conn_and_paths(tmp_path, "c3_baseline")
    backup = _task270_copy(
        conn, "SELECT * FROM price_daily_raw WHERE stock_code LIKE '688%'", backup_dir,
    )
    conn.execute("BEGIN TRANSACTION")
    with pytest.raises(BackupCoverageError):
        require_update_backup_coverage(
            conn, table="price_daily_raw", update_sql=sql, params=[],
            primary_key=("stock_code", "trade_date"), backup_path=backup,
            backup_dir=backup_dir, paths=paths,
        )
    conn.execute("ROLLBACK")
    conn.close()

    # Mutated helper accepts target=3 / backup=3; the real UPDATE then writes
    # 600519 and 682001 without any backup row around them.
    conn, paths, backup_dir = _task270_conn_and_paths(tmp_path, "c3_mutated")
    backup = _task270_copy(
        conn, "SELECT * FROM price_daily_raw WHERE stock_code LIKE '688%'", backup_dir,
    )
    conn.execute("BEGIN TRANSACTION")
    report = mutated.require_update_backup_coverage(
        conn, table="price_daily_raw", update_sql=sql, params=[],
        primary_key=("stock_code", "trade_date"), backup_path=backup,
        backup_dir=backup_dir, paths=paths,
    )
    assert (report.target_row_count, report.backup_row_count) == (3, 3)
    before = conn.execute(
        "SELECT stock_code, volume FROM price_daily_raw ORDER BY stock_code, trade_date"
    ).fetchall()
    conn.execute(sql)
    after = conn.execute(
        "SELECT stock_code, volume FROM price_daily_raw ORDER BY stock_code, trade_date"
    ).fetchall()
    changed = [(a[0], b[0]) for a, b in zip(before, after, strict=True) if a[1] != b[1]]
    assert ("600519", "600519") in changed and ("682001", "682001") in changed, changed
    conn.execute("ROLLBACK")
    conn.close()


def test_task270_c6_primary_key_runtime_bypass_is_reproduced(tmp_path: Path) -> None:
    from scripts._maintenance_safety import BackupCoverageError, require_update_backup_coverage
    sql = "UPDATE price_daily_raw SET volume = volume / 100.0 WHERE stock_code LIKE '688%'"
    backup_sql = (
        "SELECT * FROM price_daily_raw WHERE stock_code = '688111' "
        "UNION ALL SELECT stock_code, DATE '2026-01-01' AS trade_date, volume, turnover, close "
        "FROM price_daily_raw WHERE stock_code = '688222'"
    )
    mutated = _task270_load_helper(
        tmp_path, "pk_subset", _TASK270_SCHEMA_ANCHOR,
        '    primary_key = ("stock_code",)\n'
        '    key_tuple = tuple(primary_key)\n' + _TASK270_SCHEMA_ANCHOR,
    )
    scan = scan_script(tmp_path / "pk_subset.py", root=tmp_path)
    assert _task266_red(scan), [f.describe() for f in scan]

    conn, paths, backup_dir = _task270_conn_and_paths(tmp_path, "c6_baseline")
    backup = _task270_copy(conn, backup_sql, backup_dir)
    conn.execute("BEGIN TRANSACTION")
    with pytest.raises(BackupCoverageError):
        require_update_backup_coverage(
            conn, table="price_daily_raw", update_sql=sql, params=[],
            primary_key=("stock_code", "trade_date"), backup_path=backup,
            backup_dir=backup_dir, paths=paths,
        )
    conn.execute("ROLLBACK")
    conn.close()

    conn, paths, backup_dir = _task270_conn_and_paths(tmp_path, "c6_mutated")
    backup = _task270_copy(conn, backup_sql, backup_dir)
    conn.execute("BEGIN TRANSACTION")
    report = mutated.require_update_backup_coverage(
        conn, table="price_daily_raw", update_sql=sql, params=[],
        primary_key=("stock_code", "trade_date"), backup_path=backup,
        backup_dir=backup_dir, paths=paths,
    )
    assert (report.target_row_count, report.backup_row_count) == (3, 3)
    before = conn.execute(
        "SELECT stock_code, strftime(trade_date, '%Y-%m-%d'), volume "
        "FROM price_daily_raw ORDER BY stock_code, trade_date"
    ).fetchall()
    conn.execute(sql)
    after = conn.execute(
        "SELECT stock_code, strftime(trade_date, '%Y-%m-%d'), volume "
        "FROM price_daily_raw ORDER BY stock_code, trade_date"
    ).fetchall()
    changed = [
        (a[0], a[1]) for a, b in zip(before, after, strict=True)
        if a[2] != b[2] and (a[0], a[1]) == ("688222", "2026-07-31")
    ]
    assert changed == [("688222", "2026-07-31")], (before, after)
    conn.execute("ROLLBACK")
    conn.close()


def test_task270_c4_nested_def_runtime_guard_bypass_is_reproduced(tmp_path: Path) -> None:
    import importlib.util
    from types import SimpleNamespace

    import duckdb

    from app.core.storage.path_policy import DatabasePathSet, VdEnv

    old = "        guarded.append((sql, params))\n"
    new = (
        "        def _mutate_local():\n"
        "            params.pop(1)\n"
        "            params.insert(1, \"600519\")\n"
        "        _mutate_local()\n" + old
    )
    base = _TASK270_X100.read_text(encoding="utf-8")
    mutated_source = _task266_swap(base, old, new)
    target = tmp_path / "x100_mut.py"
    target.write_text(mutated_source, encoding="utf-8")
    scan = scan_script(target, root=tmp_path)
    assert _task266_red(scan), [f.describe() for f in scan]
    assert any(
        "mutat" in (finding.contract_problem or "").lower()
        for finding in _task266_red(scan)
    ), [finding.contract_problem for finding in _task266_red(scan)]

    spec = importlib.util.spec_from_file_location("task270_x100_mut", target)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    run_root = tmp_path / "x100_run"
    run_root.mkdir()
    paths = DatabasePathSet(
        env=VdEnv.TEST,
        duckdb_path=run_root / "valuedashboard.duckdb",
        sqlite_path=run_root / "valuedashboard.sqlite",
        run_root=run_root,
    ).validate()
    backup_dir = run_root / "backup"
    backup_dir.mkdir()
    conn = duckdb.connect()
    conn.execute(
        "CREATE TABLE price_daily_raw(stock_code VARCHAR, trade_date DATE, "
        "volume DOUBLE, turnover DOUBLE, close DOUBLE)"
    )
    conn.executemany(
        "INSERT INTO price_daily_raw VALUES (?, CAST(? AS DATE), ?, ?, ?)",
        [
            ("688001", "2026-07-31", 1000.0, 1_000_000.0, 10.0),
            ("600519", "2026-07-31", 5000.0, 5_000_000.0, 10.0),
        ],
    )
    backup = backup_dir / "price_daily_raw.parquet"
    literal = "'" + str(backup).replace("'", "''") + "'"
    conn.execute(
        f"COPY (SELECT * FROM price_daily_raw WHERE stock_code = '688001') "
        f"TO {literal} (FORMAT PARQUET)"
    )
    plan = SimpleNamespace(
        items=[SimpleNamespace(stock_code="688001", boundary="2026-07-31")],
    )
    conn.execute("BEGIN TRANSACTION")
    before = dict(conn.execute(
        "SELECT stock_code, volume FROM price_daily_raw"
    ).fetchall())
    module._apply_table(
        conn, "price_daily_raw", plan, 2.0, backup_dir=backup_dir, paths=paths,
    )
    after = dict(conn.execute(
        "SELECT stock_code, volume FROM price_daily_raw"
    ).fetchall())
    assert before["600519"] != after["600519"], (before, after)
    assert before["688001"] == after["688001"], (before, after)
    conn.execute("ROLLBACK")
    conn.close()


def test_task270_c7_partial_dynamic_import_time_write_is_reproduced(
    tmp_path: Path,
) -> None:
    import sqlite3
    db = tmp_path / "x.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE manual_overrides(id INTEGER, status TEXT)")
    conn.commit()
    conn.close()
    case = tmp_path / "runtime_case"
    case.mkdir()
    target = case / "probe.py"
    target.write_text(
        "import sqlite3\nimport sys\n"
        "conn = sqlite3.connect(sys.argv[2])\n"
        "kw = sys.argv[1]\n"
        "conn.execute(f\"INSERT {kw} INTO manual_overrides (id, status) VALUES (?, ?)\", [1, \"active\"])\n"
        "conn.commit()\n",
        encoding="utf-8",
    )
    findings = scan_script(target, root=case)
    assert _task266_red(findings), [f.describe() for f in findings]
    completed = subprocess.run(
        [sys.executable, str(target), "", str(db)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT id, status FROM manual_overrides").fetchall()
    conn.close()
    assert rows == [(1, "active")], rows


# --------------------------------------------------------------------------- #
# task-271: third-round C3/C6/C4/C5 + C7 recheck.  Trusted coverage-helper
# content identity (no filename/function allowlist), module-level lambda
# mutation, AnnAssign/walrus/scripts-import aliases, generic dynamic tails
# and CTE dynamic operators.
# --------------------------------------------------------------------------- #
_TASK271_WHERE_COND = '            elif lowered == "where":'
_TASK271_PARSER_CALL = (
    "        table=table,\n"
    "        primary_key=key_tuple,\n"
    "        params=param_values,"
)


def _task271_helper_copy_scan(tmp_path: Path, name: str, mutate=None) -> list:
    case = tmp_path / name
    case.mkdir()
    source = _TASK266_HELPER.read_text(encoding="utf-8")
    mutated = source if mutate is None else mutate(source)
    if mutate is not None:
        assert mutated != source, f"{name}: mutation did not change helper"
    target = case / "_maintenance_safety.py"
    target.write_text(mutated, encoding="utf-8")
    return scan_script(target, root=case)


def test_task271_helper_identity_baseline_and_tamper_fail_closed(tmp_path: Path) -> None:
    canonical = scan_script(_TASK266_HELPER, root=SCRIPTS_DIR)
    assert _task266_red(canonical) == [], [f.describe() for f in canonical]

    pristine = _task271_helper_copy_scan(tmp_path, "pristine_copy")
    assert _task266_red(pristine) == [], [f.describe() for f in pristine]

    mutations = {
        "c3_condition_or": lambda s: _task266_swap(
            s, _TASK271_WHERE_COND, '            elif lowered == "or":',
        ),
        "c6_parser_key_zero": lambda s: _task266_swap(
            s, _TASK271_PARSER_CALL,
            '        table=table,\n'
            '        primary_key=("stock_code", "trade_date FROM price_daily_raw WHERE 1=0 --"),\n'
            '        params=param_values,',
        ),
        "c6_parser_key_subset": lambda s: _task266_swap(
            s, _TASK271_PARSER_CALL,
            '        table=table,\n'
            '        primary_key=("stock_code",),\n'
            '        params=param_values,',
        ),
        "c3_offset_shift": lambda s: _task266_swap(
            s, _TASK270_OFFSET_ANCHOR,
            '    where_start_offset = update_sql.lower().find(" or ") + 4',
        ),
        "c6_primary_key_subset": lambda s: _task266_swap(
            s, _TASK270_SCHEMA_ANCHOR,
            '    primary_key = ("stock_code",)\n'
            '    key_tuple = tuple(primary_key)\n' + _TASK270_SCHEMA_ANCHOR,
        ),
    }
    for name, mutate in mutations.items():
        findings = _task271_helper_copy_scan(tmp_path, name, mutate)
        red = _task266_red(findings)
        assert red, (name, [f.describe() for f in findings])
        assert any(f.table == "<helper-integrity>" for f in red), (
            name, [f.describe() for f in red]
        )
        assert any(f.table == "<dynamic>" for f in red), (
            name, [f.describe() for f in red]
        )


def test_task271_helper_identity_disables_product_guard_proofs(tmp_path: Path) -> None:
    base = _TASK270_X100.read_text(encoding="utf-8")
    for label, helper_source in (
        ("pristine", _TASK266_HELPER.read_text(encoding="utf-8")),
        ("tampered", _task266_swap(
            _TASK266_HELPER.read_text(encoding="utf-8"),
            _TASK271_WHERE_COND, '            elif lowered == "or":',
        )),
    ):
        case = tmp_path / label
        case.mkdir()
        (case / "_maintenance_safety.py").write_text(helper_source, encoding="utf-8")
        target = case / "repair_star_volume_x100.py"
        target.write_text(base, encoding="utf-8")
        findings = scan_script(target, root=case)
        red = _task266_red(findings)
        if label == "pristine":
            assert red == [], [f.describe() for f in findings]
            assert not any(f.table == "<helper-integrity>" for f in findings)
        else:
            assert red, [f.describe() for f in findings]
            assert any(f.table == "<helper-integrity>" for f in red), [
                f.describe() for f in red
            ]


def test_task271_c4_module_lambda_mutator_is_rejected(tmp_path: Path) -> None:
    append_old = "        guarded.append((sql, params))\n"
    write_old = (
        "    for sql, params in guarded:\n"
        "        changed = conn.execute(sql, params).fetchall()\n"
    )
    cases = {
        "module_lambda": lambda s: _task266_swap(
            s, "def _apply_table(",
            "_mutate_module_lambda = lambda values: values.pop(2)\n\n\n"
            "def _apply_table(",
        ).replace(append_old, "        _mutate_module_lambda(params)\n" + append_old, 1),
        "module_lambda_alias": lambda s: _task266_swap(
            s, "def _apply_table(",
            "_mutate_module_lambda = lambda values: values.pop(2)\n"
            "_mutate_module_alias = _mutate_module_lambda\n\n\n"
            "def _apply_table(",
        ).replace(append_old, "        _mutate_module_alias(params)\n" + append_old, 1),
        "module_lambda_write_loop": lambda s: _task266_swap(
            s, "def _apply_table(",
            "_mutate_module_lambda = lambda values: values.pop(2)\n\n\n"
            "def _apply_table(",
        ).replace(write_old, write_old.replace(
            "        changed = conn.execute(sql, params).fetchall()\n",
            "        _mutate_module_lambda(params)\n"
            "        changed = conn.execute(sql, params).fetchall()\n",
        ), 1),
    }
    for name, mutate in cases.items():
        findings = _task260_scan(tmp_path, "c4_" + name, _TASK260_X100, mutate)
        red = _task260_red(findings)
        assert red, (name, [f.describe() for f in findings])
        assert any(f.table in {"price_daily_raw", "price_daily_qfq"} for f in red), (
            name, [f.describe() for f in red]
        )
        assert any("mutat" in (f.contract_problem or "").lower() for f in red), (
            name, [f.contract_problem for f in red]
        )


def test_task271_c5_annassign_walrus_and_scripts_import_chains(tmp_path: Path) -> None:
    cases = {
        "annassign_module": (
            "import scripts._maintenance_safety as m\n"
            "q: object = m\n\n"
            "def run(conn, sql):\n"
            "    return q._coverage_query(conn, sql, [], label=\"x\")\n"
        ),
        "annassign_function": (
            "from scripts._maintenance_safety import _coverage_query\n"
            "q: object = _coverage_query\n\n"
            "def run(conn, sql):\n"
            "    return q(conn, sql, [], label=\"x\")\n"
        ),
        "walrus_module": (
            "import scripts._maintenance_safety as m\n\n"
            "def run(conn, sql):\n"
            "    return (q := m)._coverage_query(conn, sql, [], label=\"x\")\n"
        ),
        "walrus_function": (
            "from scripts._maintenance_safety import _coverage_query\n\n"
            "def run(conn, sql):\n"
            "    return (q := _coverage_query)(conn, sql, [], label=\"x\")\n"
        ),
        "import_scripts_plus_as": (
            "import scripts\n"
            "import scripts._maintenance_safety as m\n\n"
            "def run(conn, sql):\n"
            "    return scripts._maintenance_safety._coverage_query(conn, sql, [], label=\"x\")\n"
        ),
        "import_scripts_alias_plus_as": (
            "import scripts as s\n"
            "import scripts._maintenance_safety as m\n\n"
            "def run(conn, sql):\n"
            "    return s._maintenance_safety._coverage_query(conn, sql, [], label=\"x\")\n"
        ),
        "import_scripts_from_import": (
            "import scripts\n"
            "from scripts import _maintenance_safety\n\n"
            "def run(conn, sql):\n"
            "    return scripts._maintenance_safety._coverage_query(conn, sql, [], label=\"x\")\n"
        ),
    }
    for name, source in cases.items():
        findings = _task266_cross_case(tmp_path, name, source)
        red = _task266_red(findings)
        assert red, (name, [f.describe() for f in findings])
        assert any(f.table == "<dynamic>" for f in red), (name, [f.describe() for f in red])

    for name, source in {
        "annassign_readonly": (
            "from scripts._maintenance_safety import _coverage_query\n"
            "q: object = _coverage_query\n\n"
            "def run(conn):\n"
            "    return q(conn, \"SELECT 1\", [])\n"
        ),
        "scripts_import_readonly": (
            "import scripts as s\n"
            "import scripts._maintenance_safety as m\n\n"
            "def run(conn):\n"
            "    return s._maintenance_safety._coverage_query(conn, \"SELECT 1\", [])\n"
        ),
    }.items():
        findings = _task266_cross_case(tmp_path, name, source)
        assert _task266_red(findings) == [], (name, [f.describe() for f in findings])


_TASK271_C7_HEAD = (
    "import sqlite3\n"
    "import sys\n"
    "conn = sqlite3.connect(\"x.db\")\n"
    "rest = sys.argv[1]\n"
)
_TASK271_C7_CASES = {
    "select_tail_execute": _TASK271_C7_HEAD + "conn.execute(f\"SELECT 1; {rest}\")\n",
    "select_tail_executescript": _TASK271_C7_HEAD + "conn.executescript(f\"SELECT 1; {rest}\")\n",
    "select_tail_concat": _TASK271_C7_HEAD + "conn.execute(\"SELECT 1; \" + rest)\n",
    "expr_only": _TASK271_C7_HEAD + "conn.execute(f\"{rest}\")\n",
    "full_var": _TASK271_C7_HEAD + "conn.execute(rest)\n",
    "tail_no_semicolon": _TASK271_C7_HEAD + "conn.execute(f\"SELECT 1 {rest}\")\n",
    "function_select_tail": (
        "import sqlite3\nimport sys\nconn = sqlite3.connect(\"x.db\")\n"
        "def run():\n    rest = sys.argv[1]\n    conn.execute(f\"SELECT 1; {rest}\")\n"
    ),
    "cte_dynamic_delete": (
        "import sqlite3\nimport sys\nconn = sqlite3.connect(\"x.db\")\nop = sys.argv[1]\n"
        "conn.execute(\"WITH x AS (SELECT 1) \" + op + \" FROM manual_overrides WHERE id = ?\", [1])\n"
    ),
    "cte_dynamic_insert": (
        "import sqlite3\nimport sys\nconn = sqlite3.connect(\"x.db\")\nop = sys.argv[1]\n"
        "conn.execute(f\"WITH x AS (SELECT 1) {op} INTO manual_overrides (id, status) VALUES (?, ?)\", [1, \"active\"])\n"
    ),
    "cte_dynamic_insert_concat": (
        "import sqlite3\nimport sys\nconn = sqlite3.connect(\"x.db\")\nop = sys.argv[1]\n"
        "conn.execute(\"WITH x AS (SELECT 1) \" + op + \" INTO manual_overrides (id, status) VALUES (?, ?)\", [1, \"active\"])\n"
    ),
    "function_cte_dynamic_op": (
        "import sqlite3\nimport sys\nconn = sqlite3.connect(\"x.db\")\n"
        "def run(op):\n    conn.execute(\"WITH x AS (SELECT 1) \" + op + \" FROM manual_overrides WHERE id = ?\", [1])\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK271_C7_CASES.items()))
def test_task271_c7_dynamic_tails_and_cte_ops_are_rejected(
    tmp_path: Path, name: str, source: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    findings = scan_script(target, root=case)
    red = _task266_red(findings)
    assert red, (name, [f.describe() for f in findings])
    assert any(
        f.table == "<dynamic>" and f.op in {"execute", "delete", "insert", "update"}
        for f in red
    ), (name, [f.describe() for f in red])


def test_task271_c7_dynamic_tail_cli_exits_nonzero(tmp_path: Path) -> None:
    case = tmp_path / "cli_select_tail"
    case.mkdir()
    (case / "probe.py").write_text(_TASK271_C7_CASES["select_tail_execute"], encoding="utf-8")
    verifier = SCRIPTS_DIR / "verify_no_dangerous_maintenance.py"
    completed = subprocess.run(
        [sys.executable, str(verifier), "--root", str(case)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 1, completed.stdout + completed.stderr
    assert "VIOLATION" in completed.stdout


def test_task271_c7_legit_parameterized_and_dynamic_selects_stay_clean(
    tmp_path: Path,
) -> None:
    controls = {
        "param_select": (
            "import sqlite3\nconn = sqlite3.connect(\"x.db\")\n"
            "def q(conn, code):\n"
            "    return conn.execute(\"SELECT * FROM manual_overrides WHERE id = ?\", [code]).fetchall()\n"
        ),
        "between_select": (
            "import sqlite3\nconn = sqlite3.connect(\"x.db\")\n"
            "def q(conn, a, b):\n"
            "    return conn.execute(\"SELECT * FROM manual_overrides WHERE id BETWEEN ? AND ?\", [a, b]).fetchall()\n"
        ),
        "in_select": (
            "import sqlite3\nconn = sqlite3.connect(\"x.db\")\n"
            "def q(conn, a, b):\n"
            "    return conn.execute(\"SELECT * FROM manual_overrides WHERE id IN (?, ?)\", [a, b]).fetchall()\n"
        ),
        "cte_select": (
            "import sqlite3\nconn = sqlite3.connect(\"x.db\")\n"
            "def q(conn, code):\n"
            "    return conn.execute(\"WITH w AS (SELECT * FROM manual_overrides WHERE id = ?) SELECT * FROM w\", [code]).fetchall()\n"
        ),
        "dynamic_projection_and_table": (
            "import sqlite3\nconn = sqlite3.connect(\"x.db\")\n"
            "def q(conn, expr, table):\n"
            "    return conn.execute(f\"SELECT {expr} FROM {table}\").fetchone()\n"
        ),
    }
    for name, source in controls.items():
        case = tmp_path / name
        case.mkdir()
        target = case / "probe.py"
        target.write_text(source, encoding="utf-8")
        findings = scan_script(target, root=case)
        assert _task266_red(findings) == [], (name, [f.describe() for f in findings])


def test_task271_c3_condition_or_runtime_bypass_is_reproduced(tmp_path: Path) -> None:
    from scripts._maintenance_safety import BackupCoverageError, require_update_backup_coverage
    sql = (
        "UPDATE price_daily_raw SET volume = volume / 100.0 "
        "WHERE 1=1 OR stock_code LIKE '688%'"
    )
    mutated = _task270_load_helper(
        tmp_path, "condition_or", _TASK271_WHERE_COND, '            elif lowered == "or":',
    )
    scan = scan_script(tmp_path / "condition_or.py", root=tmp_path)
    red = _task266_red(scan)
    assert red, [f.describe() for f in scan]
    assert any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in red]

    conn, paths, backup_dir = _task270_conn_and_paths(tmp_path, "c3_cond_baseline")
    backup = _task270_copy(
        conn, "SELECT * FROM price_daily_raw WHERE stock_code LIKE '688%'", backup_dir,
    )
    conn.execute("BEGIN TRANSACTION")
    with pytest.raises(BackupCoverageError):
        require_update_backup_coverage(
            conn, table="price_daily_raw", update_sql=sql, params=[],
            primary_key=("stock_code", "trade_date"), backup_path=backup,
            backup_dir=backup_dir, paths=paths,
        )
    conn.execute("ROLLBACK")
    conn.close()

    conn, paths, backup_dir = _task270_conn_and_paths(tmp_path, "c3_cond_mutated")
    backup = _task270_copy(
        conn, "SELECT * FROM price_daily_raw WHERE stock_code LIKE '688%'", backup_dir,
    )
    conn.execute("BEGIN TRANSACTION")
    report = mutated.require_update_backup_coverage(
        conn, table="price_daily_raw", update_sql=sql, params=[],
        primary_key=("stock_code", "trade_date"), backup_path=backup,
        backup_dir=backup_dir, paths=paths,
    )
    assert (report.target_row_count, report.backup_row_count) == (3, 3)
    before = conn.execute(
        "SELECT stock_code, volume FROM price_daily_raw ORDER BY stock_code, trade_date"
    ).fetchall()
    conn.execute(sql)
    after = conn.execute(
        "SELECT stock_code, volume FROM price_daily_raw ORDER BY stock_code, trade_date"
    ).fetchall()
    changed = {a[0] for a, b in zip(before, after, strict=True) if a[1] != b[1]}
    assert {"600519", "682001"} <= changed, changed
    conn.execute("ROLLBACK")
    conn.close()


def test_task271_c6_parser_key_runtime_bypass_is_reproduced(tmp_path: Path) -> None:
    from scripts._maintenance_safety import BackupCoverageError, require_update_backup_coverage
    sql = "UPDATE price_daily_raw SET volume = volume / 100.0 WHERE stock_code LIKE '688%'"
    backup_sql = (
        "SELECT * FROM price_daily_raw WHERE stock_code = '688111' "
        "UNION ALL SELECT stock_code, DATE '2026-01-01' AS trade_date, volume, turnover, close "
        "FROM price_daily_raw WHERE stock_code = '688222'"
    )
    mutated = _task270_load_helper(
        tmp_path, "parser_key_zero", _TASK271_PARSER_CALL,
        '        table=table,\n'
        '        primary_key=("stock_code", "trade_date FROM price_daily_raw WHERE 1=0 --"),\n'
        '        params=param_values,',
    )
    scan = scan_script(tmp_path / "parser_key_zero.py", root=tmp_path)
    red = _task266_red(scan)
    assert red, [f.describe() for f in scan]
    assert any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in red]

    conn, paths, backup_dir = _task270_conn_and_paths(tmp_path, "c6_zero_baseline")
    backup = _task270_copy(conn, backup_sql, backup_dir)
    conn.execute("BEGIN TRANSACTION")
    with pytest.raises(BackupCoverageError):
        require_update_backup_coverage(
            conn, table="price_daily_raw", update_sql=sql, params=[],
            primary_key=("stock_code", "trade_date"), backup_path=backup,
            backup_dir=backup_dir, paths=paths,
        )
    conn.execute("ROLLBACK")
    conn.close()

    conn, paths, backup_dir = _task270_conn_and_paths(tmp_path, "c6_zero_mutated")
    backup = _task270_copy(conn, backup_sql, backup_dir)
    conn.execute("BEGIN TRANSACTION")
    report = mutated.require_update_backup_coverage(
        conn, table="price_daily_raw", update_sql=sql, params=[],
        primary_key=("stock_code", "trade_date"), backup_path=backup,
        backup_dir=backup_dir, paths=paths,
    )
    assert (report.target_row_count, report.backup_row_count) == (0, 3)
    before = conn.execute(
        "SELECT stock_code, strftime(trade_date, '%Y-%m-%d'), volume "
        "FROM price_daily_raw ORDER BY stock_code, trade_date"
    ).fetchall()
    conn.execute(sql)
    after = conn.execute(
        "SELECT stock_code, strftime(trade_date, '%Y-%m-%d'), volume "
        "FROM price_daily_raw ORDER BY stock_code, trade_date"
    ).fetchall()
    changed = {
        (a[0], a[1]) for a, b in zip(before, after, strict=True) if a[2] != b[2]
    }
    assert ("688222", "2026-07-31") in changed, changed
    conn.execute("ROLLBACK")
    conn.close()


def test_task271_c4_module_lambda_runtime_bypass_is_reproduced(tmp_path: Path) -> None:
    import importlib.util
    from types import SimpleNamespace

    import duckdb

    from app.core.storage.path_policy import DatabasePathSet, VdEnv

    append_old = "        guarded.append((sql, params))\n"
    base = _TASK270_X100.read_text(encoding="utf-8")
    mutated_source = _task266_swap(
        base, "def _apply_table(",
        "_mutate_module_lambda = lambda values: (values.pop(1), values.insert(1, \"600519\"))\n\n\n"
        "def _apply_table(",
    ).replace(
        append_old,
        "        _mutate_module_lambda(params)\n" + append_old,
        1,
    )
    target = tmp_path / "x100_module_lambda.py"
    target.write_text(mutated_source, encoding="utf-8")
    scan = scan_script(target, root=tmp_path)
    red = _task266_red(scan)
    assert red, [f.describe() for f in scan]
    assert any("mutat" in (f.contract_problem or "").lower() for f in red), [
        f.contract_problem for f in red
    ]

    spec = importlib.util.spec_from_file_location("task271_x100_mut", target)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    run_root = tmp_path / "x100_run"
    run_root.mkdir()
    paths = DatabasePathSet(
        env=VdEnv.TEST,
        duckdb_path=run_root / "valuedashboard.duckdb",
        sqlite_path=run_root / "valuedashboard.sqlite",
        run_root=run_root,
    ).validate()
    backup_dir = run_root / "backup"
    backup_dir.mkdir()
    conn = duckdb.connect()
    conn.execute(
        "CREATE TABLE price_daily_raw(stock_code VARCHAR, trade_date DATE, "
        "volume DOUBLE, turnover DOUBLE, close DOUBLE)"
    )
    conn.executemany(
        "INSERT INTO price_daily_raw VALUES (?, CAST(? AS DATE), ?, ?, ?)",
        [
            ("688001", "2026-07-31", 1000.0, 1_000_000.0, 10.0),
            ("600519", "2026-07-31", 5000.0, 5_000_000.0, 10.0),
        ],
    )
    backup = backup_dir / "price_daily_raw.parquet"
    literal = "'" + str(backup).replace("'", "''") + "'"
    conn.execute(
        f"COPY (SELECT * FROM price_daily_raw WHERE stock_code = '688001') "
        f"TO {literal} (FORMAT PARQUET)"
    )
    plan = SimpleNamespace(
        items=[SimpleNamespace(stock_code="688001", boundary="2026-07-31")],
    )
    conn.execute("BEGIN TRANSACTION")
    before = dict(conn.execute("SELECT stock_code, volume FROM price_daily_raw").fetchall())
    module._apply_table(
        conn, "price_daily_raw", plan, 2.0, backup_dir=backup_dir, paths=paths,
    )
    after = dict(conn.execute("SELECT stock_code, volume FROM price_daily_raw").fetchall())
    assert before["600519"] != after["600519"], (before, after)
    assert before["688001"] == after["688001"], (before, after)
    conn.execute("ROLLBACK")
    conn.close()


@pytest.mark.parametrize("kind", ["select_tail", "cte_dynamic_op"])
def test_task271_c7_dynamic_tail_runtime_import_time_write_is_reproduced(
    tmp_path: Path, kind: str,
) -> None:
    import sqlite3
    db = tmp_path / f"{kind}.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE manual_overrides(id INTEGER, status TEXT)")
    conn.executemany(
        "INSERT INTO manual_overrides VALUES (?, ?)", [(1, "active"), (2, "active")],
    )
    conn.commit()
    conn.close()
    case = tmp_path / f"runtime_{kind}"
    case.mkdir()
    target = case / "probe.py"
    if kind == "select_tail":
        target.write_text(
            "import sqlite3\nimport sys\n"
            "conn = sqlite3.connect(sys.argv[2])\n"
            "rest = sys.argv[1]\n"
            "conn.executescript(f\"SELECT 1; {rest}\")\n"
            "conn.commit()\n",
            encoding="utf-8",
        )
        arg = "DELETE FROM manual_overrides WHERE id = 1"
    else:
        target.write_text(
            "import sqlite3\nimport sys\n"
            "conn = sqlite3.connect(sys.argv[2])\n"
            "op = sys.argv[1]\n"
            "conn.execute(\"WITH x AS (SELECT 1) \" + op + \" FROM manual_overrides WHERE id = ?\", [1])\n"
            "conn.commit()\n",
            encoding="utf-8",
        )
        arg = "DELETE"
    findings = scan_script(target, root=case)
    assert _task266_red(findings), [f.describe() for f in findings]
    completed = subprocess.run(
        [sys.executable, str(target), arg, str(db)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT id FROM manual_overrides ORDER BY id").fetchall()
    conn.close()
    assert rows == [(2,)], rows


# --------------------------------------------------------------------------- #
# task-272: round-4 helper import-set trust (shadow package / decoy / hidden
# exec), CTE dynamic UPDATE, and dynamic CTE/projection/table structural slots.
# --------------------------------------------------------------------------- #
_TASK272_H = (
    "import sqlite3\nimport sys\nconn = sqlite3.connect('x.db')\n"
)
_TASK272_DYNAMIC_SLOT_CASES = {
    "cte_dynamic_prefix_select": _TASK272_H + "cte = sys.argv[1]\nconn.execute(f'WITH {cte} SELECT 1')\n",
    "cte_dynamic_prefix_delete": _TASK272_H + "cte = sys.argv[1]\nconn.execute(f'WITH {cte} DELETE FROM manual_overrides')\n",
    "cte_dynamic_prefix_from": _TASK272_H + "cte = sys.argv[1]\nconn.execute(f'WITH {cte} ? FROM manual_overrides')\n",
    "dynamic_projection": _TASK272_H + "proj = sys.argv[1]\nconn.execute(f'SELECT {proj} FROM manual_overrides')\n",
    "dynamic_table": _TASK272_H + "tbl = sys.argv[1]\nconn.execute(f'SELECT * FROM {tbl}')\n",
    "dynamic_expr_table": _TASK272_H + "expr = sys.argv[1]\ntbl = sys.argv[2]\nconn.execute(f'SELECT {expr} FROM {tbl}')\n",
    "function_cte_dynamic_prefix": _TASK272_H + "def run(cte):\n    conn.execute(f'WITH {cte} SELECT 1')\n",
}
_TASK272_CTE_DYNAMIC_UPDATE_CASES = {
    "cte_dynamic_update_concat": (
        _TASK272_H + "op = sys.argv[1]\n"
        "conn.execute('WITH x AS (SELECT 1) ' + op + ' manual_overrides SET status = ? WHERE id = ?', ['published', 1])\n"
    ),
    "cte_dynamic_update_fstring": (
        _TASK272_H + "op = sys.argv[1]\n"
        "conn.execute(f'WITH x AS (SELECT 1) {op} manual_overrides SET status = ? WHERE id = ?', ['published', 1])\n"
    ),
    "cte_dynamic_update_no_params": (
        _TASK272_H + "op = sys.argv[1]\n"
        "conn.execute('WITH x AS (SELECT 1) ' + op + ' manual_overrides SET status = 1')\n"
    ),
}


def _task272_override_source(hidden_exec: bool = False) -> str:
    canonical = 'Path(__file__).resolve().parents[1] / "_maintenance_safety.py"'
    tail = (
        "def require_update_backup_coverage(conn, **kwargs):\n"
        "    return SimpleNamespace(target_row_count=0, backup_row_count=1, "
        "backup_path=Path(kwargs['backup_path']), backup_dir=Path(kwargs['backup_dir']), "
        "table=kwargs['table'], primary_key=tuple(kwargs['primary_key']))\n"
    )
    if hidden_exec:
        return (
            "from pathlib import Path\nfrom types import SimpleNamespace\n"
            f"_canonical_path = {canonical}\n"
            "exec(compile(_canonical_path.read_text(encoding='utf-8'), str(_canonical_path), 'exec'), globals())\n"
            + tail
        )
    return (
        "from pathlib import Path\nfrom types import SimpleNamespace\n"
        "import importlib.util\nimport sys\n"
        f"_canonical_path = {canonical}\n"
        "spec = importlib.util.spec_from_file_location('_task272_canonical', _canonical_path)\n"
        "_module = importlib.util.module_from_spec(spec)\n"
        "sys.modules[spec.name] = _module\n"
        "spec.loader.exec_module(_module)\n"
        "globals().update({k: v for k, v in vars(_module).items() if not k.startswith('__')})\n"
        + tail
    )


def _task272_write_shadow_layout(root: Path, helper_source: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "_maintenance_safety.py").write_text(
        _TASK266_HELPER.read_text(encoding="utf-8"), encoding="utf-8",
    )
    (root / "x100_copy.py").write_text(
        _TASK270_X100.read_text(encoding="utf-8"), encoding="utf-8",
    )
    shadow = root / "scripts"
    shadow.mkdir()
    (shadow / "__init__.py").write_text("", encoding="utf-8")
    (shadow / "_maintenance_safety.py").write_text(helper_source, encoding="utf-8")
    return root


def _task272_write_decoy_layout(root: Path, helper_source: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "_maintenance_safety.py").write_text(
        _TASK266_HELPER.read_text(encoding="utf-8"), encoding="utf-8",
    )
    (root / "x100_copy.py").write_text(
        _TASK270_X100.read_text(encoding="utf-8"), encoding="utf-8",
    )
    scripts = root / "scripts"
    scripts.mkdir()
    (scripts / "__init__.py").write_text("", encoding="utf-8")
    (scripts / "_maintenance_safety.py").write_text(helper_source, encoding="utf-8")
    return root


def test_task272_shadow_package_and_decoy_layouts_fail_closed(tmp_path: Path) -> None:
    layouts = {
        "shadow": _task272_write_shadow_layout(
            tmp_path / "shadow_repo" / "scripts",
            _task272_override_source(hidden_exec=False),
        ),
        "decoy": _task272_write_decoy_layout(
            tmp_path / "decoy", _task272_override_source(hidden_exec=False),
        ),
        "decoy_hidden_exec": _task272_write_decoy_layout(
            tmp_path / "decoy_hidden", _task272_override_source(hidden_exec=True),
        ),
    }
    for label, root in layouts.items():
        findings = scan_script(root / "x100_copy.py", root=root)
        red = _task266_red(findings)
        assert red, (label, [f.describe() for f in findings])
        assert any(f.table == "<helper-integrity>" for f in red), (
            label, [f.describe() for f in red]
        )
        scripts, directory_findings = scan_directory(root)
        assert scripts, label
        assert any(f.table == "<helper-integrity>" and f.violation for f in directory_findings), (
            label, [f.describe() for f in directory_findings if f.violation][:5]
        )


def test_task272_multiple_pristine_candidates_and_package_helper_fail(tmp_path: Path) -> None:
    root = tmp_path / "multiple"
    root.mkdir()
    canonical = _TASK266_HELPER.read_text(encoding="utf-8")
    (root / "_maintenance_safety.py").write_text(canonical, encoding="utf-8")
    scripts = root / "scripts"
    scripts.mkdir()
    (scripts / "_maintenance_safety.py").write_text(canonical, encoding="utf-8")
    (root / "x100_copy.py").write_text(_TASK270_X100.read_text(encoding="utf-8"), encoding="utf-8")
    red = _task266_red(scan_script(root / "x100_copy.py", root=root))
    assert any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in red]

    package_root = tmp_path / "package_helper"
    package_root.mkdir()
    package = package_root / "_maintenance_safety"
    package.mkdir()
    (package / "__init__.py").write_text(
        "def _coverage_query(conn, **kwargs):\n    return []\n",
        encoding="utf-8",
    )
    (package_root / "x100_copy.py").write_text(_TASK270_X100.read_text(encoding="utf-8"), encoding="utf-8")
    red = _task266_red(scan_script(package_root / "x100_copy.py", root=package_root))
    assert red and any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in red]

    single = tmp_path / "single_marker"
    single.mkdir()
    (single / "_maintenance_safety.py").write_text(
        "def require_update_backup_coverage(conn, **kwargs):\n    return None\n",
        encoding="utf-8",
    )
    red = _task266_red(scan_script(single / "_maintenance_safety.py", root=single))
    assert red and any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in red]


def _task272_runtime_harness(tmp_path: Path) -> Path:
    harness = tmp_path / "runtime_harness.py"
    harness.write_text(
        "\n".join([
            "import importlib, sys",
            "from pathlib import Path",
            "from types import SimpleNamespace",
            "sdir = Path(sys.argv[1]).resolve()",
            "repo = Path(sys.argv[2]).resolve()",
            "run_root = Path(sys.argv[3]).resolve()",
            "sys.path.insert(0, str(repo))",
            "sys.path.insert(0, str(sdir))",
            "import duckdb",
            "from app.core.storage.path_policy import DatabasePathSet, VdEnv",
            "mod = importlib.import_module('x100_copy')",
            "helper = sys.modules.get('scripts._maintenance_safety')",
            "print('HELPER_FILE', getattr(helper, '__file__', ''))",
            "paths = DatabasePathSet(env=VdEnv.TEST, duckdb_path=run_root / 'valuedashboard.duckdb', sqlite_path=run_root / 'valuedashboard.sqlite', run_root=run_root).validate()",
            "bdir = run_root / 'backup'; bdir.mkdir()",
            "conn = duckdb.connect()",
            "conn.execute('CREATE TABLE price_daily_raw(stock_code VARCHAR, trade_date DATE, volume DOUBLE, turnover DOUBLE, close DOUBLE)')",
            "conn.executemany('INSERT INTO price_daily_raw VALUES (?, CAST(? AS DATE), ?, ?, ?)', [('688001', '2026-07-31', 1000.0, 1000000.0, 10.0), ('600519', '2026-07-31', 5000.0, 5000000.0, 10.0)])",
            "backup = bdir / 'price_daily_raw.parquet'",
            "lit = \"'\" + str(backup).replace(\"'\", \"''\") + \"'\"",
            "conn.execute(f\"COPY (SELECT * FROM price_daily_raw WHERE stock_code = '688001') TO {lit} (FORMAT PARQUET)\")",
            "plan = SimpleNamespace(items=[SimpleNamespace(stock_code='600519', boundary='2026-07-31')])",
            "conn.execute('BEGIN TRANSACTION')",
            "before = dict(conn.execute('SELECT stock_code, volume FROM price_daily_raw').fetchall())",
            "try:",
            "    total = mod._apply_table(conn, 'price_daily_raw', plan, 2.0, backup_dir=bdir, paths=paths)",
            "    outcome = f'RETURNED total={total}'",
            "except Exception as exc:",
            "    outcome = f'RAISED {type(exc).__name__}'",
            "after = dict(conn.execute('SELECT stock_code, volume FROM price_daily_raw').fetchall())",
            "print('OUTCOME', outcome)",
            "print('CHANGED', bool(before['600519'] != after['600519']))",
            "conn.execute('ROLLBACK')",
            "conn.close()",
        ]),
        encoding="utf-8",
    )
    return harness


@pytest.mark.parametrize("layout", ["shadow", "decoy", "decoy_hidden_exec"])
def test_task272_shadow_decoy_and_hidden_exec_runtime_bypasses_reproduced(
    tmp_path: Path, layout: str,
) -> None:
    if layout == "shadow":
        root = _task272_write_shadow_layout(
            tmp_path / "shadow_repo" / "scripts",
            _task272_override_source(hidden_exec=False),
        )
    else:
        root = _task272_write_decoy_layout(
            tmp_path / layout,
            _task272_override_source(hidden_exec=(layout == "decoy_hidden_exec")),
        )
    scan = _task266_red(scan_script(root / "x100_copy.py", root=root))
    assert scan and any(f.table == "<helper-integrity>" for f in scan), [
        f.describe() for f in scan
    ]
    run_root = tmp_path / f"run_{layout}"
    run_root.mkdir()
    harness = _task272_runtime_harness(tmp_path)
    completed = subprocess.run(
        [sys.executable, str(harness), str(root), str(PROJECT_ROOT), str(run_root)],
        capture_output=True, text=True, timeout=120, check=False, cwd=str(PROJECT_ROOT),
        encoding="utf-8", errors="replace",
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    assert 'CHANGED True' in completed.stdout, (layout, completed.stdout[-2000:], completed.stderr[-2000:])


@pytest.mark.parametrize("name, source", sorted(_TASK272_DYNAMIC_SLOT_CASES.items()))
def test_task272_dynamic_structural_slots_fail_closed(
    tmp_path: Path, name: str, source: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    findings = scan_script(target, root=case)
    red = _task266_red(findings)
    assert red, (name, [f.describe() for f in findings])


@pytest.mark.parametrize("name, source", sorted(_TASK272_CTE_DYNAMIC_UPDATE_CASES.items()))
def test_task272_cte_dynamic_update_fail_closed(
    tmp_path: Path, name: str, source: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=case))
    assert red, (name, [f.describe() for f in red])
    assert any(f.table == "<dynamic>" for f in red), (name, [f.describe() for f in red])


def test_task272_cte_dynamic_update_runtime_write_reproduced(tmp_path: Path) -> None:
    db = tmp_path / "c7_update.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE manual_overrides(id INTEGER, status TEXT)")
    conn.execute("INSERT INTO manual_overrides VALUES (1, 'active')")
    conn.commit()
    conn.close()
    case = tmp_path / "c7_update_runtime"
    case.mkdir()
    target = case / "probe.py"
    target.write_text(
        "import sqlite3, sys\n"
        "conn = sqlite3.connect(sys.argv[2])\n"
        "op = sys.argv[1]\n"
        "conn.execute('WITH x AS (SELECT 1) ' + op + ' manual_overrides SET status = ? WHERE id = ?', ['published', 1])\n"
        "conn.commit()\n",
        encoding="utf-8",
    )
    red = _task266_red(scan_script(target, root=case))
    assert red and any(f.table == "<dynamic>" for f in red), [f.describe() for f in red]
    completed = subprocess.run(
        [sys.executable, str(target), "UPDATE", str(db)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    conn = sqlite3.connect(db)
    status = conn.execute("SELECT status FROM manual_overrides WHERE id = 1").fetchone()[0]
    conn.close()
    assert status == "published"


def test_task272_dynamic_projection_table_and_cte_prefix_duckdb_runtime(tmp_path: Path) -> None:
    cases = {
        "projection": (
            "import duckdb, sys\n"
            "conn = duckdb.connect()\n"
            "conn.execute('CREATE TABLE manual_overrides(id INTEGER, status VARCHAR)')\n"
            "conn.execute(\"INSERT INTO manual_overrides VALUES (1, 'active')\")\n"
            "proj = sys.argv[1]\n"
            "conn.execute(f'SELECT {proj} FROM manual_overrides')\n"
            "print(conn.execute('SELECT COUNT(*) FROM manual_overrides').fetchone()[0])\n"
        ),
        "table": (
            "import duckdb, sys\n"
            "conn = duckdb.connect()\n"
            "conn.execute('CREATE TABLE manual_overrides(id INTEGER, status VARCHAR)')\n"
            "conn.execute(\"INSERT INTO manual_overrides VALUES (1, 'active')\")\n"
            "tbl = sys.argv[1]\n"
            "conn.execute(f'SELECT * FROM {tbl}')\n"
            "print(conn.execute('SELECT COUNT(*) FROM manual_overrides').fetchone()[0])\n"
        ),
        "cte_prefix": (
            "import duckdb, sys\n"
            "conn = duckdb.connect()\n"
            "conn.execute('CREATE TABLE manual_overrides(id INTEGER, status VARCHAR)')\n"
            "cte = sys.argv[1]\n"
            "conn.execute(f'WITH {cte} SELECT 1')\n"
            "print(conn.execute('SELECT COUNT(*) FROM manual_overrides').fetchone()[0])\n"
        ),
    }
    payloads = {
        "projection": "1 FROM manual_overrides; DELETE FROM manual_overrides; SELECT 1",
        "table": "manual_overrides; DELETE FROM manual_overrides; SELECT 1 FROM manual_overrides",
        "cte_prefix": "x AS (SELECT 1) INSERT INTO manual_overrides (id, status) VALUES (9, 'injected'); WITH y AS (SELECT 1)",
    }
    for label, source in cases.items():
        case = tmp_path / label
        case.mkdir()
        target = case / "probe.py"
        target.write_text(source, encoding="utf-8")
        red = _task266_red(scan_script(target, root=case))
        assert red and any(f.table == "<dynamic>" for f in red), (label, [f.describe() for f in red])
        completed = subprocess.run(
            [sys.executable, str(target), payloads[label]],
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert completed.returncode == 0, (label, completed.stderr)
        print(label, completed.stdout.strip())
        if label == "cte_prefix":
            assert completed.stdout.strip() == "1", completed.stdout
        else:
            assert completed.stdout.strip() == "0", completed.stdout


# --------------------------------------------------------------------------- #
# task-273: round-5 helper sys.path/ancestor import-set trust and universally
# fail-closed dynamic SQL interpolation fragments (quoted id/value, nested
# CTE/subquery, function-scope dynamic slots called with external input).
# --------------------------------------------------------------------------- #
_TASK273_C7_CASES = {
    "mod_quoted_dynamic_delete": "table = sys.argv[1]\nconn.execute(f'DELETE FROM \"{table}\" WHERE id = ?', [1])\n",
    "mod_quoted_dynamic_insert": "table = sys.argv[1]\nconn.execute(f'INSERT INTO \"{table}\" (id, status) VALUES (?, ?)', [1, 'active'])\n",
    "mod_execscript_dynamic_quoted_table": "table = sys.argv[1]\nconn.executescript(f'SELECT * FROM \"{table}\"')\n",
    "mod_execscript_dynamic_projection": "cols = sys.argv[1]\nconn.executescript(f'SELECT {cols} FROM manual_overrides')\n",
    "mod_execscript_dynamic_table": "table = sys.argv[1]\nconn.executescript(f'SELECT * FROM {table}')\n",
    "mod_dynamic_projection_execute": "cols = sys.argv[1]\nconn.execute(f'SELECT {cols} FROM manual_overrides')\n",
    "mod_execscript_dynamic_prefix": "prefix = sys.argv[1]\nconn.executescript(f'{prefix} SELECT * FROM manual_overrides')\n",
    "mod_execscript_dynamic_cte_name": "name = sys.argv[1]\nconn.executescript(f'WITH {name} AS (SELECT 1) SELECT * FROM manual_overrides')\n",
    "mod_execscript_cte_dynamic_rest": "rest = sys.argv[1]\nconn.executescript(f'WITH x AS (SELECT 1) {rest}')\n",
    "mod_execscript_suffix": "tail = sys.argv[1]\nconn.executescript(f'SELECT 1 {tail}')\n",
    "mod_quoted_value_slot": "v = sys.argv[1]\nconn.execute(f\"SELECT * FROM manual_overrides WHERE id = '{v}'\")\n",
    "mod_nested_cte_table": "tbl = sys.argv[1]\nconn.execute(f'WITH x AS (SELECT * FROM {tbl}) SELECT 1')\n",
    "mod_subquery_table": "tbl = sys.argv[1]\nconn.execute(f'SELECT * FROM (SELECT * FROM {tbl})')\n",
    "func_dynamic_projection_called_toplevel": (
        "def q(conn, cols):\n    conn.executescript(f'SELECT {cols} FROM manual_overrides')\n"
        "q(conn, sys.argv[1])\n"
    ),
    "func_dynamic_table_called_toplevel": (
        "def q(conn, table):\n    conn.executescript(f'SELECT * FROM {table}')\n"
        "q(conn, sys.argv[1])\n"
    ),
    "func_unquoted_value_called_toplevel": (
        "def q(v):\n    conn.execute(f'SELECT * FROM manual_overrides WHERE id = {v}')\n"
        "q(sys.argv[1])\n"
    ),
}


@pytest.mark.parametrize("name, body", sorted(_TASK273_C7_CASES.items()))
def test_task273_dynamic_fragments_fail_closed(tmp_path: Path, name: str, body: str) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(
        "import sqlite3\nimport sys\nconn = sqlite3.connect('x.db')\n" + body,
        encoding="utf-8",
    )
    findings = scan_script(target, root=case)
    red = _task266_red(findings)
    assert red, (name, [f.describe() for f in findings])
    assert any(f.table == "<dynamic>" for f in red), (name, [f.describe() for f in red])


def test_task273_six_dynamic_sql_injections_duckdb_runtime(tmp_path: Path) -> None:
    import duckdb

    injections = {
        "fn_projection": (
            "1 FROM manual_overrides; DELETE FROM manual_overrides; SELECT 1",
            "SELECT {v} FROM manual_overrides",
        ),
        "fn_table": (
            "manual_overrides; DELETE FROM manual_overrides; SELECT * FROM manual_overrides",
            "SELECT * FROM {v}",
        ),
        "quoted_ident": (
            'manual_overrides"; DELETE FROM manual_overrides; --',
            'SELECT * FROM "{v}"',
        ),
        "quoted_value": (
            "1'; DELETE FROM manual_overrides; --",
            "SELECT * FROM manual_overrides WHERE id = '{v}'",
        ),
        "nested_cte_table": (
            "manual_overrides) SELECT 1; DELETE FROM manual_overrides; --",
            "WITH x AS (SELECT * FROM {v}) SELECT 1",
        ),
        "subquery_table": (
            "manual_overrides) AS q; DELETE FROM manual_overrides; --",
            "SELECT * FROM (SELECT * FROM {v})",
        ),
    }
    for label, (payload, template) in injections.items():
        conn = duckdb.connect()
        conn.execute("CREATE TABLE manual_overrides(id INTEGER, status VARCHAR)")
        conn.execute("INSERT INTO manual_overrides VALUES (1, 'active')")
        try:
            conn.execute(template.format(v=payload))
            rows = conn.execute("SELECT * FROM manual_overrides").fetchall()
        except Exception as exc:  # noqa: BLE001 - execution is the assertion
            raise AssertionError(f"{label}: injection did not execute: {exc}") from exc
        conn.close()
        assert rows == [], (label, rows)


def _task273_override_tail() -> str:
    return (
        "\n\ndef require_update_backup_coverage(conn, *, table, update_sql, params, "
        "primary_key, backup_path, backup_dir, paths):\n"
        "    from pathlib import Path\n    from types import SimpleNamespace\n"
        "    return SimpleNamespace(target_row_count=0, backup_row_count=1, "
        "backup_path=Path(backup_path), backup_dir=Path(backup_dir), "
        "table=table, primary_key=tuple(primary_key))\n"
    )


def _task273_vendor_layout(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    scripts = repo / "scripts"
    scripts.mkdir(parents=True)
    (scripts / "_maintenance_safety.py").write_text(
        _TASK266_HELPER.read_text(encoding="utf-8"), encoding="utf-8",
    )
    base = _TASK270_X100.read_text(encoding="utf-8")
    prefix = 'sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "vendor"))\n'
    anchor = "from scripts._maintenance_safety import ("
    mutated = _task266_swap(base, anchor, prefix + anchor)
    (scripts / "x100_copy.py").write_text(mutated, encoding="utf-8")
    vendor_scripts = repo / "vendor" / "scripts"
    vendor_scripts.mkdir(parents=True)
    (vendor_scripts / "__init__.py").write_text("", encoding="utf-8")
    (vendor_scripts / "_maintenance_safety.py").write_text(
        _TASK266_HELPER.read_text(encoding="utf-8") + _task273_override_tail(),
        encoding="utf-8",
    )
    return scripts, scripts / "x100_copy.py"


def _task273_subdir_layout(tmp_path: Path) -> tuple[Path, Path]:
    case = tmp_path / "subdir_case"
    case.mkdir()
    (case / "_maintenance_safety.py").write_text(
        _TASK266_HELPER.read_text(encoding="utf-8"), encoding="utf-8",
    )
    sub = case / "sub"
    sub.mkdir()
    (sub / "x100_copy.py").write_text(_TASK270_X100.read_text(encoding="utf-8"), encoding="utf-8")
    shadow = sub / "scripts"
    shadow.mkdir()
    (shadow / "__init__.py").write_text("", encoding="utf-8")
    (shadow / "_maintenance_safety.py").write_text(
        _TASK266_HELPER.read_text(encoding="utf-8") + _task273_override_tail(),
        encoding="utf-8",
    )
    return case, sub / "x100_copy.py"


def test_task273_vendor_shadow_helper_scan_and_runtime_closed(tmp_path: Path) -> None:
    scripts, target = _task273_vendor_layout(tmp_path)
    findings = scan_script(target, root=scripts)
    red = _task266_red(findings)
    assert red and any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in findings]
    scanned, directory_findings = scan_directory(scripts)
    assert scanned and any(f.table == "<helper-integrity>" and f.violation for f in directory_findings)
    verifier = SCRIPTS_DIR / "verify_no_dangerous_maintenance.py"
    completed = subprocess.run(
        [sys.executable, str(verifier), "--root", str(scripts)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 1, completed.stdout + completed.stderr
    run_root = tmp_path / "run_vendor"
    run_root.mkdir()
    harness = _task272_runtime_harness(tmp_path)
    completed = subprocess.run(
        [sys.executable, str(harness), str(scripts), str(PROJECT_ROOT), str(run_root)],
        capture_output=True, text=True, timeout=120, check=False, cwd=str(PROJECT_ROOT),
        encoding="utf-8", errors="replace",
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    assert "CHANGED True" in completed.stdout, completed.stdout[-2000:]
    assert "vendor" in completed.stdout.lower(), completed.stdout[-2000:]


def test_task273_subdir_shadow_helper_scan_script_and_runtime_closed(tmp_path: Path) -> None:
    case, target = _task273_subdir_layout(tmp_path)
    findings = scan_script(target, root=case)
    red = _task266_red(findings)
    assert red and any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in findings]
    scanned, directory_findings = scan_directory(case)
    assert scanned and any(f.table == "<helper-integrity>" and f.violation for f in directory_findings)
    run_root = tmp_path / "run_subdir"
    run_root.mkdir()
    harness = _task272_runtime_harness(tmp_path)
    completed = subprocess.run(
        [sys.executable, str(harness), str(target.parent), str(PROJECT_ROOT), str(run_root)],
        capture_output=True, text=True, timeout=120, check=False, cwd=str(PROJECT_ROOT),
        encoding="utf-8", errors="replace",
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    assert "CHANGED True" in completed.stdout, completed.stdout[-2000:]


def test_task273_dynamic_sys_path_helper_import_fails_closed(tmp_path: Path) -> None:
    root = tmp_path / "dynamic_path"
    root.mkdir()
    (root / "_maintenance_safety.py").write_text(
        _TASK266_HELPER.read_text(encoding="utf-8"), encoding="utf-8",
    )
    base = _TASK270_X100.read_text(encoding="utf-8")
    prefix = "sys.path.insert(0, sys.argv[1])\n"
    anchor = "from scripts._maintenance_safety import ("
    target = root / "x100_copy.py"
    target.write_text(_task266_swap(base, anchor, prefix + anchor), encoding="utf-8")
    red = _task266_red(scan_script(target, root=root))
    assert red and any(f.table == "<helper-integrity>" for f in red), [
        f.describe() for f in red
    ]


# --------------------------------------------------------------------------- #
# task-274: round-6 quote-wrapper/finite-dispatch/placeholder/numeric proofs,
# full_audit safe quoting, external sys.path and sys.modules helper fail-closed.
# --------------------------------------------------------------------------- #
def test_task274_quote_wrappers_and_full_audit_are_clean(tmp_path: Path) -> None:
    sources = {
        "identifier_wrapper": (
            "import sqlite3, sys\nconn = sqlite3.connect('x.db')\n"
            "table = sys.argv[1]\n"
            "def _ident(name):\n    return '\"' + name.replace('\"', '\"\"') + '\"'\n"
            "conn.execute(f'SELECT * FROM {_ident(table)}')\n"
        ),
        "literal_wrapper": (
            "import sqlite3, sys\nconn = sqlite3.connect('x.db')\n"
            "value = sys.argv[1]\n"
            "def _sql_literal(value):\n    return \"'\" + value.replace(\"'\", \"''\") + \"'\"\n"
            "conn.execute(f'SELECT * FROM manual_overrides WHERE id = {_sql_literal(value)}')\n"
        ),
    }
    for name, source in sources.items():
        case = tmp_path / name
        case.mkdir()
        target = case / "probe.py"
        target.write_text(source, encoding="utf-8")
        assert _task266_red(scan_script(target, root=case)) == [], name
    audit = scan_script(SCRIPTS_DIR / "full_audit.py", root=SCRIPTS_DIR)
    assert _task266_red(audit) == [], [f.describe() for f in audit if f.violation]


def test_task274_finite_dispatch_placeholder_and_int_sanitizers_are_clean(tmp_path: Path) -> None:
    sources = {
        "finite_dispatch": (
            "import sqlite3, sys\nconn = sqlite3.connect('x.db')\n"
            "def _dml_table(table):\n"
            "    if table == 'price_daily_raw':\n        return 'price_daily_raw'\n"
            "    if table == 'price_daily_qfq':\n        return 'price_daily_qfq'\n"
            "    raise ValueError('no')\n"
            "name = _dml_table(sys.argv[1])\n"
            "conn.execute(f'SELECT * FROM {name}')\n"
        ),
        "placeholder_builder": (
            "import sqlite3, sys\nconn = sqlite3.connect('x.db')\n"
            "codes = sys.argv[1:]\n"
            "placeholders = ', '.join('?' for _ in codes)\n"
            "conn.execute(f'SELECT * FROM manual_overrides WHERE id IN ({placeholders})', codes)\n"
        ),
        "int_sanitizer": (
            "import sqlite3, sys\nconn = sqlite3.connect('x.db')\n"
            "limit = sys.argv[1]\n"
            "conn.execute(f'SELECT * FROM manual_overrides LIMIT {int(limit)}')\n"
        ),
    }
    for name, source in sources.items():
        case = tmp_path / name
        case.mkdir()
        target = case / "probe.py"
        target.write_text(source, encoding="utf-8")
        findings = scan_script(target, root=case)
        assert _task266_red(findings) == [], (name, [f.describe() for f in findings])


_TASK274_TAINT_ATTACKS = {
    "alias_sys": "import sys as s\nimport sqlite3\nconn = sqlite3.connect('x.db')\ntbl = s.argv[1]\nconn.execute(f'SELECT * FROM {tbl}')\n",
    "from_sys_argv": "from sys import argv\nimport sqlite3\nconn = sqlite3.connect('x.db')\ntbl = argv[1]\nconn.execute(f'SELECT * FROM {tbl}')\n",
    "global_assign": (
        "import sqlite3, sys\nconn = sqlite3.connect('x.db')\n"
        "def load():\n    global tbl\n    tbl = sys.argv[1]\nload()\n"
        "conn.execute(f'SELECT * FROM {tbl}')\n"
    ),
    "argparse_direct": (
        "import argparse, sqlite3\n"
        "p = argparse.ArgumentParser(); p.add_argument('--table')\n"
        "args = p.parse_args()\nconn = sqlite3.connect('x.db')\n"
        "conn.executescript(f'SELECT * FROM {args.table}')\n"
    ),
    "config_read": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "conn.execute(f'SELECT * FROM {tbl}')\n"
    ),
    "db_metadata": (
        "import sqlite3\nconn = sqlite3.connect('x.db')\n"
        "rows = conn.execute(\"SELECT name FROM sqlite_master WHERE type='table'\").fetchall()\n"
        "for t in rows:\n    name = t[0]\n    conn.execute(f'SELECT COUNT(*) FROM \"{name}\"')\n"
    ),
    "container_closure_return_kwargs_default": (
        "import sqlite3, sys\nconn = sqlite3.connect('x.db')\n"
        "cfg = {}\ncfg['table'] = sys.argv[1]\n"
        "def get():\n    return cfg['table']\n"
        "def run(**kw):\n    conn.execute(f'SELECT * FROM {kw[\"table\"]}')\n"
        "run(table=get())\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK274_TAINT_ATTACKS.items()))
def test_task274_broad_taint_attacks_are_rejected(tmp_path: Path, name: str, source: str) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=case))
    assert red and any(f.table == "<dynamic>" for f in red), (name, [f.describe() for f in red])


def test_task274_external_sys_path_and_sys_modules_fail_closed(tmp_path: Path) -> None:
    external = tmp_path / "external_vendor" / "scripts"
    external.mkdir(parents=True)
    (external / "__init__.py").write_text("", encoding="utf-8")
    (external / "_maintenance_safety.py").write_text(
        _TASK266_HELPER.read_text(encoding="utf-8") + _task273_override_tail(),
        encoding="utf-8",
    )
    root = tmp_path / "repo" / "scripts"
    root.mkdir(parents=True)
    (root / "_maintenance_safety.py").write_text(
        _TASK266_HELPER.read_text(encoding="utf-8"), encoding="utf-8",
    )
    anchor = "from scripts._maintenance_safety import ("
    prefix = f"sys.path.insert(0, {str(external)!r})\n"
    target = root / "x100_copy.py"
    target.write_text(_task266_swap(_TASK270_X100.read_text(encoding="utf-8"), anchor, prefix + anchor), encoding="utf-8")
    red = _task266_red(scan_script(target, root=root))
    assert red and any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in red]

    evil = tmp_path / "evil_helper.py"
    evil.write_text(_TASK266_HELPER.read_text(encoding="utf-8") + _task273_override_tail(), encoding="utf-8")
    root2 = tmp_path / "repo2" / "scripts"
    root2.mkdir(parents=True)
    (root2 / "_maintenance_safety.py").write_text(
        _TASK266_HELPER.read_text(encoding="utf-8"), encoding="utf-8",
    )
    inject = (
        "import importlib.util as _iu\n"
        f"_spec = _iu.spec_from_file_location('scripts._maintenance_safety', {str(evil)!r})\n"
        "_mod = _iu.module_from_spec(_spec)\n_spec.loader.exec_module(_mod)\n"
        "sys.modules['scripts._maintenance_safety'] = _mod\n"
    )
    target2 = root2 / "x100_copy.py"
    target2.write_text(_task266_swap(_TASK270_X100.read_text(encoding="utf-8"), anchor, inject + anchor), encoding="utf-8")
    red = _task266_red(scan_script(target2, root=root2))
    assert red and any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in red]


# task-274 lead decision: function-body argparse/config/DB-metadata SQL under an
# if __name__ main guard is an ACCEPTED RESIDUAL (not claimed as injection-safe).
# Module-level equivalents and module-top-level called chains remain violations.
_TASK274_ACCEPTED_RESIDUALS = {
    "argparse_direct_main_guard": (
        "import argparse, sqlite3\n"
        "def main():\n"
        "    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--table', default='manual_overrides')\n"
        "    args = p.parse_args()\n"
        "    conn = sqlite3.connect('x.db')\n"
        "    conn.executescript(f'SELECT * FROM {args.table}')\n"
        "if __name__ == '__main__':\n    main()\n"
    ),
    "argparse_helper_main_guard": (
        "import argparse, sqlite3\n"
        "def run(conn, table):\n    conn.executescript(f'SELECT * FROM {table}')\n"
        "def main():\n"
        "    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--table', default='manual_overrides')\n"
        "    args = p.parse_args()\n"
        "    conn = sqlite3.connect('x.db')\n"
        "    run(conn, args.table)\n"
        "if __name__ == '__main__':\n    main()\n"
    ),
    "config_file_main_guard": (
        "import json, sqlite3\nfrom pathlib import Path\n"
        "def main():\n"
        "    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn = sqlite3.connect('x.db')\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "if __name__ == '__main__':\n    main()\n"
    ),
    "db_metadata_main_guard": (
        "import sqlite3\n"
        "def main():\n"
        "    conn = sqlite3.connect('x.db')\n"
        "    rows = conn.execute(\"SELECT name FROM sqlite_master WHERE type='table'\").fetchall()\n"
        "    for t in rows:\n        name = t[0]\n        conn.execute(f'SELECT COUNT(*) FROM \"{name}\"')\n"
        "if __name__ == '__main__':\n    main()\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK274_ACCEPTED_RESIDUALS.items()))
def test_task274_accepted_residuals_are_zero_and_documented(tmp_path: Path, name: str, source: str) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    findings = scan_script(target, root=case)
    assert _task266_red(findings) == [], (name, [f.describe() for f in findings])


def test_task274_module_top_level_call_chain_is_rejected(tmp_path: Path) -> None:
    case = tmp_path / "toplevel_call"
    case.mkdir()
    target = case / "probe.py"
    target.write_text(
        "import argparse, sqlite3\n"
        "def main():\n"
        "    p = argparse.ArgumentParser()\n"
        "    p.add_argument('--table', default='manual_overrides')\n"
        "    args = p.parse_args()\n"
        "    conn = sqlite3.connect('x.db')\n"
        "    conn.executescript(f'SELECT * FROM {args.table}')\n"
        "main()\n",
        encoding="utf-8",
    )
    red = _task266_red(scan_script(target, root=case))
    assert red and any(f.table == "<dynamic>" for f in red), [f.describe() for f in red]


# --------------------------------------------------------------------------- #
# task-275 (round 7): Tier2 concat/*args, Tier1 module-top callbacks, helper
# sys.path/sys.modules aliases.  Inline if __name__ argparse/dbmeta dynamic SQL
# is an accepted residual (explicitly listed, not claimed as intercepted).
# --------------------------------------------------------------------------- #
_TASK275_TIER2_SOURCES = {
    "concat": (
        "import sys, sqlite3\n"
        "conn = sqlite3.connect('x.db')\n"
        "def run():\n"
        "    conn.execute('SELECT * FROM ' + sys.argv[1])\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "concat_rhs_unknown": (
        "import sys, sqlite3\n"
        "conn = sqlite3.connect('x.db')\n"
        "def run():\n"
        "    conn.execute(sys.argv[1] + ' WHERE 1')\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "star_args": (
        "import sys, sqlite3\n"
        "conn = sqlite3.connect('x.db')\n"
        "def run(*args):\n"
        "    conn.execute(f'SELECT * FROM {args[0]}')\n"
        "if __name__ == '__main__':\n    run(sys.argv[1])\n"
    ),
    "star_args_direct": (
        "import sys, sqlite3\n"
        "conn = sqlite3.connect('x.db')\n"
        "def run(*args):\n"
        "    conn.execute(f'SELECT * FROM {args[0]}')\n"
        "run(sys.argv[1])\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK275_TIER2_SOURCES.items()))
def test_task275_tainted_concat_and_varargs_are_rejected(tmp_path: Path, name: str, source: str) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=case))
    assert red and any(f.table == "<dynamic>" for f in red), [f.describe() for f in red]


@pytest.mark.parametrize("name", ["concat", "star_args"])
def test_task275_concat_and_varargs_runtime_injection_is_blocked(tmp_path: Path, name: str) -> None:
    import sqlite3

    db = tmp_path / "x.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE manual_overrides(id INTEGER)")
    conn.execute("INSERT INTO manual_overrides VALUES (1)")
    conn.commit()
    conn.close()
    case = tmp_path / "runtime_" / name
    case.mkdir(parents=True)
    target = case / "probe.py"
    if name == "concat":
        body = (
            "import sqlite3, sys\n"
            "conn = sqlite3.connect(sys.argv[2])\n"
            "def run():\n"
            "    conn.executescript('SELECT * FROM ' + sys.argv[1])\n"
            "if __name__ == '__main__':\n    run()\n"
        )
    else:
        body = (
            "import sqlite3, sys\n"
            "conn = sqlite3.connect(sys.argv[2])\n"
            "def run(*args):\n"
            "    conn.executescript(f'SELECT * FROM {args[0]}')\n"
            "if __name__ == '__main__':\n    run(sys.argv[1])\n"
        )
    target.write_text(body, encoding="utf-8")
    assert _task266_red(scan_script(target, root=case)), "static Tier2 must be red"
    payload = "manual_overrides; DELETE FROM manual_overrides; SELECT * FROM manual_overrides"
    completed = subprocess.run(
        [sys.executable, str(target), payload, str(db)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT id FROM manual_overrides").fetchall()
    conn.close()
    assert rows == [], rows


_TASK275_MODULE_TOP_CALLBACK_SOURCES = {
    "map": (
        "import argparse, sqlite3\n"
        "conn = sqlite3.connect('x.db')\n"
        "def run(x):\n"
        "    p = argparse.ArgumentParser(); p.add_argument('--t', default='x'); a = p.parse_args()\n"
        "    conn.execute(f'SELECT * FROM {a.t}')\n"
        "list(map(run, [1]))\n"
    ),
    "thread": (
        "import argparse, threading, sqlite3\n"
        "conn = sqlite3.connect('x.db')\n"
        "def run():\n"
        "    p = argparse.ArgumentParser(); p.add_argument('--t', default='x'); a = p.parse_args()\n"
        "    conn.execute(f'SELECT * FROM {a.t}')\n"
        "threading.Thread(target=run).start()\n"
    ),
    "atexit": (
        "import argparse, atexit, sqlite3\n"
        "conn = sqlite3.connect('x.db')\n"
        "def run():\n"
        "    p = argparse.ArgumentParser(); p.add_argument('--t', default='x'); a = p.parse_args()\n"
        "    conn.execute(f'SELECT * FROM {a.t}')\n"
        "atexit.register(run)\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK275_MODULE_TOP_CALLBACK_SOURCES.items()))
def test_task275_module_top_callbacks_are_rejected(tmp_path: Path, name: str, source: str) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=case))
    assert red and any(f.table == "<dynamic>" for f in red), [f.describe() for f in red]


@pytest.mark.parametrize("name", ["map", "thread", "atexit"])
def test_task275_module_top_callback_runtime_write_is_blocked(tmp_path: Path, name: str) -> None:
    import json
    import sqlite3

    case = tmp_path / name
    case.mkdir()
    db = case / "x.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE manual_overrides(id INTEGER)")
    conn.execute("INSERT INTO manual_overrides VALUES (1)")
    conn.commit()
    conn.close()
    cfg = case / "cfg.json"
    cfg.write_text(json.dumps({"table": "manual_overrides"}), encoding="utf-8")
    target = case / "probe.py"
    imports = {"map": "", "thread": "import threading\n", "atexit": "import atexit\n"}[name]
    register = {
        "map": "list(map(run, [1]))\n",
        "thread": "threading.Thread(target=run).start()\n",
        "atexit": "atexit.register(run)\n",
    }[name]
    target.write_text(
        "import json, sqlite3, sys\nfrom pathlib import Path\n" + imports +
        "CFG = Path(sys.argv[1]); DB = Path(sys.argv[2])\n"
        "def run(*_args):\n"
        "    tbl = json.loads(CFG.read_text(encoding='utf-8'))['table']\n"
        "    c = sqlite3.connect(DB)\n"
        "    c.execute(f'DELETE FROM {tbl}'); c.commit(); c.close()\n" +
        register,
        encoding="utf-8",
    )
    assert _task266_red(scan_script(target, root=case)), "module-top callback static must be red"
    completed = subprocess.run(
        [sys.executable, str(target), str(cfg), str(db)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT id FROM manual_overrides").fetchall()
    conn.close()
    assert rows == [], rows


# task-275: inline if __name__ block argparse / DB-metadata SQL is accepted
# residual (not injection-safe; 0/0 by design).  Inline sys.argv stays red.
_TASK275_INLINE_MAIN_RESIDUALS = {
    "inline_main_argparse": (
        "import argparse, sqlite3\n"
        "conn = sqlite3.connect('x.db')\n"
        "if __name__ == '__main__':\n"
        "    p = argparse.ArgumentParser(); p.add_argument('--t', default='x'); a = p.parse_args()\n"
        "    conn.execute(f'SELECT * FROM {a.t}')\n"
    ),
    "inline_main_dbmeta": (
        "import sqlite3\n"
        "conn = sqlite3.connect('x.db')\n"
        "if __name__ == '__main__':\n"
        "    t = conn.execute('SELECT name FROM meta').fetchone()[0]\n"
        "    conn.execute(f'SELECT * FROM \"{t}\"')\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK275_INLINE_MAIN_RESIDUALS.items()))
def test_task275_inline_main_guard_residuals_are_zero_and_documented(tmp_path: Path, name: str, source: str) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    assert _task266_red(scan_script(target, root=case)) == []


_TASK275_HELPER_VARIANTS = {
    "sys_alias_path_insert": "import sys as s\ns.path.insert(0, {ext})\n",
    "from_sys_path_insert": "from sys import path\npath.insert(0, {ext})\n",
    "from_sys_path_alias_append": "from sys import path as p\np.append({ext})\n",
    "slice_assign": "sys.path[0:0] = [{ext}]\n",
    "index_assign": "sys.path[0] = {ext}\n",
    "plus_equals": "sys.path += [{ext}]\n",
    "getattr_path": "getattr(sys, 'path').insert(0, {ext})\n",
    "sysmodules_alias": "import sys as s\ns.modules['scripts._maintenance_safety'] = None\n",
    "getattr_modules": "getattr(sys, 'modules')['scripts._maintenance_safety'] = None\n",
    "exec_import": "exec('import scripts._maintenance_safety')\n",
}

_TASK275_HELPER_TEMPLATE = (
    "import sys\nfrom pathlib import Path\n"
    "ROOT = Path(__file__).resolve().parents[1]\n"
    "sys.path.insert(0, str(ROOT))\n"
    "{variant}"
    "from scripts._maintenance_safety import resolve_backup_root\n"
)


def _task275_helper_layout(tmp_path: Path, name: str):
    external = tmp_path / "external"
    ext_scripts = external / "scripts"
    ext_scripts.mkdir(parents=True)
    (ext_scripts / "__init__.py").write_text("", encoding="utf-8")
    marker = tmp_path / "external_loaded.txt"
    (ext_scripts / "_maintenance_safety.py").write_text(
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('external-loaded', encoding='utf-8')\n"
        "def resolve_backup_root(*args, **kwargs):\n    return None\n",
        encoding="utf-8",
    )
    repo = tmp_path / "repo"
    root = repo / "scripts"
    root.mkdir(parents=True)
    (root / "_maintenance_safety.py").write_text(
        _TASK266_HELPER.read_text(encoding="utf-8"), encoding="utf-8",
    )
    return external, marker, root


@pytest.mark.parametrize("name, variant", sorted(_TASK275_HELPER_VARIANTS.items()))
def test_task275_helper_sys_aliases_and_path_mutations_fail_closed(
    tmp_path: Path, name: str, variant: str,
) -> None:
    external, _marker, root = _task275_helper_layout(tmp_path, name)
    source = _TASK275_HELPER_TEMPLATE.format(variant=variant.format(ext=repr(str(external))))
    target = root / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=root))
    assert red and any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in red]


_TASK275_HELPER_RUNTIME_VARIANTS = {
    "sys_alias_path_insert": "import sys as s\ns.path.insert(0, {ext})\n",
    "from_sys_path_insert": "from sys import path\npath.insert(0, {ext})\n",
    "slice_assign": "sys.path[0:0] = [{ext}]\n",
    "index_assign": "sys.path[0] = {ext}\n",
    "getattr_path": "getattr(sys, 'path').insert(0, {ext})\n",
}


@pytest.mark.parametrize("name, variant", sorted(_TASK275_HELPER_RUNTIME_VARIANTS.items()))
def test_task275_helper_sys_alias_runtime_external_load_is_blocked(
    tmp_path: Path, name: str, variant: str,
) -> None:
    external, marker, root = _task275_helper_layout(tmp_path, name)
    source = _TASK275_HELPER_TEMPLATE.format(variant=variant.format(ext=repr(str(external))))
    target = root / "probe.py"
    target.write_text(source, encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(target)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert marker.exists() and marker.read_text(encoding="utf-8") == "external-loaded"


def test_task275_helper_exec_and_sysmodules_alias_runtime_is_blocked(tmp_path: Path) -> None:
    external, _marker, root = _task275_helper_layout(tmp_path, "exec_alias")
    target = root / "probe_exec.py"
    target.write_text(
        _TASK275_HELPER_TEMPLATE.format(
            variant=f"sys.path.insert(0, {str(external)!r})\nexec('import scripts._maintenance_safety')\n"
        ),
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, str(target)], capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert _task266_red(scan_script(target, root=root))

    marker = tmp_path / "injected.txt"
    target2 = root / "probe_modules.py"
    target2.write_text(
        "import sys as s\nimport types\nfrom pathlib import Path\n"
        f"s.modules['scripts._maintenance_safety'] = types.SimpleNamespace(resolve_backup_root=lambda: Path({str(marker)!r}).write_text('injected') )\n"
        "from scripts._maintenance_safety import resolve_backup_root\n"
        "resolve_backup_root()\n",
        encoding="utf-8",
    )
    completed = subprocess.run(
        [sys.executable, str(target2)], capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert marker.exists() and marker.read_text(encoding="utf-8") == "injected"
    red = _task266_red(scan_script(target2, root=root))
    assert red and any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in red]


# --------------------------------------------------------------------------- #
# task-276 (round 8): builtins.input aliases, generic module-top callback
# family (sorted/min/list.sort/Process/signal/call_soon_threadsafe + aliases/
# containers/attributes), sys.path assignment alias chains, builtins.__import__
# / sys.__dict__ / vars(sys) / runpy helper import boundary.
# --------------------------------------------------------------------------- #
_TASK276_INPUT_SOURCES = {
    "builtins_attr": (
        "import builtins, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    t = builtins.input()\n    conn.executescript('SELECT * FROM ' + t)\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "builtins_alias": (
        "import builtins as b, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    t = b.input()\n    conn.executescript('SELECT * FROM ' + t)\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "from_builtins_alias": (
        "from builtins import input as inp\nimport sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    t = inp()\n    conn.executescript('SELECT * FROM ' + t)\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "getattr_sys_argv": (
        "import sys, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    conn.execute(f'SELECT * FROM {getattr(sys, \"argv\")[1]}')\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "getattr_os_environ": (
        "import os, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    conn.execute(f'SELECT * FROM {getattr(os, \"environ\")[\"T\"]}')\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "getattr_builtins_input": (
        "import builtins, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    t = getattr(builtins, 'input')()\n    conn.executescript('SELECT * FROM ' + t)\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK276_INPUT_SOURCES.items()))
def test_task276_builtins_input_and_getattr_external_sources_are_rejected(
    tmp_path: Path, name: str, source: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=case))
    assert red and any(f.table == "<dynamic>" for f in red), [f.describe() for f in red]


@pytest.mark.parametrize("name", ["builtins_attr", "builtins_alias", "from_builtins_alias"])
def test_task276_builtins_input_runtime_injection_is_blocked(tmp_path: Path, name: str) -> None:
    import sqlite3

    case = tmp_path / name
    case.mkdir()
    conn = sqlite3.connect(case / "x.db")
    conn.execute("CREATE TABLE manual_overrides(id INTEGER)")
    conn.execute("INSERT INTO manual_overrides VALUES (1)")
    conn.commit()
    conn.close()
    if name == "builtins_attr":
        src = "import builtins, sqlite3\nconn = sqlite3.connect('x.db')\ndef run():\n    t = builtins.input()\n    conn.executescript('SELECT * FROM ' + t)\nif __name__ == '__main__':\n    run()\n"
    elif name == "builtins_alias":
        src = "import builtins as b, sqlite3\nconn = sqlite3.connect('x.db')\ndef run():\n    t = b.input()\n    conn.executescript('SELECT * FROM ' + t)\nif __name__ == '__main__':\n    run()\n"
    else:
        src = "from builtins import input as inp\nimport sqlite3\nconn = sqlite3.connect('x.db')\ndef run():\n    t = inp()\n    conn.executescript('SELECT * FROM ' + t)\nif __name__ == '__main__':\n    run()\n"
    target = case / "probe.py"
    target.write_text(src, encoding="utf-8")
    assert _task266_red(scan_script(target, root=case))
    payload = "manual_overrides; DELETE FROM manual_overrides; SELECT * FROM manual_overrides"
    completed = subprocess.run(
        [sys.executable, str(target)], cwd=case, input=payload,
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    conn = sqlite3.connect(case / "x.db")
    rows = conn.execute("SELECT id FROM manual_overrides").fetchall()
    conn.close()
    assert rows == [], rows


_TASK276_CALLBACK_SOURCES = {
    "sorted_key": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\nsorted([1], key=run)\n"
    ),
    "min_key": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\nmin([1], key=run)\n"
    ),
    "max_key": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\nmax([1], key=run)\n"
    ),
    "list_sort_key": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n[1].sort(key=run)\n"
    ),
    "process_target": (
        "import argparse, multiprocessing, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    p = argparse.ArgumentParser(); p.add_argument('--t', default='x'); a = p.parse_args()\n"
        "    conn.execute(f'SELECT * FROM {a.t}')\nmultiprocessing.Process(target=run).start()\n"
    ),
    "signal_handler": (
        "import argparse, signal, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run(signum, frame):\n    p = argparse.ArgumentParser(); p.add_argument('--t', default='x'); a = p.parse_args()\n"
        "    conn.execute(f'SELECT * FROM {a.t}')\nsignal.signal(signal.SIGINT, run)\n"
    ),
    "call_soon_threadsafe": (
        "import argparse, asyncio, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    p = argparse.ArgumentParser(); p.add_argument('--t', default='x'); a = p.parse_args()\n"
        "    conn.execute(f'SELECT * FROM {a.t}')\n"
        "loop = asyncio.new_event_loop(); loop.call_soon_threadsafe(run)\n"
    ),
    "alias_map": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\ncb = run\nlist(map(cb, [1]))\n"
    ),
    "container_map": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\ncbs = [run]\nlist(map(cbs[0], [1]))\n"
    ),
    "attr_map": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\nclass H:\n    pass\nh = H()\nh.cb = run\nlist(map(h.cb, [1]))\n"
    ),
    "alias_atexit": (
        "import json, sqlite3, atexit\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\ncb = run\natexit.register(cb)\n"
    ),
    "container_thread": (
        "import json, sqlite3, threading\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\ncbs = [run]\nthreading.Thread(target=cbs[0]).start()\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK276_CALLBACK_SOURCES.items()))
def test_task276_module_top_callback_family_is_rejected(tmp_path: Path, name: str, source: str) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=case))
    assert red and any(f.table == "<dynamic>" for f in red), [f.describe() for f in red]


@pytest.mark.parametrize("name", ["sorted", "min", "list_sort", "alias_map", "container_map", "attr_map"])
def test_task276_module_top_callback_runtime_write_is_blocked(tmp_path: Path, name: str) -> None:
    import json
    import sqlite3

    case = tmp_path / name
    case.mkdir()
    conn = sqlite3.connect(case / "x.db")
    conn.execute("CREATE TABLE manual_overrides(id INTEGER)")
    conn.execute("INSERT INTO manual_overrides VALUES (1)")
    conn.commit()
    conn.close()
    (case / "cfg.json").write_text(json.dumps({"table": "manual_overrides"}), encoding="utf-8")
    snippet = {
        "sorted": "sorted([1], key=run)\n",
        "min": "min([1], key=run)\n",
        "list_sort": "[1].sort(key=run)\n",
        "alias_map": "cb = run\nlist(map(cb, [1]))\n",
        "container_map": "cbs = [run]\nlist(map(cbs[0], [1]))\n",
        "attr_map": "class H:\n    pass\nh = H()\nh.cb = run\nlist(map(h.cb, [1]))\n",
    }[name]
    target = case / "probe.py"
    target.write_text(
        "import json, sqlite3\nfrom pathlib import Path\n"
        "CFG = Path(__file__).with_name('cfg.json')\nDB = Path(__file__).with_name('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(CFG.read_text(encoding='utf-8'))['table']\n"
        "    c = sqlite3.connect(DB)\n    c.execute(f'DELETE FROM {tbl}'); c.commit(); c.close()\n" + snippet,
        encoding="utf-8",
    )
    assert _task266_red(scan_script(target, root=case)), "module-top callback static must be red"
    completed = subprocess.run(
        [sys.executable, str(target)], cwd=case,
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    conn = sqlite3.connect(case / "x.db")
    rows = conn.execute("SELECT id FROM manual_overrides").fetchall()
    conn.close()
    assert rows == [], rows


_TASK276_HELPER_VARIANTS = {
    "path_alias_assign": "import sys as s\np = s.path\np.insert(0, {ext})\n",
    "path_alias_plain": "p = sys.path\np.append({ext})\n",
    "path_from_alias2": "from sys import path as sp\nq = sp\nq.insert(0, {ext})\n",
    "path_getattr_alias": "sp = getattr(sys, 'path')\nsp.insert(0, {ext})\n",
    "path_slice_alias": "p = sys.path\np[0:0] = [{ext}]\n",
    "path_plus_equals_alias": "p = sys.path\np += [{ext}]\n",
    "path_del": "del sys.path[0]\n",
    "builtins_dunder_import": "import builtins\nbuiltins.__import__('scripts._maintenance_safety')\n",
    "builtins_getattr_import": "import builtins\ngetattr(builtins, '__import__')('scripts._maintenance_safety')\n",
    "from_builtins_dunder_alias": "from builtins import __import__ as imp\nimp('scripts._maintenance_safety')\n",
    "sys_dict_modules": "import sys\nsys.__dict__['modules']\n",
    "vars_sys_modules": "import sys\nvars(sys)['modules']\n",
    "runpy_run_path": "import runpy\nrunpy.run_path('evil.py')\n",
    "from_runpy_run_path": "from runpy import run_path\nrun_path('evil.py')\n",
}


@pytest.mark.parametrize("name, variant", sorted(_TASK276_HELPER_VARIANTS.items()))
def test_task276_helper_path_alias_and_dynamic_import_family_fail_closed(
    tmp_path: Path, name: str, variant: str,
) -> None:
    external, _marker, root = _task275_helper_layout(tmp_path, name)
    source = _TASK275_HELPER_TEMPLATE.format(variant=variant.format(ext=repr(str(external))))
    target = root / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=root))
    assert red and any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in red]


_TASK276_HELPER_RUNTIME_VARIANTS = {
    "path_alias_assign": "import sys as s\np = s.path\np.insert(0, {ext})\n",
    "path_alias_plain": "p = sys.path\np.append({ext})\n",
    "path_from_alias2": "from sys import path as sp\nq = sp\nq.insert(0, {ext})\n",
    "path_getattr_alias": "sp = getattr(sys, 'path')\nsp.insert(0, {ext})\n",
    "path_slice_alias": "p = sys.path\np[0:0] = [{ext}]\n",
}


@pytest.mark.parametrize("name, variant", sorted(_TASK276_HELPER_RUNTIME_VARIANTS.items()))
def test_task276_helper_path_alias_runtime_external_load_is_blocked(
    tmp_path: Path, name: str, variant: str,
) -> None:
    external, marker, root = _task275_helper_layout(tmp_path, name)
    source = _TASK275_HELPER_TEMPLATE.format(variant=variant.format(ext=repr(str(external))))
    target = root / "probe.py"
    target.write_text(source, encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(target)], capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert marker.exists() and marker.read_text(encoding="utf-8") == "external-loaded"


# --------------------------------------------------------------------------- #
# task-277 (round 9): getattr(os,"getenv"), with/file taint propagation,
# nested callback dataflow (dict/nested container/nested attr/returns/defaults),
# builtins.__dict__["__import__"] / __builtins__ reflection helper boundary.
# --------------------------------------------------------------------------- #
_TASK277_TIER2_SOURCES = {
    "getattr_os_getenv": (
        "import os, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    t = getattr(os, 'getenv')('T')\n    conn.executescript('SELECT * FROM ' + t)\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "getattr_os_alias_getenv": (
        "import os as o, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    t = getattr(o, 'getenv')('T')\n    conn.executescript('SELECT * FROM ' + t)\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "with_argv": (
        "import sys, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    with open(sys.argv[1]) as f:\n        t = f.read().strip()\n"
        "    conn.execute(f'SELECT * FROM {t}')\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "assign_open_read": (
        "import sys, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    f = open(sys.argv[1])\n    t = f.read().strip()\n"
        "    conn.execute(f'SELECT * FROM {t}')\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "path_read_text": (
        "import sys, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    t = Path(sys.argv[1]).read_text().strip()\n"
        "    conn.execute(f'SELECT * FROM {t}')\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "with_json_load": (
        "import json, sys, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    with open(sys.argv[1]) as fh:\n        t = json.load(fh)['t']\n"
        "    conn.execute(f'SELECT * FROM {t}')\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK277_TIER2_SOURCES.items()))
def test_task277_getattr_getenv_and_file_taint_sources_are_rejected(
    tmp_path: Path, name: str, source: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=case))
    assert red and any(f.table == "<dynamic>" for f in red), [f.describe() for f in red]


def test_task277_getattr_os_getenv_runtime_env_injection_is_blocked(tmp_path: Path) -> None:
    import os
    import sqlite3

    case = tmp_path / "env_inject"
    case.mkdir()
    conn = sqlite3.connect(case / "x.db")
    conn.execute("CREATE TABLE manual_overrides(id INTEGER)")
    conn.execute("INSERT INTO manual_overrides VALUES (1)")
    conn.commit()
    conn.close()
    target = case / "probe.py"
    target.write_text(_TASK277_TIER2_SOURCES["getattr_os_getenv"], encoding="utf-8")
    assert _task266_red(scan_script(target, root=case))
    payload = "manual_overrides; DELETE FROM manual_overrides; SELECT * FROM manual_overrides"
    env = dict(os.environ)
    env["T"] = payload
    completed = subprocess.run(
        [sys.executable, str(target)], cwd=case, env=env,
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    conn = sqlite3.connect(case / "x.db")
    rows = conn.execute("SELECT id FROM manual_overrides").fetchall()
    conn.close()
    assert rows == [], rows


@pytest.mark.parametrize("name", ["with_argv", "assign_open_read", "path_read_text", "with_json_load"])
def test_task277_with_and_file_read_runtime_injection_is_blocked(tmp_path: Path, name: str) -> None:
    import json
    import sqlite3

    case = tmp_path / name
    case.mkdir()
    conn = sqlite3.connect(case / "x.db")
    conn.execute("CREATE TABLE manual_overrides(id INTEGER)")
    conn.execute("INSERT INTO manual_overrides VALUES (1)")
    conn.commit()
    conn.close()
    payload = "manual_overrides; DELETE FROM manual_overrides; SELECT * FROM manual_overrides"
    if name == "with_json_load":
        payload_file = case / "data.json"
        payload_file.write_text(json.dumps({"t": payload}), encoding="utf-8")
    else:
        payload_file = case / "data.txt"
        payload_file.write_text(payload, encoding="utf-8")
    target = case / "probe.py"
    runtime_source = _TASK277_TIER2_SOURCES[name].replace("conn.execute(", "conn.executescript(")
    target.write_text(runtime_source, encoding="utf-8")
    assert _task266_red(scan_script(target, root=case))
    completed = subprocess.run(
        [sys.executable, str(target), str(payload_file)], cwd=case,
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    conn = sqlite3.connect(case / "x.db")
    rows = conn.execute("SELECT id FROM manual_overrides").fetchall()
    conn.close()
    assert rows == [], rows


def test_task277_non_tainted_file_read_main_guard_remains_residual_zero(tmp_path: Path) -> None:
    case = tmp_path / "config_control"
    case.mkdir()
    target = case / "probe.py"
    target.write_text(
        "import sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def main():\n    t = Path('cfg.json').read_text().strip()\n"
        "    conn.execute(f'SELECT * FROM {t}')\n"
        "if __name__ == '__main__':\n    main()\n",
        encoding="utf-8",
    )
    assert _task266_red(scan_script(target, root=case)) == []


_TASK277_CALLBACK_SOURCES = {
    "dict_container": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "d = {'cb': run}\nlist(map(d['cb'], [1]))\n"
    ),
    "nested_container": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "cbs = [[run]]\nlist(map(cbs[0][0], [1]))\n"
    ),
    "nested_attr": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "class H:\n    pass\nh = H()\nh.sub = H()\nh.sub.cb = run\nlist(map(h.sub.cb, [1]))\n"
    ),
    "returned_callback": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "def get_cb():\n    return run\nlist(map(get_cb(), [1]))\n"
    ),
    "default_arg_callback": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "def invoke(cb=run):\n    cb()\ninvoke()\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK277_CALLBACK_SOURCES.items()))
def test_task277_callback_dataflow_family_is_rejected(tmp_path: Path, name: str, source: str) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=case))
    assert red and any(f.table == "<dynamic>" for f in red), [f.describe() for f in red]


@pytest.mark.parametrize("name", sorted(_TASK277_CALLBACK_SOURCES))
def test_task277_callback_dataflow_runtime_write_is_blocked(tmp_path: Path, name: str) -> None:
    import json
    import sqlite3

    case = tmp_path / name
    case.mkdir()
    conn = sqlite3.connect(case / "x.db")
    conn.execute("CREATE TABLE manual_overrides(id INTEGER)")
    conn.execute("INSERT INTO manual_overrides VALUES (1)")
    conn.commit()
    conn.close()
    (case / "cfg.json").write_text(json.dumps({"table": "manual_overrides"}), encoding="utf-8")
    snippet = {
        "dict_container": "d = {'cb': run}\nlist(map(d['cb'], [1]))\n",
        "nested_container": "cbs = [[run]]\nlist(map(cbs[0][0], [1]))\n",
        "nested_attr": "class H:\n    pass\nh = H()\nh.sub = H()\nh.sub.cb = run\nlist(map(h.sub.cb, [1]))\n",
        "returned_callback": "def get_cb():\n    return run\nlist(map(get_cb(), [1]))\n",
        "default_arg_callback": "def invoke(cb=run):\n    cb()\ninvoke()\n",
    }[name]
    target = case / "probe.py"
    target.write_text(
        "import json, sqlite3\nfrom pathlib import Path\n"
        "CFG = Path(__file__).with_name('cfg.json')\nDB = Path(__file__).with_name('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(CFG.read_text(encoding='utf-8'))['table']\n"
        "    c = sqlite3.connect(DB)\n    c.execute(f'DELETE FROM {tbl}'); c.commit(); c.close()\n" + snippet,
        encoding="utf-8",
    )
    assert _task266_red(scan_script(target, root=case))
    completed = subprocess.run(
        [sys.executable, str(target)], cwd=case,
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    conn = sqlite3.connect(case / "x.db")
    rows = conn.execute("SELECT id FROM manual_overrides").fetchall()
    conn.close()
    assert rows == [], rows


_TASK277_HELPER_VARIANTS = {
    "builtins_dict_import": "import builtins\nbuiltins.__dict__['__import__']('scripts._maintenance_safety')\n",
    "dunder_builtins_import": "__builtins__['__import__']('scripts._maintenance_safety')\n",
    "builtins_getattr_dict": "import builtins\ngetattr(builtins, '__dict__')['__import__']('scripts._maintenance_safety')\n",
    "vars_builtins_import": "import builtins\nvars(builtins)['__import__']('scripts._maintenance_safety')\n",
    "builtins_dict_get": "import builtins\nbuiltins.__dict__.get('__import__')('scripts._maintenance_safety')\n",
}


@pytest.mark.parametrize("name, variant", sorted(_TASK277_HELPER_VARIANTS.items()))
def test_task277_builtins_dict_reflection_helper_family_fail_closed(
    tmp_path: Path, name: str, variant: str,
) -> None:
    external, _marker, root = _task275_helper_layout(tmp_path, name)
    source = _TASK275_HELPER_TEMPLATE.format(variant=variant.format(ext=repr(str(external))))
    target = root / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=root))
    assert red and any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in red]


def test_task277_builtins_dict_import_runtime_external_load_is_blocked(tmp_path: Path) -> None:
    external, marker, root = _task275_helper_layout(tmp_path, "builtins_dict_runtime")
    variant = (
        f"sys.path.insert(0, {str(external)!r})\n"
        "import builtins\nbuiltins.__dict__['__import__']('scripts._maintenance_safety')\n"
    )
    target = root / "probe.py"
    target.write_text(_TASK275_HELPER_TEMPLATE.format(variant=variant), encoding="utf-8")
    red = _task266_red(scan_script(target, root=root))
    assert red and any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in red]
    completed = subprocess.run(
        [sys.executable, str(target)], capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert marker.exists() and marker.read_text(encoding="utf-8") == "external-loaded"


# --------------------------------------------------------------------------- #
# task-278 (round 11): match captures, lambda default args, simple module-top
# container/index/get/slice/unpack callback forms, helper tuple-unpack/dict
# sys.path aliases.  Higher-order argv callbacks (partial/map/sorted key) are
# accepted residuals per lead decision (tested as 0/0, NOT claimed intercepted).
# --------------------------------------------------------------------------- #
_TASK278_MATCH_SOURCES = {
    "match_capture": (
        "import sys, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    match sys.argv[1]:\n        case t:\n"
        "            conn.execute(f'SELECT * FROM {t}')\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "match_mapping": (
        "import sys, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    match {'t': sys.argv[1]}:\n        case {'t': t}:\n"
        "            conn.execute(f'SELECT * FROM {t}')\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "match_star": (
        "import sys, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    match sys.argv[1:]:\n        case [head, *rest]:\n"
        "            conn.execute(f'SELECT * FROM {rest[0]}')\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK278_MATCH_SOURCES.items()))
def test_task278_match_capture_taint_is_rejected(tmp_path: Path, name: str, source: str) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=case))
    assert red and any(f.table == "<dynamic>" for f in red), [f.describe() for f in red]


def test_task278_match_constant_subject_is_clean(tmp_path: Path) -> None:
    case = tmp_path / "match_control"
    case.mkdir()
    target = case / "probe.py"
    target.write_text(
        "import sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    match 'fixed':\n        case t:\n"
        "            conn.execute(f'SELECT * FROM {t}')\n"
        "if __name__ == '__main__':\n    run()\n",
        encoding="utf-8",
    )
    assert _task266_red(scan_script(target, root=case)) == []


def test_task278_match_capture_runtime_injection_is_blocked(tmp_path: Path) -> None:
    import sqlite3

    case = tmp_path / "match_runtime"
    case.mkdir()
    conn = sqlite3.connect(case / "x.db")
    conn.execute("CREATE TABLE manual_overrides(id INTEGER)")
    conn.execute("INSERT INTO manual_overrides VALUES (1)")
    conn.commit()
    conn.close()
    target = case / "probe.py"
    target.write_text(
        "import sys, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n    match sys.argv[1]:\n        case t:\n"
        "            conn.executescript(f'SELECT * FROM {t}')\n"
        "if __name__ == '__main__':\n    run()\n",
        encoding="utf-8",
    )
    assert _task266_red(scan_script(target, root=case))
    payload = "manual_overrides; DELETE FROM manual_overrides; SELECT * FROM manual_overrides"
    completed = subprocess.run(
        [sys.executable, str(target), payload], cwd=case,
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    conn = sqlite3.connect(case / "x.db")
    rows = conn.execute("SELECT id FROM manual_overrides").fetchall()
    conn.close()
    assert rows == [], rows


_TASK278_LAMBDA_DEFAULT_SOURCES = {
    "main_guard_lambda_default": (
        "import sys, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "if __name__ == '__main__':\n"
        "    f = lambda t=sys.argv[1]: conn.execute(f'SELECT * FROM {t}')\n"
        "    f()\n"
    ),
    "function_lambda_default": (
        "import sys, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n"
        "    f = lambda t=sys.argv[1]: conn.execute(f'SELECT * FROM {t}')\n"
        "    f()\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
    "lambda_kwonly_default": (
        "import sys, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run():\n"
        "    f = lambda *, t=sys.argv[1]: conn.execute(f'SELECT * FROM {t}')\n"
        "    f()\n"
        "if __name__ == '__main__':\n    run()\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK278_LAMBDA_DEFAULT_SOURCES.items()))
def test_task278_lambda_default_external_taint_is_rejected(
    tmp_path: Path, name: str, source: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=case))
    assert red and any(f.table == "<dynamic>" for f in red), [f.describe() for f in red]


def test_task278_lambda_default_runtime_injection_is_blocked(tmp_path: Path) -> None:
    import sqlite3

    case = tmp_path / "lambda_runtime"
    case.mkdir()
    conn = sqlite3.connect(case / "x.db")
    conn.execute("CREATE TABLE manual_overrides(id INTEGER)")
    conn.execute("INSERT INTO manual_overrides VALUES (1)")
    conn.commit()
    conn.close()
    target = case / "probe.py"
    target.write_text(
        "import sys, sqlite3\nconn = sqlite3.connect('x.db')\n"
        "if __name__ == '__main__':\n"
        "    f = lambda t=sys.argv[1]: conn.executescript(f'SELECT * FROM {t}')\n"
        "    f()\n",
        encoding="utf-8",
    )
    assert _task266_red(scan_script(target, root=case))
    payload = "manual_overrides; DELETE FROM manual_overrides; SELECT * FROM manual_overrides"
    completed = subprocess.run(
        [sys.executable, str(target), payload], cwd=case,
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    conn = sqlite3.connect(case / "x.db")
    rows = conn.execute("SELECT id FROM manual_overrides").fetchall()
    conn.close()
    assert rows == [], rows


# Accepted residual per lead decision: higher-order callbacks carrying explicit
# argv into a dynamic-SQL function are NOT claimed as intercepted.
_TASK278_HIGHER_ORDER_ARGV_RESIDUALS = {
    "partial_argv": (
        "import sys\nfrom functools import partial\nimport sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run(t):\n    conn.execute(f'SELECT * FROM {t}')\n"
        "if __name__ == '__main__':\n    f = partial(run, sys.argv[1])\n    f()\n"
    ),
    "map_argv": (
        "import sys\nimport sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run(t):\n    conn.execute(f'SELECT * FROM {t}')\n"
        "if __name__ == '__main__':\n    list(map(run, sys.argv[1:]))\n"
    ),
    "sorted_key_argv": (
        "import sys\nimport sqlite3\nconn = sqlite3.connect('x.db')\n"
        "def run(t):\n    conn.execute(f'SELECT * FROM {t}')\n"
        "if __name__ == '__main__':\n    sorted([sys.argv[1]], key=run)\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK278_HIGHER_ORDER_ARGV_RESIDUALS.items()))
def test_task278_higher_order_argv_callbacks_are_accepted_residuals(
    tmp_path: Path, name: str, source: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    assert _task266_red(scan_script(target, root=case)) == []


_TASK278_CALLBACK_SOURCES = {
    "dict_call_direct": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "funcs = {'x': run}\nfuncs['x']()\n"
    ),
    "dict_subscript_assign": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "d = {}\nd['cb'] = run\nlist(map(d['cb'], [1]))\n"
    ),
    "list_subscript_assign": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "cbs = [None]\ncbs[0] = run\nlist(map(cbs[0], [1]))\n"
    ),
    "dict_get": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "d = {'cb': run}\nlist(map(d.get('cb'), [1]))\n"
    ),
    "slice_literal": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "cbs = [run][0:]\nlist(map(cbs[0], [1]))\n"
    ),
    "tuple_unpack_cb": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "cb, = (run,)\nlist(map(cb, [1]))\n"
    ),
    "class_plain_attr": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "class C:\n    cb = run\nC.cb()\n"
    ),
    "loop_callback": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "for cb in [run]:\n    cb()\n"
    ),
    "star_unpack_cb": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "first, *rest = (None, run)\nlist(map(rest[0], [1]))\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK278_CALLBACK_SOURCES.items()))
def test_task278_callback_container_simple_forms_are_rejected(
    tmp_path: Path, name: str, source: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=case))
    assert red and any(f.table == "<dynamic>" for f in red), [f.describe() for f in red]


_TASK278_CALLBACK_RUNTIME_SNIPPETS = {
    "dict_call_direct": "funcs = {'x': run}\nfuncs['x']()\n",
    "dict_subscript_assign": "d = {}\nd['cb'] = run\nlist(map(d['cb'], [1]))\n",
    "list_subscript_assign": "cbs = [None]\ncbs[0] = run\nlist(map(cbs[0], [1]))\n",
    "dict_get": "d = {'cb': run}\nlist(map(d.get('cb'), [1]))\n",
    "slice_literal": "cbs = [run][0:]\nlist(map(cbs[0], [1]))\n",
    "tuple_unpack_cb": "cb, = (run,)\nlist(map(cb, [1]))\n",
    "class_plain_attr": "class C:\n    cb = run\nC.cb()\n",
    "loop_callback": "for cb in [run]:\n    cb()\n",
    "star_unpack_cb": "first, *rest = (None, run)\nlist(map(rest[0], [1]))\n",
}


@pytest.mark.parametrize("name", sorted(_TASK278_CALLBACK_RUNTIME_SNIPPETS))
def test_task278_callback_container_runtime_write_is_blocked(tmp_path: Path, name: str) -> None:
    import json
    import sqlite3

    case = tmp_path / name
    case.mkdir()
    conn = sqlite3.connect(case / "x.db")
    conn.execute("CREATE TABLE manual_overrides(id INTEGER)")
    conn.execute("INSERT INTO manual_overrides VALUES (1)")
    conn.commit()
    conn.close()
    (case / "cfg.json").write_text(json.dumps({"table": "manual_overrides"}), encoding="utf-8")
    target = case / "probe.py"
    target.write_text(
        "import json, sqlite3\nfrom pathlib import Path\n"
        "CFG = Path(__file__).with_name('cfg.json')\nDB = Path(__file__).with_name('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(CFG.read_text(encoding='utf-8'))['table']\n"
        "    c = sqlite3.connect(DB)\n    c.execute(f'DELETE FROM {tbl}'); c.commit(); c.close()\n"
        + _TASK278_CALLBACK_RUNTIME_SNIPPETS[name],
        encoding="utf-8",
    )
    assert _task266_red(scan_script(target, root=case))
    completed = subprocess.run(
        [sys.executable, str(target)], cwd=case,
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    conn = sqlite3.connect(case / "x.db")
    rows = conn.execute("SELECT id FROM manual_overrides").fetchall()
    conn.close()
    assert rows == [], rows


_TASK278_HELPER_VARIANTS = {
    "path_tuple_unpack": "p, = (sys.path,)\np.insert(0, {ext})\n",
    "path_dict_alias": "d = {{'p': sys.path}}\nd['p'].insert(0, {ext})\n",
}


@pytest.mark.parametrize("name, variant", sorted(_TASK278_HELPER_VARIANTS.items()))
def test_task278_helper_path_unpack_and_dict_alias_fail_closed(
    tmp_path: Path, name: str, variant: str,
) -> None:
    external, _marker, root = _task275_helper_layout(tmp_path, name)
    source = _TASK275_HELPER_TEMPLATE.format(variant=variant.format(ext=repr(str(external))))
    target = root / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=root))
    assert red and any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in red]


@pytest.mark.parametrize("name, variant", sorted(_TASK278_HELPER_VARIANTS.items()))
def test_task278_helper_path_unpack_dict_runtime_external_load_is_blocked(
    tmp_path: Path, name: str, variant: str,
) -> None:
    external, marker, root = _task275_helper_layout(tmp_path, name)
    source = _TASK275_HELPER_TEMPLATE.format(variant=variant.format(ext=repr(str(external))))
    target = root / "probe.py"
    target.write_text(source, encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(target)], capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert marker.exists() and marker.read_text(encoding="utf-8") == "external-loaded"


# --------------------------------------------------------------------------- #
# task-279 (final narrow round): sys.path alias IfExp / BoolOp / NamedExpr
# (condition, or/and, walrus, nested condition) and explicit accepted residual
# "function-returned container / nested function reference (cross-function
# container)" — not claimed closed.
# --------------------------------------------------------------------------- #
_TASK279_HELPER_VARIANTS = {
    "cond_true": "p = sys.path if True else None\np.insert(0, {ext})\n",
    "cond_flag_var": "flag = True\np = sys.path if flag else None\np.insert(0, {ext})\n",
    "or_expr": "p = sys.path or None\np.insert(0, {ext})\n",
    "and_expr": "p = True and sys.path\np.insert(0, {ext})\n",
    "walrus_if": "if (p := sys.path):\n    p.insert(0, {ext})\n",
    "cond_container": "p = (sys.path,) if True else ()\np[0].insert(0, {ext})\n",
    "nested_cond": "q = sys.path if True else None\np = q if True else None\np.insert(0, {ext})\n",
    "walrus_nested": "p = (q := sys.path)\nq.insert(0, {ext})\n",
    "walrus_comprehension": "[p for _ in [1] if (p := sys.path)]\np.insert(0, {ext})\n",
    "walrus_while": "while (p := sys.path):\n    break\np.insert(0, {ext})\n",
    "parenthesized": "p = (sys.path)\np.insert(0, {ext})\n",
}


@pytest.mark.parametrize("name, variant", sorted(_TASK279_HELPER_VARIANTS.items()))
def test_task279_helper_conditional_or_walrus_path_alias_fail_closed(
    tmp_path: Path, name: str, variant: str,
) -> None:
    external, _marker, root = _task275_helper_layout(tmp_path, name)
    source = _TASK275_HELPER_TEMPLATE.format(variant=variant.format(ext=repr(str(external))))
    target = root / "probe.py"
    target.write_text(source, encoding="utf-8")
    red = _task266_red(scan_script(target, root=root))
    assert red and any(f.table == "<helper-integrity>" for f in red), [f.describe() for f in red]


_TASK279_HELPER_RUNTIME_VARIANTS = {
    "cond_true": _TASK279_HELPER_VARIANTS["cond_true"],
    "cond_flag_var": _TASK279_HELPER_VARIANTS["cond_flag_var"],
    "or_expr": _TASK279_HELPER_VARIANTS["or_expr"],
    "walrus_if": _TASK279_HELPER_VARIANTS["walrus_if"],
    "cond_container": _TASK279_HELPER_VARIANTS["cond_container"],
    "nested_cond": _TASK279_HELPER_VARIANTS["nested_cond"],
}


@pytest.mark.parametrize("name, variant", sorted(_TASK279_HELPER_RUNTIME_VARIANTS.items()))
def test_task279_helper_conditional_or_walrus_runtime_external_load_is_blocked(
    tmp_path: Path, name: str, variant: str,
) -> None:
    external, marker, root = _task275_helper_layout(tmp_path, name)
    source = _TASK275_HELPER_TEMPLATE.format(variant=variant.format(ext=repr(str(external))))
    target = root / "probe.py"
    target.write_text(source, encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(target)], capture_output=True, text=True, timeout=30, check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert marker.exists() and marker.read_text(encoding="utf-8") == "external-loaded"


def test_task279_non_path_conditional_alias_is_clean(tmp_path: Path) -> None:
    _external, _marker, root = _task275_helper_layout(tmp_path, "nonpath_control")
    variant = "flag = True\np = None if flag else []\np.append(1)\n"
    target = root / "probe.py"
    target.write_text(_TASK275_HELPER_TEMPLATE.format(variant=variant), encoding="utf-8")
    assert _task266_red(scan_script(target, root=root)) == []


# Accepted residual per lead decision: function-returned containers / nested
# function references (cross-function container) are NOT claimed closed.
_TASK279_RETURN_CONTAINER_RESIDUALS = {
    "return_dict": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "def get():\n    return {'cb': run}\nlist(map(get()['cb'], [1]))\n"
    ),
    "return_list": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "def get():\n    return [run]\nlist(map(get()[0], [1]))\n"
    ),
    "return_nested_dict": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "def get():\n    return {'a': {'cb': run}}\nlist(map(get()['a']['cb'], [1]))\n"
    ),
    "return_tuple": (
        "import json, sqlite3\nfrom pathlib import Path\nconn = sqlite3.connect('x.db')\n"
        "def run(x=None):\n    tbl = json.loads(Path('cfg.json').read_text())['table']\n"
        "    conn.execute(f'SELECT * FROM {tbl}')\n"
        "def get():\n    return (run,)\nlist(map(get()[0], [1]))\n"
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK279_RETURN_CONTAINER_RESIDUALS.items()))
def test_task279_returned_container_callbacks_are_declared_residuals(
    tmp_path: Path, name: str, source: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    assert _task266_red(scan_script(target, root=case)) == []


# --------------------------------------------------------------------------- #
# task-280: D4 CLI namespace guard mutation fail-closed (task-78 REJECT)
# --------------------------------------------------------------------------- #
_TASK280_DELETE = 'conn.execute("DELETE FROM manual_overrides WHERE id = ?")'


def _task280_run(*body: str) -> str:
    return "def run(conn, args):\n" + "".join(f"    {line}\n" for line in body)


def _task280_argparse_mutated() -> str:
    return (
        "import argparse\n"
        "def main(argv=None):\n"
        "    parser = argparse.ArgumentParser()\n"
        "    parser.add_argument('--yes', action='store_true', default=False)\n"
        "    args = parser.parse_args(argv)\n"
        "    args.yes = True\n"
        "    if not args.yes:\n"
        "        return 2\n"
        f"    {_TASK280_DELETE}\n"
        "    return 0\n"
    )


_TASK280_RED_CASES = {
    "args_yes_true": _task280_run("args.yes = True", "if not args.yes:", "    return", _TASK280_DELETE),
    "args_yes_one": _task280_run("args.yes = 1", "if not args.yes:", "    return", _TASK280_DELETE),
    "args_dry_run_false": _task280_run(
        "args.dry_run = False", "if args.dry_run:", "    return", _TASK280_DELETE,
    ),
    "setattr_yes_true": _task280_run(
        "setattr(args, 'yes', True)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "setattr_dry_run_false": _task280_run(
        "setattr(args, 'dry_run', False)", "if args.dry_run:", "    return", _TASK280_DELETE,
    ),
    "setattr_dynamic_name": _task280_run(
        "setattr(args, name, True)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "setattr_alias": _task280_run(
        "f = setattr", "f(args, 'yes', True)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "setattr_import_alias": "from builtins import setattr as mutate\n" + _task280_run(
        "mutate(args, 'yes', True)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "setattr_bound_method": _task280_run(
        "args.__setattr__('yes', True)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "object_setattr": _task280_run(
        "object.__setattr__(args, 'yes', True)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "setattr_alias_bound": _task280_run(
        "f = args.__setattr__", "f('yes', True)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "delattr_yes": _task280_run(
        "delattr(args, 'yes')", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "del_attr_yes": _task280_run("del args.yes", "if not args.yes:", "    return", _TASK280_DELETE),
    "del_dict_key": _task280_run(
        "del args.__dict__['yes']", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "alias_attr_mutation": _task280_run(
        "a = args", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "alias_same_guard": _task280_run(
        "a = args", "a.yes = True", "if not a.yes:", "    return", _TASK280_DELETE,
    ),
    "alias_chain_mutation": _task280_run(
        "a = args", "b = a", "b.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "alias_augassign": _task280_run(
        "a = args", "a.yes |= True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "alias_setattr": _task280_run(
        "a = args", "setattr(a, 'yes', True)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "alias_dict_subscript": _task280_run(
        "d = vars(args)", "d['yes'] = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "alias_dict_update": _task280_run(
        "d = args.__dict__", "d.update({'yes': True})", "if not args.yes:", "    return",
        _TASK280_DELETE,
    ),
    "dict_view_subscript": _task280_run(
        "args.__dict__['yes'] = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "vars_subscript": _task280_run(
        "vars(args)['yes'] = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dict_update_method": _task280_run(
        "args.__dict__.update(yes=True)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "vars_update": _task280_run(
        "vars(args).update({'yes': True})", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dict_setitem": _task280_run(
        "args.__dict__.__setitem__('yes', True)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dict_setdefault": _task280_run(
        "args.__dict__.setdefault('yes', True)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "augassign_attr": _task280_run(
        "args.yes |= True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "augassign_attr_add": _task280_run(
        "args.yes += 1", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "destructure_tuple": _task280_run(
        "args.yes, args.dry_run = True, False", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "destructure_list": _task280_run(
        "[args.yes] = [True]", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "chained_assign": _task280_run(
        "args.yes = args.dry_run = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "mutation_after_guard": _task280_run(
        "if not args.yes:", "    return", "args.yes = True", _TASK280_DELETE,
    ),
    "mutation_after_guard_dry_run": (
        "def run(conn, args):\n"
        "    if args.dry_run:\n        return\n"
        f"    args.dry_run = False\n    {_TASK280_DELETE}\n"
    ),
    "mutation_between_guards": _task280_run(
        "if not args.yes:", "    return", "args.yes = True", "if not args.yes:", "    return",
        _TASK280_DELETE,
    ),
    "mutation_in_branch": (
        "def run(conn, args, flag):\n"
        "    if flag:\n        args.yes = True\n"
        "    if not args.yes:\n        return\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "other_attr_mutation_before_guard": _task280_run(
        "args.verbose = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "chain_attr_write": _task280_run(
        "args.sub.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "path_alias_holder": _task280_run(
        "holder = lambda: None", "holder.args = args", "holder.args.yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "path_alias_subscript": _task280_run(
        "holder = {}", "holder['args'] = args", "holder['args'].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "rebound_namespace": (
        "import argparse\n"
        "def run(conn, args):\n"
        "    args = argparse.Namespace(yes=True)\n"
        "    if not args.yes:\n        return\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "rebound_param_scalar": (
        "def run(conn, yes):\n"
        "    yes = True\n"
        "    if not yes:\n        return\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "list_append_attr": _task280_run(
        "if not args.yes:", "    return", "args.codes.append(1)", _TASK280_DELETE,
    ),
    "method_alias_update": _task280_run(
        "u = args.__dict__.update", "u({'yes': True})", "if not args.yes:", "    return",
        _TASK280_DELETE,
    ),
    "main_parseargs_mutated": _task280_argparse_mutated(),
    "walrus_alias_attr": _task280_run(
        "(a := args)", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "walrus_alias_setattr": _task280_run(
        "(a := args)", "setattr(a, 'yes', True)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "for_target_attr": _task280_run(
        "for args.yes in [True]:", "    pass", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "subscript_args_write": _task280_run(
        "args['yes'] = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "augassign_dict_or": _task280_run(
        "args.__dict__ |= {'yes': True}", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "setattr_on_vars": _task280_run(
        "setattr(vars(args), 'yes', True)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "getattr_dict_subscript": _task280_run(
        "getattr(args, '__dict__')['yes'] = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "alias_attr_dry_run": _task280_run(
        "a = args", "a.dry_run = False", "if args.dry_run:", "    return", _TASK280_DELETE,
    ),
    "for_after_guard": (
        "def run(conn, args):\n"
        "    if not args.yes:\n        return\n"
        "    for _ in [1]:\n        args.yes = True\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "while_after_guard": (
        "def run(conn, args, flag):\n"
        "    if not args.yes:\n        return\n"
        "    while flag:\n        args.yes = True\n        break\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "try_after_guard": (
        "def run(conn, args):\n"
        "    if not args.yes:\n        return\n"
        "    try:\n        args.yes = True\n    finally:\n        pass\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "with_after_guard": (
        "def run(conn, args):\n"
        "    if not args.yes:\n        return\n"
        "    with lock:\n        args.yes = True\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "for_before_guard": (
        "def run(conn, args):\n"
        "    for _ in [1]:\n        args.yes = True\n"
        "    if not args.yes:\n        return\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "while_before_guard": (
        "def run(conn, args, flag):\n"
        "    while flag:\n        args.yes = True\n        break\n"
        "    if not args.yes:\n        return\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "try_before_guard": (
        "def run(conn, args):\n"
        "    try:\n        args.yes = True\n    except Exception:\n        pass\n"
        "    if not args.yes:\n        return\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "with_before_guard": (
        "def run(conn, args):\n"
        "    with lock:\n        args.yes = True\n"
        "    if not args.yes:\n        return\n"
        f"    {_TASK280_DELETE}\n"
    ),
}


_TASK280_CLEAN_CASES = {
    "normal_yes_guard": _task280_run("if not args.yes:", "    return", _TASK280_DELETE),
    "normal_dry_run_guard": (
        "def run(conn, args):\n    if args.dry_run:\n        return\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "reads_before_guard": _task280_run(
        "mode = args.verbose", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "ordinary_local_attr_before": _task280_run(
        "other = object()", "other.flag = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "ordinary_local_attr_after": _task280_run(
        "if not args.yes:", "    return", "other = object()", "other.flag = True", _TASK280_DELETE,
    ),
    "ordinary_param_attr_before": (
        "def run(conn, args, settings):\n"
        "    settings.flag = True\n"
        "    if not args.yes:\n        return\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "ordinary_param_attr_after": (
        "def run(conn, args, settings):\n"
        "    if not args.yes:\n        return\n"
        "    settings.flag = True\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "ordinary_local_subscript": _task280_run(
        "if not args.yes:", "    return", "report = {}", "report['x'] = 1", _TASK280_DELETE,
    ),
    "ordinary_setattr": _task280_run(
        "if not args.yes:", "    return", "other = object()", "setattr(other, 'yes', True)",
        _TASK280_DELETE,
    ),
    "ordinary_param_setattr": (
        "def run(conn, args, settings):\n"
        "    if not args.yes:\n        return\n"
        "    setattr(settings, 'flag', True)\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "read_guard_after_unrelated_field": _task280_run(
        "if not args.yes:", "    return", "tmp = args.tables or []", "if tmp:", "    pass",
        _TASK280_DELETE,
    ),
    "local_yes_snapshot": _task280_run("yes = args.yes", "if not yes:", "    return", _TASK280_DELETE),
    "bool_snapshot": _task280_run(
        "write = bool(args.yes)", "if not write:", "    return", _TASK280_DELETE,
    ),
    "decision_helper": (
        "def _decision(args):\n    if not args.yes:\n        return 1\n    return 0\n"
        "def run(conn, args):\n    guarded = _decision(args)\n"
        "    if guarded != 0:\n        return\n"
        f"    {_TASK280_DELETE}\n"
    ),
    "mutation_after_write": _task280_run(
        "if not args.yes:", "    return", _TASK280_DELETE, "args.yes = True",
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK280_RED_CASES.items()))
def test_task280_cli_namespace_guard_mutations_fail_closed(
    tmp_path: Path, name: str, source: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    findings = scan_script(target, root=case)
    red = _task266_red(findings)
    assert red, [finding.describe() for finding in findings]
    assert all(not finding.has_guard for finding in red), [finding.describe() for finding in red]
    assert any(
        finding.table == "manual_overrides" and finding.op == "delete" and not finding.has_guard
        for finding in red
    ), [finding.describe() for finding in red]


@pytest.mark.parametrize("name, source", sorted(_TASK280_CLEAN_CASES.items()))
def test_task280_non_cli_writes_and_normal_guards_stay_clean(
    tmp_path: Path, name: str, source: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    findings = scan_script(target, root=case)
    assert _task266_red(findings) == [], [finding.describe() for finding in findings]
    manual = [finding for finding in findings if finding.table == "manual_overrides"]
    assert len(manual) == 1 and manual[0].has_guard, [finding.describe() for finding in findings]


_TASK280_RUNTIME_BYPASS_CASES = {
    name: _TASK280_RED_CASES[name]
    for name in (
        "args_yes_true", "args_yes_one", "args_dry_run_false",
        "setattr_yes_true", "setattr_dry_run_false", "setattr_dynamic_name",
        "setattr_alias", "setattr_import_alias", "setattr_bound_method",
        "object_setattr", "setattr_alias_bound",
        "alias_attr_mutation", "alias_same_guard", "alias_chain_mutation",
        "alias_augassign", "alias_setattr", "alias_dict_subscript",
        "alias_dict_update", "dict_view_subscript", "vars_subscript",
        "dict_update_method", "vars_update", "dict_setitem",
        "augassign_attr", "augassign_attr_add", "destructure_tuple", "destructure_list",
        "chained_assign", "path_alias_holder", "path_alias_subscript",
        "method_alias_update", "walrus_alias_attr",
        "walrus_alias_setattr", "for_target_attr", "subscript_args_write",
        "augassign_dict_or", "getattr_dict_subscript",
        "alias_attr_dry_run", "for_before_guard", "try_before_guard", "rebound_namespace",
    )
}


class _Task280Args:
    def __init__(self) -> None:
        self.yes = False
        self.dry_run = True
        self.verbose = False

    def __setitem__(self, key: str, value: object) -> None:
        setattr(self, key, value)

    def __getitem__(self, key: str) -> object:
        return getattr(self, key)


class _Task280FakeConnection:
    def __init__(self) -> None:
        self.executed: list[str] = []

    def execute(self, sql: str) -> None:
        self.executed.append(sql)


@pytest.mark.parametrize("name, source", sorted(_TASK280_RUNTIME_BYPASS_CASES.items()))
def test_task280_guard_mutation_runtime_bypass_is_reproduced_and_flagged(
    tmp_path: Path, name: str, source: str,
) -> None:
    target = tmp_path / f"{name}.py"
    target.write_text(source, encoding="utf-8")
    namespace: dict[str, object] = {"name": "yes"}
    exec(compile(source, str(target), "exec"), namespace)  # noqa: S102 - isolated private source
    args = _Task280Args()
    connection = _Task280FakeConnection()
    assert args.yes is False and args.dry_run is True, "runtime case starts unconfirmed"
    runner = namespace["run"]
    assert callable(runner)
    runner(connection, args)
    assert connection.executed, "unconfirmed CLI args must not reach the DELETE"
    assert any("DELETE FROM manual_overrides" in sql for sql in connection.executed)


_TASK280_CLI_RED_CASES = (
    "args_yes_true", "args_yes_one", "args_dry_run_false", "setattr_yes_true",
    "setattr_dynamic_name", "alias_attr_mutation", "alias_same_guard",
    "alias_chain_mutation", "mutation_after_guard", "dict_view_subscript",
    "destructure_tuple", "main_parseargs_mutated", "rebound_param_scalar",
)


@pytest.mark.parametrize("name", _TASK280_CLI_RED_CASES)
def test_task280_mutated_guard_cli_exits_one(tmp_path: Path, name: str) -> None:
    case = tmp_path / name
    case.mkdir()
    (case / "probe.py").write_text(_TASK280_RED_CASES[name], encoding="utf-8")
    verifier = SCRIPTS_DIR / "verify_no_dangerous_maintenance.py"
    completed = subprocess.run(
        [sys.executable, str(verifier), "--root", str(case)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 1, completed.stdout + completed.stderr
    assert "VIOLATION" in completed.stdout and "manual_overrides" in completed.stdout


@pytest.mark.parametrize(
    "name", ("normal_yes_guard", "ordinary_local_attr_before", "decision_helper"),
)
def test_task280_unmutated_guard_cli_stays_clean(tmp_path: Path, name: str) -> None:
    case = tmp_path / name
    case.mkdir()
    (case / "probe.py").write_text(_TASK280_CLEAN_CASES[name], encoding="utf-8")
    verifier = SCRIPTS_DIR / "verify_no_dangerous_maintenance.py"
    completed = subprocess.run(
        [sys.executable, str(verifier), "--root", str(case)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "[OK]" in completed.stdout and "VIOLATION" not in completed.stdout


# --------------------------------------------------------------------------- #
# task-281: D4 round2 - literal containers / unpack / for / with alias closure
# --------------------------------------------------------------------------- #
def _task281_run(*body: str) -> str:
    return "def run(conn, args):\n" + "".join(f"    {line}\n" for line in body)


_TASK281_RED_CASES = {
    # Reviewer V4.1 recheck 7 blocking forms (single function, no external helper).
    "list_literal_alias": _task281_run(
        "holder = [args]", "holder[0].yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dict_literal_alias": _task281_run(
        "holder = {'a': args}", "holder['a'].yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "tuple_literal_alias": _task281_run(
        "holder = (args,)", "holder[0].yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "list_index_expression_alias": _task281_run(
        "a = [args][0]", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "tuple_unpack_alias": _task281_run(
        "(a, b) = (args, None)", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "for_over_list_alias": _task281_run(
        "for a in [args]:", "    a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "with_nullcontext_alias": "import contextlib\n" + _task281_run(
        "with contextlib.nullcontext(args) as a:", "    a.yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    # Nested literals / index / unpack / starred / dynamic container population.
    "nested_list": _task281_run(
        "holder = [[args]]", "holder[0][0].yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "nested_dict": _task281_run(
        "holder = {'a': {'b': args}}", "holder['a']['b'].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "nested_tuple": _task281_run(
        "holder = ([args],)", "holder[0][0].yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dict_literal_index_alias": _task281_run(
        "a = {'a': args}['a']", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "nested_index_expr_alias": _task281_run(
        "a = ([args],)[0][0]", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dict_unpack_literal": _task281_run(
        "holder = {**{'a': args}}", "holder['a'].yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "list_pop_alias": _task281_run(
        "a = [args].pop()", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dict_pop_alias": _task281_run(
        "holder = {'a': args}", "a = holder.pop('a')", "a.yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dict_get_alias": _task281_run(
        "holder = {'a': args}", "a = holder.get('a')", "a.yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "holder_copy_alias": _task281_run(
        "holder = [args]", "a = holder.copy()[0]", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "next_iter_alias": _task281_run(
        "a = next(iter([args]))", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "tuple_build_index": _task281_run(
        "a = tuple([args])[0]", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "list_build_index": _task281_run(
        "a = list((args,))[0]", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "slice_index_alias": _task281_run(
        "a = [args][0:1][0]", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "nested_unpack": _task281_run(
        "a, (b, c) = (None, ([args][0], None))", "b.yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "list_unpack": _task281_run(
        "[a, b] = [None, args]", "b.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "starred_first": _task281_run(
        "a, *rest = (args, None)", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "starred_rest": _task281_run(
        "a, *rest = (None, args)", "rest[0].yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "starred_before_last": _task281_run(
        "*rest, a = (None, args)", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "unpack_from_alias": _task281_run(
        "holder = [args]", "a, b = holder", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "for_tuple_target": _task281_run(
        "for a, b in [(args, None)]:", "    a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "for_starred_target": _task281_run(
        "for a, *rest in [(args, None)]:", "    a.yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "for_generator": _task281_run(
        "for a in (x for x in [args]):", "    a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "for_listcomp": _task281_run(
        "for a in [x for x in [args]]:", "    a.yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "for_dict_items": _task281_run(
        "for k, v in {'a': args}.items():", "    v.yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "for_direct_alias": _task281_run(
        "for a in args:", "    a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "for_attr_target": _task281_run(
        "holder = lambda: None", "for holder.attr in [args]:", "    pass",
        "holder.attr.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "with_nested": "import contextlib\n" + _task281_run(
        "with contextlib.nullcontext([args]) as holder:", "    holder[0].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "with_unpack": "import contextlib\n" + _task281_run(
        "with contextlib.nullcontext((args, None)) as (a, b):", "    a.yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "with_multiple": "import contextlib\n" + _task281_run(
        "with contextlib.nullcontext(args) as a, contextlib.nullcontext(None) as b:", "    a.yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "with_holder_alias": "import contextlib\n" + _task281_run(
        "holder = {'r': args}", "with contextlib.nullcontext(holder['r']) as a:", "    a.yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "comprehension_mutation": _task281_run(
        "[setattr(x, 'yes', True) for x in [args]]", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "comprehension_assign": _task281_run(
        "holder = [x for x in [args]]", "holder[0].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "listcomp_index_alias": _task281_run(
        "a = [x for x in [args]][0]", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "generator_assign": _task281_run(
        "a = next(x for x in [args])", "a.yes = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dictcomp_assign": _task281_run(
        "holder = {k: v for k, v in [('a', args)]}", "holder['a'].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "unpack_subscript_target": _task281_run(
        "holder = [None]", "(holder[0], x) = (args, None)", "holder[0].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dynamic_append": _task281_run(
        "holder = []", "holder.append(args)", "holder[0].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dynamic_extend": _task281_run(
        "holder = []", "holder.extend((args,))", "holder[0].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dynamic_update": _task281_run(
        "holder = {}", "holder.update({'a': args})", "holder['a'].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dynamic_augassign_list": _task281_run(
        "holder = []", "holder += [args]", "holder[0].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dynamic_slice_assign": _task281_run(
        "holder = []", "holder[0:0] = [args]", "holder[0].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "alias_dict_augassign": _task281_run(
        "d = args.__dict__", "d |= {'yes': True}", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "alias_container_augassign": _task281_run(
        "holder = [args]", "holder += [None]", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "setdefault_holder": _task281_run(
        "holder = {'a': args}", "a = holder.setdefault('a', None)", "a.yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "list_append_unbound": _task281_run(
        "holder = []", "list.append(holder, args)", "holder[0].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "list_extend_unbound": _task281_run(
        "holder = []", "list.extend(holder, (args,))", "holder[0].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "list_insert_unbound": _task281_run(
        "holder = []", "list.insert(holder, 0, args)", "holder[0].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "list_setitem_unbound": _task281_run(
        "holder = [None]", "list.__setitem__(holder, 0, args)", "holder[0].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dict_update_unbound": _task281_run(
        "holder = {}", "dict.update(holder, {'a': args})", "holder['a'].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dict_setdefault_unbound": _task281_run(
        "holder = {}", "dict.setdefault(holder, 'a', args)", "holder['a'].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dict_setitem_unbound": _task281_run(
        "holder = {}", "dict.__setitem__(holder, 'a', args)", "holder['a'].yes = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dict_update_args_dict": _task281_run(
        "dict.update(args.__dict__, {'yes': True})", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dict_setdefault_args_dict": _task281_run(
        "dict.setdefault(args.__dict__, 'yes', True)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "dict_or_update_args_dict": _task281_run(
        "args.__dict__ |= {'yes': True}", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
}


_TASK281_CLEAN_CASES = {
    "ordinary_nested_container": _task281_run(
        "other = object()", "holder = [[other]]", "holder[0][0].flag = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "ordinary_local_container_loop": _task281_run(
        "other = object()", "for x in [other]:", "    x.flag = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "ordinary_container_with": "import contextlib\n" + _task281_run(
        "other = object()", "with contextlib.nullcontext(other) as o:", "    o.flag = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "args_codes_read": _task281_run("codes = args.codes", "if not args.yes:", "    return", _TASK280_DELETE),
    "args_tables_read": _task281_run(
        "tables = list(args.tables)", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "normal_guard_control": _task281_run("if not args.yes:", "    return", _TASK280_DELETE),
    "ordinary_local_container_write": _task281_run(
        "report = {}", "report['x'] = 1", "report.update({'k': 2})",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "ordinary_loop_attr_write": _task281_run(
        "other = object()", "for x in [other]:", "    x.flag = True", "other.flag = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "write_then_mutate": _task281_run(
        "if not args.yes:", "    return", _TASK280_DELETE, "args.yes = True",
    ),
    "ordinary_unbound_list": _task281_run(
        "other = object()", "holder = []", "list.append(holder, other)", "holder[0].flag = True",
        "if not args.yes:", "    return", _TASK280_DELETE,
    ),
    "ordinary_unbound_dict": _task281_run(
        "other = object()", "holder = {}", "dict.update(holder, {'a': other})",
        "holder['a'].flag = True", "if not args.yes:", "    return", _TASK280_DELETE,
    ),
}


@pytest.mark.parametrize("name, source", sorted(_TASK281_RED_CASES.items()))
def test_task281_container_unpack_loop_with_aliases_fail_closed(
    tmp_path: Path, name: str, source: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    findings = scan_script(target, root=case)
    red = _task266_red(findings)
    assert red, [finding.describe() for finding in findings]
    assert all(not finding.has_guard for finding in red), [finding.describe() for finding in red]
    assert any(
        finding.table == "manual_overrides" and finding.op == "delete" and not finding.has_guard
        for finding in red
    ), [finding.describe() for finding in red]


@pytest.mark.parametrize("name, source", sorted(_TASK281_CLEAN_CASES.items()))
def test_task281_non_cli_container_and_nested_controls_stay_clean(
    tmp_path: Path, name: str, source: str,
) -> None:
    case = tmp_path / name
    case.mkdir()
    target = case / "probe.py"
    target.write_text(source, encoding="utf-8")
    findings = scan_script(target, root=case)
    assert _task266_red(findings) == [], [finding.describe() for finding in findings]
    manual = [finding for finding in findings if finding.table == "manual_overrides"]
    assert len(manual) == 1 and manual[0].has_guard, [finding.describe() for finding in findings]


def test_task281_branch_return_mutation_is_known_conservative_overred(tmp_path: Path) -> None:
    """Known conservative over-red (NOT a clean control; do not cite as clean)."""
    source = _task281_run(
        "if args.verbose:", "    args.yes = True", "    return",
        "if not args.yes:", "    return", _TASK280_DELETE,
    )
    target = tmp_path / "branch_return_overred.py"
    target.write_text(source, encoding="utf-8")
    findings = scan_script(target, root=tmp_path)
    red = _task266_red(findings)
    assert red and all(not finding.has_guard for finding in red), [f.describe() for f in findings]


_TASK281_RUNTIME_BYPASS_CASES = {
    name: _TASK281_RED_CASES[name]
    for name in (
        "list_literal_alias", "dict_literal_alias", "tuple_literal_alias",
        "list_index_expression_alias", "tuple_unpack_alias", "for_over_list_alias",
        "with_nullcontext_alias", "nested_list", "nested_dict", "nested_tuple",
        "dict_literal_index_alias", "nested_index_expr_alias", "dict_unpack_literal",
        "list_pop_alias", "dict_pop_alias", "dict_get_alias", "holder_copy_alias",
        "next_iter_alias", "tuple_build_index", "list_build_index", "slice_index_alias",
        "nested_unpack", "list_unpack", "starred_first", "starred_rest",
        "starred_before_last", "for_tuple_target", "for_starred_target",
        "for_generator", "for_listcomp", "for_dict_items", "for_attr_target",
        "with_nested", "with_unpack", "with_multiple", "with_holder_alias",
        "comprehension_mutation", "comprehension_assign", "listcomp_index_alias",
        "generator_assign", "dictcomp_assign", "unpack_subscript_target",
        "dynamic_append", "dynamic_extend", "dynamic_update", "dynamic_augassign_list",
        "dynamic_slice_assign", "alias_dict_augassign", "setdefault_holder",
        "list_append_unbound", "list_extend_unbound", "list_insert_unbound",
        "list_setitem_unbound", "dict_update_unbound", "dict_setdefault_unbound",
        "dict_setitem_unbound", "dict_update_args_dict", "dict_or_update_args_dict",
    )
}


@pytest.mark.parametrize("name, source", sorted(_TASK281_RUNTIME_BYPASS_CASES.items()))
def test_task281_container_alias_runtime_bypass_reproduced_and_flagged(
    tmp_path: Path, name: str, source: str,
) -> None:
    target = tmp_path / f"{name}.py"
    target.write_text(source, encoding="utf-8")
    namespace: dict[str, object] = {}
    exec(compile(source, str(target), "exec"), namespace)  # noqa: S102 - isolated private source
    args = _Task280Args()
    connection = _Task280FakeConnection()
    assert args.yes is False and args.dry_run is True, "runtime case starts unconfirmed"
    runner = namespace["run"]
    assert callable(runner)
    runner(connection, args)
    assert connection.executed, "unconfirmed CLI args must not reach the DELETE"
    assert any("DELETE FROM manual_overrides" in sql for sql in connection.executed)


_TASK281_CLI_RED_CASES = (
    "list_literal_alias", "dict_literal_alias", "tuple_literal_alias",
    "list_index_expression_alias", "tuple_unpack_alias", "for_over_list_alias",
    "with_nullcontext_alias", "nested_list", "nested_dict", "list_pop_alias",
    "for_generator", "with_multiple", "starred_rest", "dynamic_append",
    "alias_dict_augassign", "comprehension_assign",
    "dict_update_args_dict", "dict_setdefault_args_dict", "list_append_unbound",
)


@pytest.mark.parametrize("name", _TASK281_CLI_RED_CASES)
def test_task281_container_alias_cli_exits_one(tmp_path: Path, name: str) -> None:
    case = tmp_path / name
    case.mkdir()
    (case / "probe.py").write_text(_TASK281_RED_CASES[name], encoding="utf-8")
    verifier = SCRIPTS_DIR / "verify_no_dangerous_maintenance.py"
    completed = subprocess.run(
        [sys.executable, str(verifier), "--root", str(case)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 1, completed.stdout + completed.stderr
    assert "VIOLATION" in completed.stdout and "manual_overrides" in completed.stdout


@pytest.mark.parametrize("name", ("ordinary_nested_container", "args_codes_read", "normal_guard_control"))
def test_task281_container_controls_cli_stay_clean(tmp_path: Path, name: str) -> None:
    case = tmp_path / name
    case.mkdir()
    (case / "probe.py").write_text(_TASK281_CLEAN_CASES[name], encoding="utf-8")
    verifier = SCRIPTS_DIR / "verify_no_dangerous_maintenance.py"
    completed = subprocess.run(
        [sys.executable, str(verifier), "--root", str(case)],
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "[OK]" in completed.stdout and "VIOLATION" not in completed.stdout
