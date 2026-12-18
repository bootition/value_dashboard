"""Verify the true-prospective 2027 forward pre-registration.

Checks (all recomputable, no outcome data required):
- protocol/definition hashes & normalized config hash;
- primary rule/thresholds/execution/market/benchmark/rule_selection unchanged
  from the frozen primary definition;
- frozen rule-selection evidence verifier passes (freeze/rule/candidate/source commit);
- single primary formation 2027-05-06 is strictly AFTER registered_at, and
  walk_forward test_start/test_end cover the forward evaluation window;
- pre-specified hypothesis/metrics/decision rules/anti-cherry-picking fields exist;
- when ``require_git_commit``: files are tracked & identical to HEAD and their
  git commit timestamp is before formation/test_start (timestamped registration).

Exit code 0 = all applicable checks pass; 1 = any fail.  No DB/data access.
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.backtest.contracts import stable_hash  # noqa: E402
from app.core.backtest.engine import normalize_definition  # noqa: E402
from app.core.backtest.preregistration import verify_rule_selection_evidence  # noqa: E402

DEF_REL = "app/resources/backtest/preregistered_forward_2027_quality_compounder_rule_frozen.json"
PROTOCOL_REL = "app/resources/backtest/preregistration_forward_2027.json"
PRIMARY_REL = (
    "app/resources/backtest/exploratory_quality_compounder_stock_walkforward_2022_2024_"
    "exec_bridge_exitdefer_entrysusp_dedup_suspbridge_exitdefer500_settlethroughdelisting.json"
)
TARGET_FORMATION = "2027-05-06"
REQUIRED_TEST_END = "2028-06-30"
POSITIVE_REQUIRES = ["lift_median > 1", "density_A_median > density_B_median", "median_return_A_median > median_return_B_median"]
REQUIRED_METRICS = [
    "lift_median", "density_A_median", "density_B_median",
    "median_return_A_median", "median_return_B_median",
]


def _norm_lf(raw: bytes) -> bytes:
    """Line-ending-normalized bytes so CRLF worktrees and LF clones hash identically."""
    return raw.replace(b"\r\n", b"\n")


def _sha(raw: bytes) -> str:
    return hashlib.sha256(_norm_lf(raw)).hexdigest()


def _parse_dt(value: Any) -> dt.datetime | None:
    if value is None:
        return None
    try:
        s = str(value).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        out = dt.datetime.fromisoformat(s)
        if out.tzinfo is None:
            out = out.replace(tzinfo=dt.UTC)
        return out
    except ValueError:
        return None


def _git(root: Path, args: list[str]) -> tuple[int, bytes]:
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=15, check=False)
    return proc.returncode, proc.stdout


def _git_file_check(root: Path, rel: str, raw: bytes) -> dict[str, Any]:
    """Check tracked/identical/unmodified + commit timestamp; never raises."""
    out: dict[str, Any] = {"rel": rel, "tracked_in_head": False, "bytes_match_head": False,
                           "worktree_clean": False, "commit_time": None, "reasons": []}
    try:
        rc, show = _git(root, ["show", f"HEAD:{rel}"])
        if rc != 0:
            out["reasons"].append("not_in_HEAD")
            return out
        out["tracked_in_head"] = True
        out["bytes_match_head"] = _norm_lf(show) == _norm_lf(raw)
        out["hash_basis"] = "sha256 of LF-normalized bytes (CRLF/LF portable)"
        if not out["bytes_match_head"]:
            out["reasons"].append("bytes_differ_from_HEAD")
        rc2, st = _git(root, ["status", "--porcelain", "--", rel])
        if rc2 == 0 and not st.decode("utf-8", errors="replace").strip():
            out["worktree_clean"] = True
        else:
            out["reasons"].append("worktree_dirty")
        rc3, log = _git(root, ["log", "-1", "--format=%cI", "--", rel])
        if rc3 == 0:
            out["commit_time"] = log.decode("utf-8", errors="replace").strip() or None
        if not out["commit_time"]:
            out["reasons"].append("commit_time_missing")
    except (OSError, subprocess.SubprocessError) as exc:
        out["reasons"].append(f"git_error:{type(exc).__name__}")
    return out


def validate_forward_preregistration(
    *, root: Path = ROOT, require_git_commit: bool = False,
    definition: dict[str, Any] | None = None,
    protocol: dict[str, Any] | None = None,
    primary: dict[str, Any] | None = None,
    definition_raw: bytes | None = None,
    protocol_raw: bytes | None = None,
) -> dict[str, Any]:
    """Pure validation (except optional git); returns report with ok/reasons/checks."""
    root = Path(root)
    reasons: list[str] = []
    checks: dict[str, Any] = {}
    def_path = root / DEF_REL
    pr_path = root / PROTOCOL_REL
    pri_path = root / PRIMARY_REL
    if definition is None:
        if not def_path.is_file():
            return {"ok": False, "reasons": ["definition_missing"], "checks": {}}
        definition_raw = definition_raw or def_path.read_bytes()
        definition = json.loads(definition_raw.decode("utf-8"))
    if protocol is None:
        if not pr_path.is_file():
            return {"ok": False, "reasons": ["protocol_missing"], "checks": {}}
        protocol_raw = protocol_raw or pr_path.read_bytes()
        protocol = json.loads(protocol_raw.decode("utf-8"))
    if primary is None:
        if not pri_path.is_file():
            return {"ok": False, "reasons": ["primary_missing"], "checks": {}}
        primary = json.loads(pri_path.read_text(encoding="utf-8"))
    definition_raw = definition_raw or json.dumps(definition, ensure_ascii=False, indent=2).encode("utf-8")
    protocol_raw = protocol_raw or json.dumps(protocol, ensure_ascii=False, indent=2).encode("utf-8")
    try:
        norm = normalize_definition(definition)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reasons": [f"definition_normalize_failed:{type(exc).__name__}:{exc}"], "checks": {}}
    npri = normalize_definition(primary)

    # 1) hashes
    checks["definition_sha256"] = _sha(definition_raw)
    checks["definition_config_hash"] = stable_hash(norm)
    if protocol.get("definition_sha256") != checks["definition_sha256"]:
        reasons.append("definition_sha256_mismatch")
    if protocol.get("definition_config_hash") != checks["definition_config_hash"]:
        reasons.append("definition_config_hash_mismatch")

    # 2) same frozen rule/thresholds/execution etc as primary
    for key in ("mode", "rule", "thresholds", "execution", "market", "benchmark_id",
                "good_outcome", "rule_selection", "rule_selected_on"):
        same = copy.deepcopy(norm.get(key)) == copy.deepcopy(npri.get(key))
        checks[f"same_as_primary:{key}"] = same
        if not same:
            reasons.append(f"primary_mismatch:{key}")

    # 3) frozen rule-selection evidence verifier (no data needed)
    rv = verify_rule_selection_evidence(
        norm.get("rule_selection"), current_rule=norm.get("rule"), walk_forward=norm.get("walk_forward")
    )
    checks["rule_selection_evidence_verified"] = bool(rv.get("verified"))
    checks["rule_selection_evidence_reasons"] = rv.get("reasons")
    if not rv.get("verified"):
        reasons.append("rule_selection_evidence_not_verified")

    # 4) formation + walk-forward forward window
    formation = norm.get("formation") or {}
    dates = [str(d) for d in (formation.get("dates") or [])]
    checks["formation_dates"] = dates
    if dates != [TARGET_FORMATION]:
        reasons.append("formation_dates_not_exact_primary_cohort")
    wf = norm.get("walk_forward") or {}
    checks["test_start"] = wf.get("test_start")
    checks["test_end"] = wf.get("test_end")
    checks["train_end"] = wf.get("train_end")
    if str(wf.get("test_start") or "") != "2027-01-01":
        reasons.append("test_start_not_forward_2027")
    if str(wf.get("test_end") or "") < REQUIRED_TEST_END:
        reasons.append("test_end_too_early_for_forward_exit_horizon")
    if str(wf.get("train_end") or "") != "2021-12-31":
        reasons.append("train_end_changed")

    # 5) registration time strictly before first outcome/cohort
    reg = _parse_dt(protocol.get("registered_at"))
    checks["registered_at"] = protocol.get("registered_at")
    checks["registered_at_parsed"] = reg.isoformat() if reg else None
    formation_dt = _parse_dt(f"{TARGET_FORMATION}T15:00:00+08:00")
    if reg is None:
        reasons.append("registered_at_missing_or_invalid")
    elif formation_dt is None or reg >= formation_dt:
        reasons.append("registration_not_before_formation")
    fwd = (norm.get("research") or {}).get("forward_preregistration") or {}
    checks["definition_registered_at"] = fwd.get("registered_at")
    if str(fwd.get("registered_at") or "") != str(protocol.get("registered_at") or ""):
        reasons.append("definition_protocol_registered_at_mismatch")
    if fwd.get("registration_id") != protocol.get("registration_id"):
        reasons.append("registration_id_mismatch")
    for flag in ("prospective", "registration_before_first_cohort"):
        if fwd.get(flag) is not True or protocol.get(flag) is not True:
            reasons.append(f"flag_not_true:{flag}")
    if protocol.get("registration_status") != "pre_registered_before_first_outcome":
        reasons.append("registration_status_invalid")
    if protocol.get("primary_cohort", {}).get("formation_date") != TARGET_FORMATION:
        reasons.append("protocol_primary_cohort_mismatch")
    if str(protocol.get("primary_cohort", {}).get("test_end") or "") < REQUIRED_TEST_END:
        reasons.append("protocol_primary_test_end_too_early")

    # 6) pre-specified hypotheses / metrics / decision / anti-cherry-pick / nonclaims
    hyps = protocol.get("hypotheses_preregistered") or []
    checks["hypotheses_n"] = len(hyps)
    if not any(str(h.get("id")) == "H1_forward_quality_compounder_2027" for h in hyps if isinstance(h, dict)):
        reasons.append("primary_hypothesis_missing")
    metrics = protocol.get("metrics_pre_specified") or []
    checks["metrics_missing"] = [
        m for m in REQUIRED_METRICS if not any(m in str(x) for x in metrics)
    ]
    if checks["metrics_missing"]:
        reasons.append("pre_specified_metrics_incomplete")
    dr = protocol.get("decision_rules") or {}
    pos = dr.get("positive_requires_all") or []
    checks["positive_requires_all"] = pos
    if pos != POSITIVE_REQUIRES:
        reasons.append("decision_rules_positive_requires_changed")
    for field in ("data_gate_separate", "negative_if_any_missing", "single_primary_cohort"):
        if not str(dr.get(field) or "").strip():
            reasons.append(f"decision_rule_missing:{field}")
    for field in ("no_cherry_picking", "amendments"):
        if not str(protocol.get(field) or "").strip():
            reasons.append(f"protocol_field_missing:{field}")
    nonclaims = " ".join(str(x) for x in (protocol.get("non_claims") or [])).lower()
    checks["non_claims_has_no_outcomes_yet"] = "no outcomes yet" in nonclaims
    if not checks["non_claims_has_no_outcomes_yet"]:
        reasons.append("non_claims_missing_no_outcomes_yet")
    req = " ".join(str(x) for x in (protocol.get("required_data") or []))
    if "2028-06-30" not in req:
        reasons.append("required_data_missing_test_end_window")

    # 7) optional git timestamp / tracked-file checks
    if require_git_commit:
        gd = _git_file_check(root, DEF_REL, definition_raw)
        gp = _git_file_check(root, PROTOCOL_REL, protocol_raw)
        checks["git_definition"] = gd
        checks["git_protocol"] = gp
        for name, g in (("definition", gd), ("protocol", gp)):
            for r in g["reasons"]:
                reasons.append(f"git_{name}:{r}")
            ct = _parse_dt(g.get("commit_time"))
            if ct is None:
                reasons.append(f"git_{name}:commit_time_unparseable")
            elif formation_dt is not None and ct >= formation_dt:
                reasons.append(f"git_{name}:commit_not_before_formation")
    checks["registered_commit(git)"] = (
        checks.get("git_protocol", {}).get("commit_time") if require_git_commit else None
    )
    checks["require_git_commit"] = require_git_commit
    # design note / nonclaims presence in definition research
    note = str(fwd.get("note") or "").lower()
    checks["definition_note_has_no_result_claim"] = ("protocol" in note and ("not a result" in note or "not a result/alpha claim" in note))
    if not checks["definition_note_has_no_result_claim"]:
        reasons.append("definition_note_missing_no_result_caveat")
    return {"ok": not reasons, "reasons": reasons, "checks": checks}


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify true-prospective 2027 forward pre-registration")
    ap.add_argument("--root", default=str(ROOT))
    ap.add_argument("--require-git-commit", action="store_true", help="require tracked/HEAD-identical files and commit timestamps before formation")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    report = validate_forward_preregistration(root=Path(args.root), require_git_commit=args.require_git_commit)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
