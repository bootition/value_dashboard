"""维护脚本安全守卫（2026-08-14 红队 P2；2026-12-16 task-227 备份根锚点）。

破坏性维护脚本（patch_deducted_profit / revert_sse_circ / import_csmar 等）
直接修改正式数据库。统一提供：

1. confirm_destructive：--yes 显式确认；非交互（EOFError）无 --yes 时拒绝。
2. backup_tables：写操作前把受影响表 COPY 成 parquet 快照到
   .planning/maintenance-backup-<tag>-<ts>/（.planning 已 gitignore，
   不污染仓库，同时给手工回滚留出口）。
3. resolve_backup_root / resolve_backup_destination：所有备份写入共用的
   纯路径解析事实（task-227）。锚点必须是「名义绝对路径 == resolve 结果」
   的可信目录（根或祖先 junction/symlink/大小写重定向一律拒绝）；目标必须
   解析到该锚点内、不含 `..` 段、父链全部是目录；正式 data 根永远保留，
   不能当备份目标。缺省锚点不存在时允许随后创建。

两个防线缺一不可：备份在确认之后、写操作之前执行。
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from app.core.storage.path_policy import PathIsolationError, VdEnv, canonicalize_path

PROJECT_ROOT = Path(__file__).resolve().parents[1]

_PLANNING_DIRNAME = ".planning"
_MAX_COMPONENT_CHARS = 128
_MAX_COHORT_STEM_CHARS = 120
_MAX_COHORT_ATTEMPTS = 1000
_BACKUP_TAG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_BACKUP_TABLE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


def confirm_destructive(yes: bool) -> bool:
    """Return True only when the operator explicitly confirmed the mutation."""
    if yes:
        return True
    try:
        answer = input("此操作会修改正式数据库，输入 yes 继续: ")
    except EOFError:
        print("[ABORT] 未获得确认（--yes 或交互输入 yes），已终止。")
        return False
    if answer.strip().lower() != "yes":
        print("[ABORT] 未获得确认，已终止。")
        return False
    return True


def _has_parent_reference(raw: str | Path) -> bool:
    return ".." in str(raw).replace("\\", "/").split("/")


def _is_link_like(path: Path) -> bool:
    """True for symlinks/junctions (reparse points), without following them."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def _reject_existing_chain_problems(path: Path, *, label: str) -> None:
    """Reject links and existing non-directories along a nominal path chain."""
    for component in [path, *path.parents]:
        if not os.path.lexists(component):
            continue
        if _is_link_like(component):
            raise PathIsolationError(f"{label} 路径包含链接/重解析点: {component}")
        if not component.is_dir():
            raise PathIsolationError(f"{label} 的路径成分不是目录: {component}")


def _within(child: Path, parent: Path) -> bool:
    child_text = os.path.normcase(str(child)).rstrip("\\/")
    parent_text = os.path.normcase(str(parent)).rstrip("\\/")
    return child_text == parent_text or child_text.startswith(parent_text + os.sep)


def _trusted_anchor(raw_anchor: Path, *, label: str) -> Path:
    """Authorise an anchor only when nominal path == resolved path.

    A junction/symlink on the anchor or any ancestor (or a case-normalising
    redirect such as a lowercase drive letter) makes nominal != resolve.  Such
    an anchor is rejected; its resolved target is never treated as allowed
    (task-214 B1 / task-227).  A missing anchor is accepted because
    resolve(strict=False) still returns the nominal path when no existing
    component is redirected; the caller may create it afterwards.
    """
    anchor = Path(raw_anchor)
    if not anchor.is_absolute():
        raise PathIsolationError(f"{label} 必须是绝对路径: {anchor}")
    if _has_parent_reference(anchor):
        raise PathIsolationError(f"{label} 不允许 '..' 路径段: {anchor}")
    _reject_existing_chain_problems(anchor, label=label)
    resolved = canonicalize_path(anchor)
    if str(anchor) != str(resolved):
        raise PathIsolationError(
            f"{label} 名义路径与 resolve 不一致（链接/重定向或大小写变化）: "
            f"{anchor} -> {resolved}"
        )
    return resolved


def _trusted_anchors(
    *, env: VdEnv, run_root: Path | None, project_root: Path,
) -> tuple[Path, ...]:
    project = Path(project_root)
    if not project.is_absolute():
        raise PathIsolationError(f"项目根必须是绝对路径: {project}")
    anchors: list[Path] = [
        _trusted_anchor(project / _PLANNING_DIRNAME, label="备份锚点 .planning"),
    ]
    if env in {VdEnv.TEST, VdEnv.STAGING}:
        if run_root is None:
            raise PathIsolationError("TEST/STAGING 需要已验证的 run_root 才能解析备份根")
        anchors.append(_trusted_anchor(Path(run_root), label="备份锚点 run_root"))
    return tuple(anchors)


def _reserved_data_roots(project_root: Path) -> tuple[Path, ...]:
    """Formal data root computed from the validated repo root, never queried."""
    raw_data = Path(project_root) / "data"
    resolved_data = canonicalize_path(raw_data)
    roots: list[Path] = []
    for root in (raw_data, resolved_data):
        if root not in roots:
            roots.append(root)
    return tuple(roots)


def _validate_component(value: str, *, what: str) -> None:
    if not isinstance(value, str) or not value:
        raise PathIsolationError(f"{what} 必须是非空字符串: {value!r}")
    if "/" in value or "\\" in value or "\x00" in value:
        raise PathIsolationError(f"{what} 不能包含路径分隔符或 NUL: {value!r}")
    if value in {".", ".."} or ".." in value:
        raise PathIsolationError(f"{what} 不能包含 '..': {value!r}")
    if len(value) > _MAX_COMPONENT_CHARS:
        raise PathIsolationError(f"{what} 过长 (>{_MAX_COMPONENT_CHARS}): {value!r}")


def _validate_backup_tag(tag: str) -> str:
    """Tag becomes a directory component; keep it a strict safe token."""
    if not isinstance(tag, str) or not _BACKUP_TAG.fullmatch(tag):
        raise PathIsolationError(
            "备份 tag 只允许 [A-Za-z0-9_-]、首位字母数字且长度<=64: "
            f"{tag!r}"
        )
    return tag


def _validate_backup_table(table: str) -> str:
    """Table names become parquet file components and bare SQL identifiers."""
    if not isinstance(table, str) or not _BACKUP_TABLE.fullmatch(table):
        raise PathIsolationError(
            "备份表名只允许 SQL 标识符 [A-Za-z_][A-Za-z0-9_]* 且长度<=64: "
            f"{table!r}"
        )
    return table


def resolve_backup_destination(
    raw_root: str | Path,
    *,
    env: VdEnv,
    run_root: Path | None,
    project_root: Path,
    components: tuple[str, ...] = (),
) -> Path:
    """Resolve one backup root (plus safe components) through the shared facts.

    Callers: canonical ``backup_tables``, ``fix_core_tier1_misfill`` and
    ``repair_bs_subjects_implausible``.  Validation is pure (no mkdir, lock,
    COPY or DB read); every rejection raises ``PathIsolationError`` so callers
    can return bounded exit code 2 before creating any artifact.
    """
    project = Path(project_root)
    anchors = _trusted_anchors(env=env, run_root=run_root, project_root=project)
    non_formal = env in {VdEnv.TEST, VdEnv.STAGING}
    base = Path(run_root) if non_formal else project
    if non_formal and run_root is None:
        raise PathIsolationError("TEST/STAGING 需要已验证的 run_root 才能解析备份根")

    raw_path = Path(raw_root).expanduser()
    if _has_parent_reference(raw_root) or _has_parent_reference(raw_path):
        raise PathIsolationError(f"备份目标不允许 '..' 路径段: {raw_root!r}")
    if not raw_path.is_absolute():
        raw_path = base / raw_path
    for index, component in enumerate(components):
        _validate_component(component, what=f"备份路径成分[{index}]")
    raw_target = raw_path.joinpath(*components)
    if not raw_target.is_absolute():
        raise PathIsolationError(f"备份目标必须是绝对路径: {raw_target}")

    _reject_existing_chain_problems(raw_target, label="备份目标")
    resolved = canonicalize_path(raw_target)
    if str(raw_target) != str(resolved):
        raise PathIsolationError(
            f"备份目标名义路径与 resolve 不一致（链接/重定向或大小写变化）: "
            f"{raw_target} -> {resolved}"
        )
    anchor = next((candidate for candidate in anchors if _within(resolved, candidate)), None)
    if anchor is None:
        raise PathIsolationError(
            f"备份目标不在可信 scratch 锚点内: {resolved}；允许: "
            + ", ".join(str(candidate) for candidate in anchors)
        )
    data_roots = _reserved_data_roots(project)
    if any(_within(resolved, data_root) for data_root in data_roots):
        raise PathIsolationError(f"备份目标不能落在正式 data 根: {resolved}")
    return resolved


def resolve_backup_root(
    raw_root: str | Path,
    *,
    env: VdEnv,
    run_root: Path | None,
    project_root: Path,
) -> Path:
    """Validate and resolve a user-supplied backup root (no components)."""
    return resolve_backup_destination(
        raw_root,
        env=env,
        run_root=run_root,
        project_root=project_root,
    )


def reserve_backup_attempt(
    raw_root: str | Path,
    *,
    env: VdEnv,
    run_root: Path | None,
    project_root: Path,
    name_factory: Callable[[int], str],
    max_attempts: int = _MAX_COHORT_ATTEMPTS,
) -> Path:
    """Reserve one new, unique backup directory using a caller-provided naming rule.

    Every attempt first validates the candidate through the same pure
    ``resolve_backup_destination`` facts (trusted anchor, no ``..``, no
    links/junctions on any existing component, no non-directory parent), then
    atomically claims it with ``mkdir(parents=True, exist_ok=False)``.  An
    existing directory is treated as a collision and the next name is tried;
    an existing file, a file parent, or a link is rejected before any COPY.
    No overwrite/reuse, no sleep.  This is the single uniqueness/reservation
    rule shared by every caller (task-232); callers never reimplement it.
    """
    if not callable(name_factory):
        raise PathIsolationError(f"name_factory 必须可调用: {name_factory!r}")
    if max_attempts < 1:
        raise PathIsolationError(f"max_attempts 必须 >= 1: {max_attempts!r}")
    for ordinal in range(max_attempts):
        name = name_factory(ordinal)
        _validate_component(name, what="备份目录名")
        if len(name) > _MAX_COMPONENT_CHARS:
            raise PathIsolationError(f"备份目录名过长 (>{_MAX_COMPONENT_CHARS}): {name!r}")
        destination = resolve_backup_destination(
            raw_root,
            env=env,
            run_root=run_root,
            project_root=project_root,
            components=(name,),
        )
        try:
            destination.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            continue
        return destination
    raise PathIsolationError(
        f"无法为备份创建唯一目录（连续 {max_attempts} 个候选已存在）: "
        f"{name_factory(0)}"
    )


def reserve_backup_cohort(
    raw_root: str | Path,
    *,
    env: VdEnv,
    run_root: Path | None,
    project_root: Path,
    stem: str,
) -> Path:
    """Reserve one new, unique backup cohort directory under the trusted root.

    The first choice is exactly ``stem`` (the historical
    ``maintenance-backup-<tag>-<timestamp>`` path); an existing cohort with
    the same name is never reused or overwritten.  Collisions (same-second
    repeats or a concurrent writer) move to ``stem-1``, ``stem-2``, ... with
    a bounded number of attempts and an atomic ``mkdir(exist_ok=False)``.  No
    sleep or retry-time waiting is used.  Callers must report/return the
    actual created path, not the un-suffixed stem.
    """
    _validate_component(stem, what="备份目录名")
    if len(stem) > _MAX_COHORT_STEM_CHARS:
        raise PathIsolationError(f"备份目录名前缀过长 (>{_MAX_COHORT_STEM_CHARS}): {stem!r}")

    def _name(ordinal: int) -> str:
        return stem if ordinal == 0 else f"{stem}-{ordinal}"

    return reserve_backup_attempt(
        raw_root,
        env=env,
        run_root=run_root,
        project_root=project_root,
        name_factory=_name,
    )


def reserve_custom_backup_dir(
    raw_root: str | Path,
    *,
    env: VdEnv,
    run_root: Path | None,
    project_root: Path,
    stem: str,
) -> Path:
    """Reserve a user-supplied final backup directory without overwriting old data.

    ``raw_root`` is the exact directory the user asked for (e.g. a
    ``--backup-dir`` argument).  It is validated through the same trusted
    anchor facts.  When the exact directory is absent it is created atomically
    and returned as the actual destination; a concurrent winner makes the
    loser fall through to the existing-directory rule.  When the exact
    directory already exists and is empty, it is used as-is.  When it already
    holds data (old parquet or any other file), the caller never overwrites it:
    a unique cohort named ``stem`` / ``stem-1`` / ... is reserved **inside**
    it through the shared generator, so consecutive backups all keep old
    fields.  Callers must report the returned path, not the raw argument, and
    must call this while holding the single-writer lock so reusing an existing
    empty directory cannot race another writer.
    """
    _validate_component(stem, what="备份目录名")
    if len(stem) > _MAX_COHORT_STEM_CHARS:
        raise PathIsolationError(f"备份目录名前缀过长 (>{_MAX_COHORT_STEM_CHARS}): {stem!r}")
    exact = resolve_backup_destination(
        raw_root,
        env=env,
        run_root=run_root,
        project_root=project_root,
    )
    if not exact.exists():
        try:
            exact.mkdir(parents=True, exist_ok=False)
        except FileExistsError:
            pass
        else:
            return exact
    if not exact.is_dir():
        raise PathIsolationError(f"备份目录已存在但不是目录: {exact}")
    if not any(exact.iterdir()):
        return exact
    return reserve_backup_cohort(
        exact,
        env=env,
        run_root=run_root,
        project_root=project_root,
        stem=stem,
    )


def backup_tables(duck, tables: list[str], tag: str) -> Path:
    """Snapshot affected tables to parquet under .planning/ before mutation."""
    _validate_backup_tag(tag)
    if not isinstance(tables, (list, tuple)) or not tables:
        raise PathIsolationError(f"备份表列表必须是非空 list/tuple: {tables!r}")
    table_names = [_validate_backup_table(table) for table in tables]
    if len(set(table_names)) != len(table_names):
        raise PathIsolationError(f"备份表列表不能包含重复表: {table_names!r}")
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    destination = reserve_backup_cohort(
        _PLANNING_DIRNAME,
        env=VdEnv.FORMAL,
        run_root=None,
        project_root=PROJECT_ROOT,
        stem=f"maintenance-backup-{tag}-{timestamp}",
    )
    targets: list[tuple[str, Path]] = []
    for table in table_names:
        snapshot = destination / f"{table}.parquet"
        _validate_component(snapshot.name, what="备份文件名")
        target_path = resolve_backup_destination(
            snapshot,
            env=VdEnv.FORMAL,
            run_root=None,
            project_root=PROJECT_ROOT,
        )
        targets.append((table, target_path))
    with duck.write_connection() as conn:
        for table, target_path in targets:
            target = str(target_path).replace("'", "''")
            conn.execute(f"COPY {table} TO '{target}' (FORMAT PARQUET)")
    print(f"[BACKUP] 受影响表已自动备份到: {destination}")
    return destination
