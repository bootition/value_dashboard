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
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from app.core.storage.path_policy import (
    DatabasePathSet,
    PathIsolationError,
    VdEnv,
    canonicalize_path,
)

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


# ─── task-259：UPDATE 写前真实主键备份覆盖（同锁同事务；不是行数匹配）──────


class BackupCoverageError(RuntimeError):
    """写前备份覆盖不可证明；调用方必须在任何 DML 之前放弃写入。"""


@dataclass(frozen=True)
class BackupUpdateCoverage:
    """一次 UPDATE 的写前覆盖证明结果（只报告本次 guard 的真实读数）。"""

    table: str
    primary_key: tuple[str, ...]
    target_row_count: int
    backup_row_count: int
    backup_path: Path
    backup_dir: Path
    backup_size: int
    backup_sha256: str


_UPDATE_BACKUP_TABLES: dict[str, tuple[str, ...]] = {
    "price_daily_raw": ("stock_code", "trade_date"),
    "price_daily_qfq": ("stock_code", "trade_date"),
    "indicator_snapshot": ("stock_code", "report_date"),
}
_COVERAGE_KEY_TYPES: dict[str, frozenset[str]] = {
    "stock_code": frozenset({"VARCHAR"}),
    "trade_date": frozenset({"DATE"}),
    "report_date": frozenset({"DATE"}),
}
_COVERAGE_FORBIDDEN_KEYWORDS = frozenset({
    "update", "delete", "insert", "drop", "alter", "create", "copy", "attach",
    "detach", "pragma", "call", "execute", "merge", "truncate", "vacuum",
    "checkpoint", "grant", "revoke", "install", "load", "returning",
})
_COVERAGE_WHERE_FORBIDDEN = frozenset({
    "select", "with", "from", "join", "on", "using", "order", "limit", "offset",
    "union", "except", "intersect", "returning", "group", "having", "values",
    "set", "where", "into",
})
_COVERAGE_RESERVED_ALIASES = frozenset({
    "set", "from", "where", "update", "join", "on", "using", "as", "and", "or",
    "not", "with", "select", "values",
})
_COVERAGE_IDENTIFIER = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")


@dataclass(frozen=True)
class _CoverageSqlToken:
    kind: str  # word | name | string | placeholder | punct | op
    text: str
    start: int
    end: int


def _coverage_parser_error(message: str) -> Exception:
    """Malformed UPDATE SQL keeps DuckDB's ParserException class (same sink)."""
    import duckdb

    return duckdb.ParserException(message)


def _coverage_sql_tokens(sql: str) -> list[_CoverageSqlToken]:
    """Bounded tokenizer for real UPDATE SQL (strings/comments/parens safe).

    Strings, quoted identifiers, dollar strings and SQL comments are consumed as
    opaque regions so keywords or '?' inside them never disturb clause
    extraction or placeholder counting.  Anything outside those regions is
    tokenized into words / punctuation / operators with exact source spans.
    """
    tokens: list[_CoverageSqlToken] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char.isspace():
            index += 1
            continue
        if sql.startswith("--", index):
            newline = sql.find("\n", index + 2)
            index = length if newline < 0 else newline + 1
            continue
        if sql.startswith("/*", index):
            depth = 1
            index += 2
            while index < length and depth:
                if sql.startswith("/*", index):
                    depth += 1
                    index += 2
                elif sql.startswith("*/", index):
                    depth -= 1
                    index += 2
                else:
                    index += 1
            if depth:
                raise _coverage_parser_error("UPDATE SQL 含未闭合块注释")
            continue
        if char == "'":
            start = index
            index += 1
            while True:
                if index >= length:
                    raise _coverage_parser_error("UPDATE SQL 含未闭合字符串字面量")
                if sql[index] == "'":
                    if index + 1 < length and sql[index + 1] == "'":
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            tokens.append(_CoverageSqlToken("string", sql[start:index], start, index))
            continue
        if char == '"':
            start = index
            index += 1
            while True:
                if index >= length:
                    raise _coverage_parser_error("UPDATE SQL 含未闭合双引号标识符")
                if sql[index] == '"':
                    if index + 1 < length and sql[index + 1] == '"':
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            tokens.append(_CoverageSqlToken("name", sql[start:index], start, index))
            continue
        if char == "$":
            match = re.match(r"\$([A-Za-z_][A-Za-z0-9_]*)?\$", sql[index:])
            if match is not None:
                tag = match.group(0)
                start = index
                close = sql.find(tag, index + len(tag))
                if close < 0:
                    raise _coverage_parser_error("UPDATE SQL 含未闭合 dollar 字符串")
                index = close + len(tag)
                tokens.append(_CoverageSqlToken("string", sql[start:index], start, index))
                continue
        if char == "?":
            tokens.append(_CoverageSqlToken("placeholder", "?", index, index + 1))
            index += 1
            continue
        if char in "(),;":
            tokens.append(_CoverageSqlToken("punct", char, index, index + 1))
            index += 1
            continue
        if char.isalnum() or char == "_":
            start = index
            index += 1
            while index < length and (sql[index].isalnum() or sql[index] == "_"):
                index += 1
            tokens.append(_CoverageSqlToken("word", sql[start:index], start, index))
            continue
        tokens.append(_CoverageSqlToken("op", char, index, index + 1))
        index += 1
    return tokens


def _coverage_parse_bounded_update(
    update_sql: str,
    *,
    table: str,
    primary_key: tuple[str, ...],
    params: tuple[Any, ...],
) -> tuple[str, tuple[Any, ...]]:
    """Derive 'WITH? SELECT DISTINCT keycols FROM sameTarget, sources WHERE same'.

    The target query is built from the **same** UPDATE SQL text: the optional
    CTE prefix, UPDATE target+alias, FROM/JOIN sources and WHERE predicate are
    preserved verbatim; only the 'UPDATE target SET ...' head is replaced by
    'SELECT keycols FROM target, sources'.  SET placeholders (at most one
    multiplier '?') are dropped from the bound parameters; CTE/FROM/WHERE
    placeholders are retained in textual order.
    """
    tokens = _coverage_sql_tokens(update_sql)
    if not tokens:
        raise BackupCoverageError("UPDATE SQL 无有效 token")
    if any(token.text == ";" for token in tokens):
        raise BackupCoverageError("拒绝多语句/分号：只接受单条有界 UPDATE")
    if tokens[0].kind != "word" or tokens[0].text.lower() not in {"with", "update"}:
        raise BackupCoverageError(
            "只接受单条有界 UPDATE（可带前置 WITH CTE）；拒绝 DELETE/DROP/SELECT 等"
        )
    depth = 0
    main_update: int | None = None
    for index, token in enumerate(tokens):
        if token.text == "(":
            depth += 1
        elif token.text == ")":
            depth -= 1
            if depth < 0:
                raise _coverage_parser_error("UPDATE SQL 括号不平衡")
        elif depth == 0 and token.kind == "word" and token.text.lower() == "update":
            if main_update is None:
                main_update = index
            else:
                raise BackupCoverageError("拒绝多条/第二个顶层 UPDATE 语句")
    if depth != 0:
        raise _coverage_parser_error("UPDATE SQL 括号不平衡")
    if main_update is None:
        raise BackupCoverageError("WITH 前缀后缺少顶层 UPDATE")
    for index, token in enumerate(tokens):
        if index == main_update:
            continue
        if token.kind == "word" and token.text.lower() in _COVERAGE_FORBIDDEN_KEYWORDS:
            raise BackupCoverageError(
                f"UPDATE SQL 含禁止关键字 {token.text!r}；只接受单条有界 UPDATE"
            )

    cursor = main_update + 1
    if cursor >= len(tokens) or tokens[cursor].kind != "word":
        raise _coverage_parser_error("UPDATE 目标表缺失或不是裸标识符")
    target_token = tokens[cursor]
    if target_token.text.lower() != table:
        raise BackupCoverageError(
            f"UPDATE 目标表 {target_token.text!r} 与声明 table={table!r} 不一致"
        )
    cursor += 1
    alias: str | None = None
    if (
        cursor < len(tokens)
        and tokens[cursor].kind == "word"
        and tokens[cursor].text.lower() == "as"
    ):
        cursor += 1
        if cursor >= len(tokens) or tokens[cursor].kind != "word":
            raise _coverage_parser_error("UPDATE target alias 缺失")
        alias = tokens[cursor].text
        cursor += 1
    elif (
        cursor < len(tokens)
        and tokens[cursor].kind == "word"
        and tokens[cursor].text.lower() not in {"set", "from", "where"}
    ):
        alias = tokens[cursor].text
        cursor += 1
    if alias is not None and (
        _COVERAGE_IDENTIFIER.fullmatch(alias) is None
        or alias.lower() in _COVERAGE_RESERVED_ALIASES
    ):
        raise BackupCoverageError(f"UPDATE target alias 非法: {alias!r}")
    if (
        cursor >= len(tokens)
        or tokens[cursor].kind != "word"
        or tokens[cursor].text.lower() != "set"
    ):
        raise _coverage_parser_error("UPDATE 缺少 SET 子句或头部不可解析")
    set_index = cursor
    clause_start = set_index + 1

    scan_depth = 0
    from_index: int | None = None
    where_index: int | None = None
    for index in range(clause_start, len(tokens)):
        token = tokens[index]
        if token.text == "(":
            scan_depth += 1
        elif token.text == ")":
            scan_depth -= 1
        elif scan_depth == 0 and token.kind == "word":
            lowered = token.text.lower()
            if lowered == "from":
                if from_index is not None or where_index is not None:
                    raise _coverage_parser_error("UPDATE 含多个/错位顶层 FROM")
                from_index = index
            elif lowered == "where":
                if where_index is not None:
                    raise _coverage_parser_error("UPDATE 含多个顶层 WHERE")
                if from_index is not None and index < from_index:
                    raise _coverage_parser_error("WHERE 出现在 FROM 之前")
                where_index = index
            elif lowered == "set":
                raise BackupCoverageError("UPDATE 含多个顶层 SET 子句")

    set_end_index = (
        from_index
        if from_index is not None
        else (where_index if where_index is not None else len(tokens))
    )
    set_start_offset = tokens[set_index].end
    set_end_offset = (
        tokens[set_end_index].start if set_end_index < len(tokens) else len(update_sql)
    )
    set_text = update_sql[set_start_offset:set_end_offset]
    if not set_text.strip():
        raise _coverage_parser_error("SET 子句为空")
    set_tokens = tokens[clause_start:set_end_index]
    groups: list[list[_CoverageSqlToken]] = []
    current: list[_CoverageSqlToken] = []
    group_depth = 0
    for token in set_tokens:
        if token.text == "(":
            group_depth += 1
        elif token.text == ")":
            group_depth -= 1
        if group_depth == 0 and token.text == ",":
            groups.append(current)
            current = []
            continue
        current.append(token)
    groups.append(current)
    if not set_tokens or any(not group for group in groups):
        raise _coverage_parser_error("SET 赋值列表为空或不完整")
    for group in groups:
        equals = [i for i, t in enumerate(group) if t.kind == "op" and t.text == "="]
        if not equals:
            raise _coverage_parser_error("SET 赋值缺少 '='")
        eq = equals[0]
        if eq == 0 or eq == len(group) - 1:
            raise _coverage_parser_error("SET 赋值左右不完整")
        lhs = group[:eq]
        rhs = group[eq + 1:]
        if any(t.kind == "placeholder" for t in lhs):
            raise BackupCoverageError("SET 左侧不允许 ? 参数")
        if rhs[0].kind == "word" and rhs[0].text.lower() in {"from", "where", "set"}:
            raise _coverage_parser_error("SET 赋值右侧为空")

    from_text: str | None = None
    if from_index is not None:
        from_end_index = where_index if where_index is not None else len(tokens)
        from_start_offset = tokens[from_index].end
        from_end_offset = (
            tokens[from_end_index].start
            if from_end_index < len(tokens)
            else len(update_sql)
        )
        from_text = update_sql[from_start_offset:from_end_offset].strip()
        if not from_text:
            raise _coverage_parser_error("FROM 子句为空")

    if where_index is None:
        raise BackupCoverageError("UPDATE 缺少 WHERE 谓词；拒绝无界写入的写前覆盖证明")
    where_start_offset = tokens[where_index].end
    where_text = update_sql[where_start_offset:].strip()
    if not where_text:
        raise _coverage_parser_error("WHERE 子句为空")
    tail_depth = 0
    for token in tokens[where_index + 1:]:
        if token.text == "(":
            tail_depth += 1
        elif token.text == ")":
            tail_depth -= 1
        elif (
            tail_depth == 0
            and token.kind == "word"
            and token.text.lower() in _COVERAGE_WHERE_FORBIDDEN
        ):
            raise BackupCoverageError(
                f"WHERE 后出现顶层子句关键字 {token.text!r}；拒绝把额外子句混入目标查询"
            )

    for token in tokens[main_update:clause_start]:
        if token.kind == "placeholder":
            raise BackupCoverageError("UPDATE 头部/别名区域不允许 ? 参数")

    all_placeholders = [
        index for index, token in enumerate(tokens) if token.kind == "placeholder"
    ]
    if len(params) != len(all_placeholders):
        raise BackupCoverageError(
            f"UPDATE 参数数量不匹配：SQL 有 {len(all_placeholders)} 个 ?，"
            f"params 有 {len(params)} 个"
        )
    from_end_for_ph = where_index if where_index is not None else len(tokens)
    set_end_for_ph = from_index if from_index is not None else from_end_for_ph
    set_ordinals = [
        ordinal
        for ordinal, token_index in enumerate(all_placeholders)
        if set_index < token_index < set_end_for_ph
    ]
    if len(set_ordinals) > 1:
        raise BackupCoverageError("SET 子句最多允许一个 ? 参数（倍率）")
    for token_index in all_placeholders:
        if token_index < main_update:
            continue  # CTE prefix placeholder (kept)
        if set_index < token_index < set_end_for_ph:
            continue  # SET placeholder (dropped from the target SELECT)
        if from_index is not None and from_index < token_index < from_end_for_ph:
            continue  # FROM/JOIN placeholder (kept)
        if where_index is not None and token_index > where_index:
            continue  # WHERE placeholder (kept)
        raise BackupCoverageError(
            f"UPDATE 的 ? 参数位置不属于 CTE/SET/FROM/WHERE（token #{token_index}）"
        )
    dropped = set(set_ordinals)
    select_params = tuple(
        value for position, value in enumerate(params) if position not in dropped
    )

    target_ref = f"{table} AS {alias}" if alias else table
    from_sql = f"FROM {target_ref}, {from_text}" if from_text else f"FROM {target_ref}"
    key_select = ", ".join(
        f"{alias or table}.{column} AS {column}" for column in primary_key
    )
    cte_prefix = update_sql[:tokens[main_update].start]
    if cte_prefix.strip():
        if tokens[0].kind != "word" or tokens[0].text.lower() != "with":
            raise BackupCoverageError("仅支持 WITH CTE 前缀")
        prefix = cte_prefix
    else:
        prefix = ""
    target_select = (
        f"{prefix}SELECT DISTINCT {key_select} {from_sql} WHERE {where_text}\n"
    )
    return target_select, select_params


def _validate_coverage_artifact_path(
    backup_path: object,
    backup_dir: object,
    *,
    table: str,
    paths: DatabasePathSet,
) -> Path:
    """Prove the backup parquet is the exact anchored per-table artifact."""
    if not isinstance(paths, DatabasePathSet):
        raise BackupCoverageError("paths 必须是已验证的 DatabasePathSet")
    try:
        paths.validate()
    except PathIsolationError as error:
        raise BackupCoverageError(f"paths 校验失败: {error}") from error
    if not isinstance(backup_dir, Path) or not isinstance(backup_path, Path):
        raise BackupCoverageError("backup_dir/backup_path 必须是 pathlib.Path")
    if not backup_dir.is_absolute() or not backup_path.is_absolute():
        raise BackupCoverageError("backup_dir/backup_path 必须是绝对路径")
    if _has_parent_reference(backup_dir) or _has_parent_reference(backup_path):
        raise BackupCoverageError("backup_dir/backup_path 不允许 '..' 路径段")
    try:
        resolved_dir = resolve_backup_destination(
            backup_dir,
            env=paths.env,
            run_root=paths.run_root,
            project_root=PROJECT_ROOT,
        )
    except PathIsolationError as error:
        raise BackupCoverageError(
            f"备份目录不在可信锚点/校验失败: {error}"
        ) from error
    if resolved_dir != backup_dir:
        raise BackupCoverageError(f"备份目录必须是规范化绝对路径: {resolved_dir}")
    if _is_link_like(resolved_dir) or not resolved_dir.is_dir():
        raise BackupCoverageError(f"备份目录必须是已存在的普通目录: {resolved_dir}")
    expected = resolved_dir / f"{table}.parquet"
    if backup_path != expected:
        raise BackupCoverageError(
            f"备份文件必须是对应表 {table!r} 的规范化产物 {expected}，实际 {backup_path}"
        )
    try:
        resolved_file = resolve_artifact_destination(
            backup_path,
            env=paths.env,
            run_root=paths.run_root,
            project_root=PROJECT_ROOT,
            allow_existing_file=True,
        )
    except PathIsolationError as error:
        raise BackupCoverageError(f"备份 parquet 路径校验失败: {error}") from error
    if resolved_file != backup_path:
        raise BackupCoverageError(f"备份 parquet 必须是规范化实际路径: {resolved_file}")
    try:
        info = os.lstat(resolved_file)
    except OSError as error:
        raise BackupCoverageError(
            f"备份 parquet 不存在或不可访问: {resolved_file}: {error}"
        ) from error
    if _is_link_like(resolved_file) or not stat.S_ISREG(info.st_mode):
        raise BackupCoverageError(
            f"备份 parquet 必须是普通文件（拒绝链接/目录）: {resolved_file}"
        )
    if info.st_size <= 0:
        raise BackupCoverageError(f"备份 parquet 为空文件: {resolved_file}")
    return resolved_file


def _coverage_file_identity(path: Path) -> tuple[int, int, int, str]:
    """Snapshot file identity (dev/inode/size/sha256) without following links."""
    try:
        info = os.lstat(path)
    except OSError as error:
        raise BackupCoverageError(f"备份 parquet 不可访问: {path}: {error}") from error
    if _is_link_like(path) or not stat.S_ISREG(info.st_mode):
        raise BackupCoverageError(f"备份 parquet 必须是普通文件: {path}")
    digest = hashlib.sha256()
    size = 0
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                digest.update(chunk)
    except OSError as error:
        raise BackupCoverageError(f"备份 parquet 读取失败: {path}: {error}") from error
    if size != info.st_size:
        raise BackupCoverageError(f"备份 parquet 在读取期间发生变化: {path}")
    return (info.st_dev, info.st_ino, size, digest.hexdigest())


def _validate_coverage_backup_schema(
    conn: Any,
    backup_path: Path,
    primary_key: tuple[str, ...],
) -> None:
    try:
        rows = conn.execute(
            "DESCRIBE SELECT * FROM read_parquet(?)", [str(backup_path)]
        ).fetchall()
    except Exception as error:  # noqa: BLE001 - classified below
        if type(error).__name__ == "ParserException":
            raise
        raise BackupCoverageError(
            f"备份 parquet 不可读或 schema 无法解析: {backup_path}: {error}"
        ) from error
    columns: dict[str, list[str]] = {}
    for row in rows:
        columns.setdefault(str(row[0]), []).append(str(row[1]).upper())
    for key in primary_key:
        types = columns.get(key)
        if types is None:
            raise BackupCoverageError(f"备份 parquet 缺少主键列 {key!r}: {backup_path}")
        if len(types) != 1:
            raise BackupCoverageError(f"备份 parquet 主键列重复 {key!r}: {backup_path}")
        allowed = _COVERAGE_KEY_TYPES.get(key)
        if allowed is not None and types[0] not in allowed:
            raise BackupCoverageError(
                f"备份 parquet 主键列 {key!r} 类型不匹配: {types[0]!r} "
                f"不在 {sorted(allowed)}: {backup_path}"
            )


def _coverage_query(
    conn: Any,
    sql: str,
    params: Sequence[Any],
    *,
    label: str,
) -> list[tuple[Any, ...]]:
    try:
        return [tuple(row) for row in conn.execute(sql, list(params)).fetchall()]
    except Exception as error:  # noqa: BLE001 - classified below
        if type(error).__name__ == "ParserException":
            raise
        raise BackupCoverageError(
            f"写前覆盖校验查询失败（{label}）: {error}"
        ) from error


def require_update_backup_coverage(
    conn: Any,
    *,
    table: str,
    update_sql: str,
    params: Sequence[Any] | None,
    primary_key: Sequence[str],
    backup_path: Path,
    backup_dir: Path,
    paths: DatabasePathSet,
) -> BackupUpdateCoverage:
    """Prove every target primary key of this UPDATE exists in this backup parquet.

    Must be called with the real write-transaction connection (inside the same
    lock/transaction as the UPDATE), the exact UPDATE SQL string and the exact
    parameter cohort.  The target key query is derived from that same SQL (CTE
    prefix + target/alias + FROM/JOIN + WHERE preserved verbatim; SET values are
    never injected), then checked against the exact per-table backup file:

    * target keys are counted and NULL keys fail closed;
    * ANTI JOIN read_parquet(?) USING (keycols) must find zero missing keys;
    * backup schema must expose the declared key columns with the expected types;
    * backup may contain extra rows or NULL keys, but every target key must be
      present (row-count equality is never accepted as proof);
    * the backup path must be the exact canonical '<backup_dir>/<table>.parquet'
      leaf under the shared trusted anchors, a non-link regular file, and its
      size/sha256 must stay identical across the check.

    Any missing/unreadable/empty artifact (when target rows exist), wrong
    schema, malformed/unsupported UPDATE, parameter mismatch, NULL target key,
    missing target key or mid-check file replacement raises
    BackupCoverageError (or DuckDB ParserException for malformed SQL)
    **before** the caller's UPDATE.  A zero-target UPDATE is a truthful no-op
    with target_row_count == 0.
    """
    if not isinstance(table, str) or table not in _UPDATE_BACKUP_TABLES:
        raise BackupCoverageError(
            f"拒绝表 {table!r}：写前主键覆盖只允许 {sorted(_UPDATE_BACKUP_TABLES)}"
        )
    _validate_backup_table(table)
    expected_keys = _UPDATE_BACKUP_TABLES[table]
    if isinstance(primary_key, (str, bytes, bytearray)) or not isinstance(
        primary_key, Sequence
    ):
        raise BackupCoverageError("primary_key 必须是列名序列")
    key_tuple = tuple(primary_key)
    if key_tuple != expected_keys:
        raise BackupCoverageError(
            f"表 {table} 的主键元组必须是 {expected_keys}，实际 {key_tuple}"
        )
    for column in key_tuple:
        if (
            not isinstance(column, str)
            or _COVERAGE_IDENTIFIER.fullmatch(column) is None
            or column not in _COVERAGE_KEY_TYPES
        ):
            raise BackupCoverageError(f"主键列不在安全白名单: {column!r}")
    if params is None:
        param_values: tuple[Any, ...] = ()
    elif isinstance(params, (str, bytes, bytearray)) or not isinstance(params, Sequence):
        raise BackupCoverageError("params 必须是参数序列（list/tuple）")
    else:
        param_values = tuple(params)
    if conn is None or not callable(getattr(conn, "execute", None)):
        raise BackupCoverageError("必须传入本次写事务的真实连接 conn")

    resolved_backup = _validate_coverage_artifact_path(
        backup_path,
        backup_dir,
        table=table,
        paths=paths,
    )
    identity_before = _coverage_file_identity(resolved_backup)
    target_select, select_params = _coverage_parse_bounded_update(
        update_sql,
        table=table,
        primary_key=key_tuple,
        params=param_values,
    )
    try:
        txn_row = conn.execute("SELECT current_transaction_id()").fetchone()
        txn_id = int(txn_row[0] or 0) if txn_row else 0
    except Exception as error:  # noqa: BLE001 - fail closed
        raise BackupCoverageError(
            f"无法证明连接处于真实事务内: {error}"
        ) from error
    if txn_id <= 0:
        raise BackupCoverageError(
            "写前覆盖校验必须在同一真实事务连接内执行（current_transaction_id()==0）"
        )

    _validate_coverage_backup_schema(conn, resolved_backup, key_tuple)
    null_predicate = " OR ".join(f"{column} IS NULL" for column in key_tuple)
    summary_sql = (
        f"SELECT COUNT(*), COUNT(*) FILTER (WHERE {null_predicate}) "
        f"FROM ({target_select}) AS __vd_cov_target"
    )
    summary = _coverage_query(
        conn, summary_sql, select_params, label="目标主键统计"
    )
    target_rows = int(summary[0][0] or 0) if summary else 0
    null_rows = int(summary[0][1] or 0) if summary else 0
    if null_rows > 0:
        raise BackupCoverageError(
            f"{table}: 目标主键含 NULL 行 {null_rows} 行（target={target_rows}）；"
            "主键 NULL 不可证明备份覆盖，拒绝写入"
        )

    backup_rows = int(
        _coverage_query(
            conn,
            "SELECT COUNT(*) FROM read_parquet(?)",
            [str(resolved_backup)],
            label="备份行数",
        )[0][0]
        or 0
    )
    using_columns = ", ".join(key_tuple)
    anti_sql = (
        f"SELECT COUNT(*) FROM ({target_select}) AS __vd_cov_target "
        f"ANTI JOIN read_parquet(?) AS __vd_cov_backup USING ({using_columns})"
    )
    missing_rows = int(
        _coverage_query(
            conn,
            anti_sql,
            [*select_params, str(resolved_backup)],
            label="目标主键反连接",
        )[0][0]
        or 0
    )
    identity_after = _coverage_file_identity(resolved_backup)
    if identity_after != identity_before:
        raise BackupCoverageError(
            f"备份 parquet 在校验期间被替换/修改: {resolved_backup}"
        )
    try:
        final_row = conn.execute("SELECT current_transaction_id()").fetchone()
        final_txn = int(final_row[0] or 0) if final_row else 0
    except Exception as error:  # noqa: BLE001 - fail closed
        raise BackupCoverageError(
            f"无法复核写事务身份: {error}"
        ) from error
    if final_txn != txn_id:
        raise BackupCoverageError(
            "写前覆盖校验期间事务身份变化（连接未处于显式事务或事务被提交/回滚）；拒绝写入"
        )
    if target_rows > 0 and backup_rows == 0:
        raise BackupCoverageError(
            f"{table}: 备份 parquet 为 0 行但目标 UPDATE 命中 {target_rows} 行: "
            f"{resolved_backup}"
        )
    if missing_rows > 0:
        raise BackupCoverageError(
            f"{table}: UPDATE 将触及 {target_rows} 行，其中 {missing_rows} 行主键"
            f"不在备份 parquet 中（备份 {backup_rows} 行）: {resolved_backup}"
        )
    return BackupUpdateCoverage(
        table=table,
        primary_key=key_tuple,
        target_row_count=target_rows,
        backup_row_count=backup_rows,
        backup_path=resolved_backup,
        backup_dir=Path(backup_dir),
        backup_size=identity_after[2],
        backup_sha256=identity_after[3],
    )
