"""One semantic registry drives every job-status aggregation consumer (report 211)."""

from __future__ import annotations

import pytest

from app.core import job_status

parametrize = pytest.mark.parametrize


def test_registered_status_policy_has_one_consistent_semantics() -> None:
    assert set(job_status.STATUS_POLICY) == {
        "rejected", "failed", "error", "partial", "success", "ok",
        "success_with_retries", "up_to_date", "skipped", "deferred",
    }
    for name, policy in job_status.STATUS_POLICY.items():
        assert job_status.status_policy(name) is policy
        assert job_status._STATUS_SEVERITY[name] == policy.rank
        assert job_status.is_success_equivalent(name) == policy.success_equivalent
        assert job_status.is_benign_terminal(name) == policy.benign_terminal
        assert (name in job_status._SUCCESS_EQUIVALENT) == policy.success_equivalent
        assert (name in job_status._BENIGN_TERMINAL_STATUSES) == policy.benign_terminal


@pytest.mark.parametrize("status", [None, "", "future_terminal", " FAILED "])
def test_only_unknown_not_normalized_case_is_conservatively_partial(status) -> None:
    policy = job_status.status_policy(status)
    if status == " FAILED ":
        assert policy is job_status.STATUS_POLICY["failed"]
    else:
        assert policy is job_status.STATUS_POLICY["partial"]
        assert not policy.success_equivalent
        assert not policy.benign_terminal

@parametrize("status", ["up_to_date", "skipped", "deferred"])
def test_benign_status_is_registered_and_never_degrades_round(status: str) -> None:
    assert job_status.aggregate_job_status({"domain": {"status": status}}) == "success"
    assert job_status.aggregate_job_status({
        "domain": {"status": status}, "prices": {"status": "partial"},
    }) == "partial"


def test_unknown_round_remains_partial_and_rejected_still_wins() -> None:
    assert job_status.aggregate_job_status({"future": {"status": "new_terminal"}}) == "partial"
    merged = job_status.merge_step_status(
        {"status": "success_with_retries"}, {"status": "rejected"},
    )
    assert merged["status"] == "rejected"


def test_extra_fields_cannot_override_derived_terminal_or_reason() -> None:
    merged = job_status.merge_step_status(
        {"status": "rejected", "reason": "publish_gate"},
        status="success", reason="fake_green", sub_steps=[], compatible_field=42,
    )
    assert merged["status"] == "rejected"
    assert merged["reason"] == "publish_gate"
    assert len(merged["sub_steps"]) == 1
    assert merged["compatible_field"] == 42


def test_merge_unknown_status_is_partial_even_before_normalization() -> None:
    merged = job_status.merge_step_status(
        {"status": "future_green", "reason": "not_understood"},
        status="success",
    )
    assert merged["status"] == "partial"
    assert merged["reason"] == "not_understood"
    assert merged["sub_steps"][0]["status"] == "future_green"
