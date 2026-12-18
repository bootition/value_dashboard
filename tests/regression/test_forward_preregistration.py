"""True-prospective 2027 forward pre-registration: positive + negative guards.

The verifier must accept the registered protocol (no outcomes yet; protocol only)
and must reject mutation of registration time, rule, window, hashes, hypothesis,
pre-specified metrics/decision rules or non-claim caveats. Git commit/timestamp
checks are exercised by running scripts/verify_forward_preregistration.py
--require-git-commit after committing.
"""
from __future__ import annotations

import copy
import json

import pytest

from scripts.verify_forward_preregistration import (
    DEF_REL,
    PRIMARY_REL,
    PROTOCOL_REL,
    ROOT,
    validate_forward_preregistration,
)


def _load():
    definition = json.loads((ROOT / DEF_REL).read_text(encoding="utf-8"))
    protocol = json.loads((ROOT / PROTOCOL_REL).read_text(encoding="utf-8"))
    primary = json.loads((ROOT / PRIMARY_REL).read_text(encoding="utf-8"))
    return definition, protocol, primary


def test_forward_preregistration_valid_protocol_and_frozen_rule():
    definition, protocol, primary = _load()
    report = validate_forward_preregistration(
        definition=definition, protocol=protocol, primary=primary, require_git_commit=False,
        definition_raw=(ROOT / DEF_REL).read_bytes(), protocol_raw=(ROOT / PROTOCOL_REL).read_bytes(),
    )
    assert report["ok"] is True, report["reasons"]
    c = report["checks"]
    assert c["definition_sha256"] == protocol["definition_sha256"]
    assert c["definition_config_hash"] == protocol["definition_config_hash"]
    assert c["rule_selection_evidence_verified"] is True
    for key in ("mode", "rule", "thresholds", "execution", "market", "benchmark_id",
                "good_outcome", "rule_selection", "rule_selected_on"):
        assert c[f"same_as_primary:{key}"] is True, key
    assert c["formation_dates"] == ["2027-05-06"]
    assert c["test_start"] == "2027-01-01" and c["test_end"] == "2028-06-30"
    assert c["registered_at"] == "2026-12-18T18:41:00+08:00"
    assert c["hypotheses_n"] == 1 and c["metrics_missing"] == []
    assert c["positive_requires_all"] == [
        "lift_median > 1", "density_A_median > density_B_median", "median_return_A_median > median_return_B_median",
    ]
    assert c["non_claims_has_no_outcomes_yet"] is True
    assert c["definition_note_has_no_result_claim"] is True
    assert c["require_git_commit"] is False


@pytest.mark.parametrize(
    "mutator,expected_reason",
    [
        (lambda d, p, pri: p.update({"registered_at": "2027-05-06T15:00:00+08:00"}),
         "registration_not_before_formation"),
        (lambda d, p, pri: d["rule"]["conditions"][0].update({"value": 0.20}),
         "primary_mismatch:rule"),
        (lambda d, p, pri: d["walk_forward"].update({"test_end": "2028-01-01"}),
         "test_end_too_early_for_forward_exit_horizon"),
        (lambda d, p, pri: p.update({"definition_sha256": "0" * 64}),
         "definition_sha256_mismatch"),
        (lambda d, p, pri: p["decision_rules"].update({"positive_requires_all": ["lift_median > 1"]}),
         "decision_rules_positive_requires_changed"),
        (lambda d, p, pri: p.update({"hypotheses_preregistered": []}),
         "primary_hypothesis_missing"),
        (lambda d, p, pri: p.update({"non_claims": []}),
         "non_claims_missing_no_outcomes_yet"),
        (lambda d, p, pri: p.update({"required_data": ["prices through test_end"]}),
         "required_data_missing_test_end_window"),
        (lambda d, p, pri: p.update({"metrics_pre_specified": ["lift_median"]}),
         "pre_specified_metrics_incomplete"),
        (lambda d, p, pri: d["research"]["forward_preregistration"].update({"prospective": False}),
         "flag_not_true:prospective"),
    ],
)
def test_forward_preregistration_rejects_mutations(mutator, expected_reason):
    definition, protocol, primary = _load()
    definition = copy.deepcopy(definition)
    protocol = copy.deepcopy(protocol)
    primary = copy.deepcopy(primary)
    mutator(definition, protocol, primary)
    report = validate_forward_preregistration(
        definition=definition, protocol=protocol, primary=primary, require_git_commit=False
    )
    assert report["ok"] is False
    assert expected_reason in report["reasons"], report["reasons"]
