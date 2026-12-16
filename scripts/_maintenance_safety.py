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
4. resolve_artifact_destination / select_artifact_destination：脚本自动
   生成的**文件叶**（JSON 报告）与备份目录/parquet 叶分开（task-238）。
   复用同一锚点/父链/正式 data 根事实；文件叶本身允许是既有普通 JSON
   文本文件（由 overwrite 语义显式决定是否刷新），但链接、目录与非普通
   文件一律拒绝；select 只在既有文件时换 `-1`/`-2` 后缀，不覆盖历史证据。
   文件写入走 stage -> (事务提交) -> publish 的独立文件系统步骤，不与 DB
   事务宣称原子。

两个防线缺一不可：备份在确认之后、写操作之前执行。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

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


def _reject_existing_directory_chain(path: Path, *, label: str) -> None:
    """Reject links and existing non-directories along a nominal directory chain."""
    for component in [path, *path.parents]:
        if not os.path.lexists(component):
            continue
        if _is_link_like(component):
            raise PathIsolationError(f"{label} 路径包含链接/重解析点: {component}")
        if not component.is_dir():
            raise PathIsolationError(f"{label} 的路径成分不是目录: {component}")


def _reject_existing_chain_problems(path: Path, *, label: str) -> None:
    """Reject links and existing non-directories along a nominal path chain."""
    _reject_existing_directory_chain(path, label=label)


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


class ArtifactOutputError(RuntimeError):
    """A validated artifact leaf could not be staged, published or verified.

    Kept distinct from DB/SQL exceptions so callers can report filesystem
    facts without swallowing a transaction failure (task-238).
    """


@dataclass(frozen=True)
class StagedArtifact:
    """Ownership descriptor for one staged artifact sibling (task-242).

    Records the absolute staged path plus the file identity (dev/inode) and
    the original content bytes (size + sha256) written by
    ``stage_artifact_json``.  ``publish_staged_artifact`` and
    ``discard_staged_artifact`` verify path + identity + content before any
    filesystem change, so another owner's ``*.staged`` file, a final leaf and
    a racer's file are never published or removed.
    """

    path: Path
    dev: int
    inode: int
    size: int
    sha256: str


def _staged_lstat(path: Path) -> os.stat_result:
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or _is_link_like(path):
        raise ArtifactOutputError(f"产物暂存文件是链接/重解析点: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise ArtifactOutputError(f"产物暂存文件不是普通文件: {path}")
    return info


def _unlink_own_staged(path: Path, identity: tuple[int, int]) -> None:
    """Remove a file only while it is still the exact inode we created."""
    try:
        if path.suffix != ".staged" or not os.path.lexists(path):
            return
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or _is_link_like(path):
            return
        if not stat.S_ISREG(info.st_mode):
            return
        if (info.st_dev, info.st_ino) != identity:
            return
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _verify_staged(staged: object, *, expected_parent: Path | None = None) -> Path:
    """Prove ``staged`` is still the exact own regular ``.staged`` sibling."""
    if not isinstance(staged, StagedArtifact):
        raise ArtifactOutputError(
            "产物暂存句柄必须是 stage_artifact_json 返回的 StagedArtifact 所有权描述"
        )
    path = staged.path
    if not isinstance(path, Path) or not path.is_absolute():
        raise ArtifactOutputError(f"产物暂存路径必须是绝对路径: {path}")
    if path.suffix != ".staged":
        raise ArtifactOutputError(f"产物暂存文件类型非法: {path}")
    if expected_parent is not None and path.parent != expected_parent:
        raise ArtifactOutputError(
            f"产物暂存文件必须与最终目标同目录: {path} vs {expected_parent}"
        )
    try:
        info = _staged_lstat(path)
        data = path.read_bytes()
    except OSError as error:
        raise ArtifactOutputError(f"产物暂存文件检查失败: {error}") from error
    if (info.st_dev, info.st_ino) != (staged.dev, staged.inode):
        raise ArtifactOutputError(f"产物暂存文件身份已变化（inode 不匹配）: {path}")
    if len(data) != staged.size or hashlib.sha256(data).hexdigest() != staged.sha256:
        raise ArtifactOutputError(f"产物暂存文件内容已变化（bytes hash 不匹配）: {path}")
    return path


def resolve_artifact_destination(
    raw_path: str | Path,
    *,
    env: VdEnv,
    run_root: Path | None,
    project_root: Path,
    allow_existing_file: bool = True,
) -> Path:
    """Resolve one artifact **file leaf** under the shared trusted anchors.

    Uses the same pure facts as ``resolve_backup_destination``: trusted
    ``<project>/.planning`` (plus validated TEST/STAGING run_root), no ``..``,
    no link/reparse point or non-directory on any existing ancestor, nominal
    path == resolved path, and formal ``data`` roots always reserved.  The one
    deliberate difference is leaf semantics: a backup destination must be a
    new directory/parquet leaf (existing data is never overwritten), whereas an
    artifact leaf is a file that may already exist as a regular JSON report.
    Existing regular files are only accepted when ``allow_existing_file`` is
    true; links, directories and non-regular leaves are always rejected.
    """
    project = Path(project_root)
    anchors = _trusted_anchors(env=env, run_root=run_root, project_root=project)
    non_formal = env in {VdEnv.TEST, VdEnv.STAGING}
    if non_formal and run_root is None:
        raise PathIsolationError("TEST/STAGING 需要已验证的 run_root 才能解析产物路径")
    base = Path(run_root) if non_formal else project

    raw_text = str(raw_path)
    if raw_text.endswith(("/", "\\")):
        raise PathIsolationError(f"产物目标必须是文件叶而不是目录路径: {raw_path!r}")
    raw_path_obj = Path(raw_path).expanduser()
    if _has_parent_reference(raw_path) or _has_parent_reference(raw_path_obj):
        raise PathIsolationError(f"产物目标不允许 '..' 路径段: {raw_path!r}")
    if not raw_path_obj.is_absolute():
        raw_path_obj = base / raw_path_obj
    if not raw_path_obj.is_absolute():
        raise PathIsolationError(f"产物目标必须是绝对路径: {raw_path_obj}")

    label = "产物目标"
    _reject_existing_directory_chain(raw_path_obj.parent, label=label)
    if os.path.lexists(raw_path_obj):
        if _is_link_like(raw_path_obj):
            raise PathIsolationError(f"{label} 路径包含链接/重解析点: {raw_path_obj}")
        if raw_path_obj.is_dir():
            raise PathIsolationError(f"{label} 必须是文件而不是目录: {raw_path_obj}")
        info = os.lstat(raw_path_obj)
        if not stat.S_ISREG(info.st_mode):
            raise PathIsolationError(f"{label} 必须是普通文件: {raw_path_obj}")
        if not allow_existing_file:
            raise PathIsolationError(f"{label} 已存在且不允许覆盖: {raw_path_obj}")

    resolved = canonicalize_path(raw_path_obj)
    if str(raw_path_obj) != str(resolved):
        raise PathIsolationError(
            f"{label} 名义路径与 resolve 不一致（链接/重定向或大小写变化）: "
            f"{raw_path_obj} -> {resolved}"
        )
    anchor = next((candidate for candidate in anchors if _within(resolved, candidate)), None)
    if anchor is None:
        raise PathIsolationError(
            f"{label} 不在可信 scratch 锚点内: {resolved}；允许: "
            + ", ".join(str(candidate) for candidate in anchors)
        )
    data_roots = _reserved_data_roots(project)
    if any(_within(resolved, data_root) for data_root in data_roots):
        raise PathIsolationError(f"{label} 不能落在正式 data 根: {resolved}")
    return resolved


def select_artifact_destination(
    directory: str | Path,
    stem: str,
    *,
    suffix: str = ".json",
    env: VdEnv,
    run_root: Path | None,
    project_root: Path,
    max_attempts: int = _MAX_COHORT_ATTEMPTS,
) -> Path:
    """Choose a not-yet-existing artifact file path under a validated directory.

    Pure path facts only: never creates directories or files.  The exact
    historical name (``stem + suffix``) is preserved when free; an existing
    regular file is never overwritten or reused, so consecutive same-second
    runs get ``stem-1``, ``stem-2``, ... instead (bounded attempts, no sleep).
    A link or directory at the leaf or any link in the parent chain fails
    closed through ``resolve_artifact_destination``.
    """
    if max_attempts < 1:
        raise PathIsolationError(f"max_attempts 必须 >= 1: {max_attempts!r}")
    _validate_component(stem, what="产物文件名前缀")
    if not isinstance(suffix, str) or not suffix:
        raise PathIsolationError(f"产物文件名后缀必须是非空字符串: {suffix!r}")
    _validate_component(suffix, what="产物文件名后缀")
    if len(stem) + len(suffix) > _MAX_COMPONENT_CHARS:
        raise PathIsolationError(f"产物文件名过长 (>{_MAX_COMPONENT_CHARS}): {stem}{suffix}")

    directory_path = Path(directory)
    base_candidate = directory_path / f"{stem}{suffix}"
    resolved_base = resolve_artifact_destination(
        base_candidate,
        env=env,
        run_root=run_root,
        project_root=project_root,
        allow_existing_file=True,
    )
    resolved_directory = resolved_base.parent
    for ordinal in range(max_attempts):
        name = f"{stem}{suffix}" if ordinal == 0 else f"{stem}-{ordinal}{suffix}"
        _validate_component(name, what="产物文件名")
        candidate = resolved_directory / name
        if os.path.lexists(candidate):
            if _is_link_like(candidate):
                raise PathIsolationError(f"产物目标已存在且为链接/重解析点: {candidate}")
            if candidate.is_dir():
                raise PathIsolationError(f"产物目标已存在且是目录: {candidate}")
            continue
        return resolve_artifact_destination(
            candidate,
            env=env,
            run_root=run_root,
            project_root=project_root,
            allow_existing_file=False,
        )
    raise PathIsolationError(
        f"无法为产物分配唯一文件名（连续 {max_attempts} 个候选已存在）: "
        f"{resolved_directory / (stem + suffix)}"
    )


def stage_artifact_json(
    raw_path: str | Path,
    payload: Any,
    *,
    env: VdEnv,
    run_root: Path | None,
    project_root: Path,
) -> StagedArtifact:
    """Serialize JSON and write it to a private staged sibling file.

    The destination is validated first (resolver is pure); parent directories
    are created only here and only for a real write.  The staged bytes are
    flushed and fsynced, but the destination is **not** published: the caller
    publishes after its authoritative DB transaction commits (or discards the
    staged sibling on rollback).  The return value is the ownership
    descriptor (``StagedArtifact``: absolute path, dev/inode, original bytes
    size + sha256) that publish/discard must verify before touching the file.
    Failures are wrapped as ``ArtifactOutputError`` so transaction/SQL errors
    stay distinguishable.
    """
    try:
        text = json.dumps(payload, ensure_ascii=False, indent=1)
    except (TypeError, ValueError) as error:
        raise ArtifactOutputError(f"产物 JSON 序列化失败: {error}") from error
    try:
        destination = resolve_artifact_destination(
            raw_path,
            env=env,
            run_root=run_root,
            project_root=project_root,
            allow_existing_file=True,
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        # Re-check after mkdir: every existing component must now be a real dir.
        destination = resolve_artifact_destination(
            destination,
            env=env,
            run_root=run_root,
            project_root=project_root,
            allow_existing_file=True,
        )
    except (OSError, PathIsolationError) as error:
        raise ArtifactOutputError(f"产物 JSON 目标校验/父目录创建失败: {error}") from error

    staged: Path | None = None
    identity: tuple[int, int] | None = None
    try:
        fd, staged_name = tempfile.mkstemp(
            prefix=f".{destination.stem}.", suffix=".staged", dir=str(destination.parent)
        )
        staged = Path(staged_name)
        if not staged.is_absolute():
            raise ArtifactOutputError(f"产物暂存路径必须是绝对路径: {staged}")
        info = _staged_lstat(staged)
        identity = (info.st_dev, info.st_ino)
        data = text.encode("utf-8")
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if staged.read_bytes() != data:
            raise ArtifactOutputError("产物 JSON 暂存写入后回读不一致")
        final_info = _staged_lstat(staged)
        return StagedArtifact(
            path=staged,
            dev=final_info.st_dev,
            inode=final_info.st_ino,
            size=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
        )
    except (OSError, ValueError, ArtifactOutputError) as error:
        if staged is not None and identity is not None:
            _unlink_own_staged(staged, identity)
        if isinstance(error, ArtifactOutputError):
            raise
        raise ArtifactOutputError(f"产物 JSON 暂存写入失败: {error}") from error


def publish_staged_artifact(
    staged: StagedArtifact,
    raw_path: str | Path,
    *,
    env: VdEnv,
    run_root: Path | None,
    project_root: Path,
    overwrite: bool = False,
) -> Path:
    """Publish a staged JSON sibling to its validated final leaf atomically.

    This is a filesystem step independent of any DB transaction: callers must
    state separately whether the DB committed and whether this publish/verify
    succeeded.  Existing final files are refused unless ``overwrite=True``
    (explicit in-place JSON refresh); the default preserves historical
    evidence and uses only the truly atomic no-clobber primitive ``os.link``.
    An existing leaf **or** a filesystem that cannot hard-link fails closed
    with ``ArtifactOutputError``: there is no check-then-replace fallback, so a
    racer's file can never be overwritten.  Parent-chain validation and the
    staged ownership (path/identity/content) are verified here.
    """
    try:
        destination = resolve_artifact_destination(
            raw_path,
            env=env,
            run_root=run_root,
            project_root=project_root,
            allow_existing_file=overwrite,
        )
    except PathIsolationError as error:
        raise ArtifactOutputError(f"产物 JSON 发布目标校验失败: {error}") from error

    staged_path = _verify_staged(staged, expected_parent=destination.parent)
    if overwrite:
        try:
            os.replace(staged_path, destination)
        except OSError as error:
            raise ArtifactOutputError(f"产物 JSON 发布失败: {error}") from error
        return destination

    try:
        os.link(staged_path, destination)
    except FileExistsError as error:
        raise ArtifactOutputError(f"产物目标已存在，拒绝覆盖历史文件: {destination}") from error
    except OSError as error:
        raise ArtifactOutputError(
            "产物 JSON 目标无法以原子不覆盖方式发布（硬链接不可用/失败），"
            f"拒绝改用覆盖语义: {destination}: {error}",
        ) from error
    discard_staged_artifact(staged)
    return destination


def discard_staged_artifact(staged: object) -> None:
    """Best-effort removal of **this run's own** staged sibling; never final.

    Only a ``StagedArtifact`` descriptor can authorise a delete, and only while
    the path is still the same absolute regular non-link ``.staged`` sibling
    with the same dev/inode and the same content bytes.  A missing path (already
    moved by a legitimate publish) is a no-op; anything replaced, re-linked or
    owned by someone else is left untouched.
    """
    if not isinstance(staged, StagedArtifact):
        return
    try:
        path = staged.path
        if not path.is_absolute() or path.suffix != ".staged":
            return
        if not os.path.lexists(path):
            return
        _verify_staged(staged)
        path.unlink(missing_ok=True)
    except (OSError, ArtifactOutputError):
        pass


def write_artifact_json(
    raw_path: str | Path,
    payload: Any,
    *,
    env: VdEnv,
    run_root: Path | None,
    project_root: Path,
    overwrite: bool = False,
) -> Path:
    """Stage + publish one JSON artifact leaf; callers must pass ``overwrite``.

    Convenience for callers whose whole operation is one filesystem write; it
    is stage + publish, not a claim that the filesystem write is atomic with
    any database transaction.  The default is no-clobber (fail closed when the
    leaf exists or the filesystem cannot hard-link); ``overwrite=True`` is the
    explicit refresh of an existing JSON leaf.
    """
    staged = stage_artifact_json(
        raw_path, payload, env=env, run_root=run_root, project_root=project_root
    )
    try:
        return publish_staged_artifact(
            staged,
            raw_path,
            env=env,
            run_root=run_root,
            project_root=project_root,
            overwrite=overwrite,
        )
    except BaseException:
        discard_staged_artifact(staged)
        raise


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
