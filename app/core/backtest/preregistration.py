"""规则预注册冻结证据（R2）：外部 JSON 文件 + 可重算哈希 + 候选规则列表。

设计（可复算约束，非"自称不可自证"）：
- ``rule_selection.evidence_ref`` 必须指向存在且可解析的冻结 JSON（仓库相对路径或绝对路径）；
- JSON 必须含 ``rule`` / ``rule_hash`` / ``selected_on`` / ``candidates``（≥2 个可比规则，含选中者）/
  ``freeze_hash`` / ``source_commit``；
- ``freeze_hash = sha256(canonical_json(文档去掉 freeze_hash))``，引擎重算必须与文件及定义一致；
- 每个 candidate 与选中规则的 ``rule_hash`` 由引擎重新 normalize + hash 计算，必须与文档及运行规则一致；
- ``selected_on <= train_end``（预注册必须在训练窗结束前；不是仅 <= test_start）；
- ``source_commit``：若为 git 提交 hash，引擎用 ``git show <commit>:<path>`` 比对冻结文件原始字节。
  文件内 ``source_commit`` 若为具体 hash 会自引用（commit hash 依赖文件字节），因此推荐**两段式**：
  冻结文件内先写占位 ``"uncommitted"`` 并提交；运行定义/``rule_selection`` 的 ``source_commit``
  再指向该提交 hash。验证器对“文件占位 + 定义 hash”的提交逐字节比对，通过则
  ``source_commit_verified=True`` 且不再标 ``RULE_SELECTION_UNCOMMITTED_EVIDENCE``。
  文件和定义都写 ``"uncommitted"`` 时内容校验可通过但明确未钉住 commit。
  提交仍不能证明提交者在测试窗之前作出选择（需外部只追加台账/时间戳）；历史的回溯冻结须如实披露。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from app.core.backtest.contracts import as_date
from app.core.backtest.rules import normalize_rule, rule_hash

REPO_ROOT = Path(__file__).resolve().parents[3]
FROZEN_SCHEMA_VERSION = 1
GIT_HASH_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_ALLOWED_SOURCE = "uncommitted"


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def compute_freeze_hash(document: Mapping[str, Any]) -> str:
    """文档内容哈希：排除 freeze_hash 字段后的 canonical JSON sha256。"""
    payload = {k: v for k, v in document.items() if k != "freeze_hash"}
    return _sha256(canonical_json_bytes(payload))


def build_freeze_document(
    *,
    variant_id: str,
    selected_on: dt.date | str,
    rule: Mapping[str, Any],
    candidates: list[Mapping[str, Any]],
    source_commit: str = "uncommitted",
    notes: str = "",
) -> dict[str, Any]:
    """构造待写入的冻结文档（调用方写文件；引擎只读验证）。"""
    sel = as_date(selected_on)
    if sel is None:
        raise ValueError("selected_on required")
    norm_rule = normalize_rule(rule)
    built_candidates: list[dict[str, Any]] = []
    for c in candidates:
        cid = str(c.get("variant_id") or "").strip()
        if not cid:
            raise ValueError("candidate.variant_id required")
        cr = normalize_rule(c["rule"])
        built_candidates.append({
            "variant_id": cid,
            "rule": cr,
            "rule_hash": rule_hash(cr),
            "role": "selected" if cid == variant_id else "comparable",
        })
    if not any(c["variant_id"] == variant_id for c in built_candidates):
        raise ValueError("selected candidate must be present in candidates list")
    doc: dict[str, Any] = {
        "schema_version": FROZEN_SCHEMA_VERSION,
        "variant_id": str(variant_id),
        "selected_on": sel.isoformat(),
        "rule_hash": rule_hash(norm_rule),
        "rule": norm_rule,
        "selected_candidate": str(variant_id),
        "candidates": built_candidates,
        "source_commit": str(source_commit),
        "notes": str(notes),
    }
    doc["freeze_hash"] = compute_freeze_hash(doc)
    return doc


def _resolve_evidence_path(evidence_ref: str) -> Path | None:
    ref = str(evidence_ref or "").strip()
    if not ref:
        return None
    p = Path(ref)
    if not p.is_absolute():
        p = REPO_ROOT / ref
    try:
        return p.resolve()
    except OSError:
        return None


def _verify_git_source(path: Path, source_commit: str, raw: bytes) -> tuple[bool, str]:
    """若 source_commit 为 git hash，验证冻结文件在该提交中的字节一致。"""
    try:
        # Decode bytes explicitly as UTF-8: git emits UTF-8 paths, while
        # ``text=True`` on Windows would decode with the locale code page and
        # corrupt non-ASCII repo paths (e.g. Chinese directory names) so that
        # relative_to() fails and evidence is wrongly marked unverifiable.
        root_proc = subprocess.run(
            ["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"],
            capture_output=True, timeout=10, check=False,
        )
        if root_proc.returncode != 0:
            return False, "not_in_git_repo"
        git_root = Path(root_proc.stdout.decode("utf-8", errors="replace").strip())
        rel = path.resolve().relative_to(git_root.resolve()).as_posix()
        show = subprocess.run(
            ["git", "-C", str(git_root), "show", f"{source_commit}:{rel}"],
            capture_output=True, timeout=15, check=False,
        )
        if show.returncode != 0:
            return False, "commit_or_path_not_found"
        if _sha256(show.stdout) != _sha256(raw):
            return False, "bytes_differ_from_commit"
        return True, "verified"
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, "git_check_failed"


def verify_rule_selection_evidence(
    rule_selection: Mapping[str, Any] | None,
    *,
    current_rule: Mapping[str, Any],
    walk_forward: Mapping[str, Any] | None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """独立验证 rule_selection 外部冻结证据；不抛错，返回可审计报告 + verified/reasons。"""
    reasons: list[str] = []
    report: dict[str, Any] = {
        "verified": False,
        "reasons": reasons,
        "evidence_ref": None,
        "resolved_path": None,
        "file_sha256": None,
        "declared_freeze_hash": None,
        "computed_freeze_hash": None,
        "declared_rule_hash": None,
        "recomputed_rule_hash": None,
        "selected_on": None,
        "selected_rule_hash_matches_current": False,
        "freeze_hash_verified": False,
        "rule_hash_verified": False,
        "candidates_verified": False,
        "selected_on_within_train": None,
        "source_commit": None,
        "source_commit_verified": False,
        "source_commit_check": None,
        "uncommitted_evidence": False,
        "candidates_n": 0,
        "schema_version": None,
    }
    if rule_selection is None:
        reasons.append("rule_selection_missing")
        return report
    rs = dict(rule_selection)
    current_hash = rule_hash(normalize_rule(current_rule))
    ref = str(rs.get("evidence_ref") or "").strip()
    report["evidence_ref"] = ref or None
    if not ref:
        reasons.append("evidence_ref_missing")
        return report
    path = _resolve_evidence_path(ref)
    if path is None or not path.is_file():
        reasons.append("evidence_file_missing")
        if path is not None:
            report["resolved_path"] = str(path)
        return report
    report["resolved_path"] = str(path)
    try:
        raw = path.read_bytes()
        file_obj = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        reasons.append("evidence_file_unparseable")
        return report
    if not isinstance(file_obj, dict):
        reasons.append("evidence_not_object")
        return report
    report["file_sha256"] = _sha256(raw)
    report["schema_version"] = file_obj.get("schema_version")
    if file_obj.get("schema_version") != FROZEN_SCHEMA_VERSION:
        reasons.append("schema_version_invalid")

    # 1) freeze_hash 重算（内容未被修改）
    computed_freeze = compute_freeze_hash(file_obj)
    declared_freeze = str(file_obj.get("freeze_hash") or "").strip()
    report["computed_freeze_hash"] = computed_freeze
    report["declared_freeze_hash"] = declared_freeze
    rs_freeze = str(rs.get("freeze_hash") or "").strip()
    if not declared_freeze:
        reasons.append("file_freeze_hash_missing")
    if declared_freeze != computed_freeze:
        reasons.append("freeze_hash_mismatch")
    if not rs_freeze:
        reasons.append("definition_freeze_hash_missing")
    elif rs_freeze != declared_freeze or rs_freeze != computed_freeze:
        reasons.append("definition_freeze_hash_mismatch")
    report["freeze_hash_verified"] = bool(declared_freeze and declared_freeze == computed_freeze and rs_freeze == computed_freeze)

    # 2) rule_hash 重算（内容规则 = 声明 = 当前运行规则）
    file_rule = file_obj.get("rule")
    declared_rule_hash = str(file_obj.get("rule_hash") or "").strip()
    report["declared_rule_hash"] = declared_rule_hash
    recomputed_rule_hash: str | None = None
    if isinstance(file_rule, Mapping):
        try:
            recomputed_rule_hash = rule_hash(normalize_rule(dict(file_rule)))
        except Exception:  # noqa: BLE001 - invalid rule content → unverified
            recomputed_rule_hash = None
    report["recomputed_rule_hash"] = recomputed_rule_hash
    rs_rule_hash = str(rs.get("rule_hash") or "").strip()
    file_rule_ok = bool(
        recomputed_rule_hash is not None
        and declared_rule_hash
        and declared_rule_hash == recomputed_rule_hash
        and rs_rule_hash
        and rs_rule_hash == declared_rule_hash
        and recomputed_rule_hash == current_hash
    )
    if not file_rule_ok:
        if not declared_rule_hash or not isinstance(file_rule, Mapping):
            reasons.append("file_rule_or_hash_missing")
        elif recomputed_rule_hash != declared_rule_hash:
            reasons.append("rule_hash_mismatch")
        elif rs_rule_hash != declared_rule_hash:
            reasons.append("definition_rule_hash_mismatch")
        elif recomputed_rule_hash != current_hash:
            reasons.append("current_rule_hash_mismatch")
    report["rule_hash_verified"] = file_rule_ok
    report["selected_rule_hash_matches_current"] = bool(rs_rule_hash == current_hash)

    # 3) candidates：>=2 个可比规则，每个 rule_hash 可重算，选中者与主规则一致
    cands = file_obj.get("candidates")
    cand_ok = isinstance(cands, list) and len(cands) >= 2
    cand_reason: str | None = None
    selected_cand = str(file_obj.get("selected_candidate") or "").strip()
    cand_detail: list[dict[str, Any]] = []
    if not cand_ok:
        cand_reason = "candidates_list_invalid"
    else:
        distinct_hashes: set[str] = set()
        found_selected = False
        for c in cands:
            if not isinstance(c, Mapping):
                cand_reason = "candidate_not_object"
                break
            cid = str(c.get("variant_id") or "").strip()
            crh = str(c.get("rule_hash") or "").strip()
            cr = c.get("rule")
            rech = rule_hash(normalize_rule(dict(cr))) if isinstance(cr, Mapping) else None
            cand_detail.append({"variant_id": cid, "rule_hash": crh, "recomputed_rule_hash": rech})
            if not cid or not crh or rech is None or rech != crh:
                cand_reason = "candidate_rule_hash_mismatch"
                break
            distinct_hashes.add(crh)
            if cid == selected_cand:
                found_selected = True
                if crh != declared_rule_hash or crh != current_hash:
                    cand_reason = "selected_candidate_rule_mismatch"
                    break
        if cand_reason is None:
            if not found_selected:
                cand_reason = "selected_candidate_missing"
            elif len(distinct_hashes) < 2:
                cand_reason = "no_comparable_alternative_candidate"
    if cand_reason:
        reasons.append(cand_reason)
    report["candidates_verified"] = bool(cand_ok and cand_reason is None)
    report["candidates_n"] = len(cands) if isinstance(cands, list) else 0
    report["candidate_details"] = cand_detail

    # 4) selected_on：文件/定义一致，且 <= train_end（预注册必须在训练窗结束前）
    file_sel_on = as_date(file_obj.get("selected_on"))
    rs_sel_on = as_date(rs.get("selected_on"))
    report["selected_on"] = file_sel_on.isoformat() if file_sel_on else None
    if file_sel_on is None:
        reasons.append("file_selected_on_missing")
    elif rs_sel_on is not None and rs_sel_on != file_sel_on:
        reasons.append("definition_selected_on_mismatch")
    if walk_forward is not None:
        train_end = as_date(walk_forward.get("train_end"))
        test_start = as_date(walk_forward.get("test_start"))
        if train_end is None:
            reasons.append("walk_forward_train_end_missing")
            report["selected_on_within_train"] = False
        elif file_sel_on is not None and file_sel_on > train_end:
            reasons.append("selected_on_after_train_end")
            report["selected_on_within_train"] = False
        else:
            report["selected_on_within_train"] = bool(file_sel_on is not None)
        if file_sel_on is not None and test_start is not None and file_sel_on > test_start:
            reasons.append("selected_on_after_test_start")

    # 5) source_commit：真实 git 提交比对；'uncommitted' 允许内容验证但显式标未钉住
    source_commit = str(file_obj.get("source_commit") or "").strip()
    rs_commit = str(rs.get("source_commit") or "").strip()
    report["source_commit"] = source_commit or None
    if not source_commit:
        reasons.append("source_commit_missing")
    elif source_commit == _ALLOWED_SOURCE:
        # Two-step committed evidence: the file carries the "uncommitted"
        # placeholder (avoiding the self-referential commit hash), and the
        # run definition pins the actual commit hash that contains these exact
        # placeholder bytes.  Verify the committed bytes against the file.
        if rs_commit and GIT_HASH_RE.match(rs_commit):
            ok, check = _verify_git_source(path, rs_commit, raw)
            report["file_source_commit"] = source_commit
            report["source_commit"] = rs_commit
            report["source_commit_check"] = check
            report["source_commit_verified"] = bool(ok)
            report["pinned_commit_placeholder"] = True
            if not ok:
                reasons.append("source_commit_unverifiable")
        elif rs_commit and rs_commit != _ALLOWED_SOURCE:
            reasons.append("definition_source_commit_invalid")
        else:
            report["uncommitted_evidence"] = True
            report["source_commit_check"] = "uncommitted_local_freeze"
    elif rs_commit and rs_commit != source_commit:
        reasons.append("definition_source_commit_mismatch")
    elif GIT_HASH_RE.match(source_commit):
        ok, check = _verify_git_source(path, source_commit, raw)
        report["source_commit_check"] = check
        report["source_commit_verified"] = bool(ok)
        if not ok:
            reasons.append("source_commit_unverifiable")
    else:
        report["source_commit_check"] = "invalid_commit_ref"
        reasons.append("source_commit_invalid")

    # selected_on must be explicit
    report["verified"] = bool(not reasons)
    return report
