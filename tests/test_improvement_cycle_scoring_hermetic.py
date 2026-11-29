"""Hermetic coverage for improvement-cycle completion scoring.

Malformed evidence must fail closed: coercing it with ``int()`` could turn a
fractional returncode into a passing zero or crash scoring on a non-finite
value. These tests use only local, signed dictionaries -- no Neo4j, no
subprocesses, and no network.
"""

import hashlib
import json

import pytest

from assistx.improvement_cycle import build_execution_contract, evaluate_completion
from assistx.improvement_runtime import sign_executor_evidence

COMMAND = ["pytest", "-q", "tests/test_example.py"]


def _task():
    contract = build_execution_contract(
        repository="auto-assist",
        objective="Add one focused regression test",
        allowed_paths=["tests/test_example.py"],
        verification_commands=[COMMAND],
    )
    return {
        "id": "task-scoring",
        "title": "Bounded test improvement",
        "kind": "bounded_code_change",
        "payload_json": json.dumps({"execution_contract": contract}),
    }


def _signed_envelope(**overrides):
    patch = "diff --git a/tests/test_example.py b/tests/test_example.py\n"
    evidence = {
        "evidence_source": "executor",
        "executor_id": "small-agent",
        "worktree_clean_before": True,
        "isolated_worktree": True,
        "scope_validated": True,
        "changed_files": ["tests/test_example.py"],
        "diff_lines": 20,
        "tools_used": [
            "inspect_file",
            "apply_patch",
            "run_verification",
            "inspect_diff",
        ],
        "verification": [{"command": COMMAND, "returncode": 0}],
        "summary": "Added the bounded regression test.",
        "patch": patch,
        "patch_sha256": hashlib.sha256(patch.encode()).hexdigest(),
    }
    evidence.update(overrides)
    return sign_executor_evidence(evidence, key_id="node-v1", secret="node-secret")


def _evaluate(envelope):
    return evaluate_completion(
        _task(),
        requested_status="DONE",
        result={"completion_envelope": envelope},
        verify_keys={"node-v1": "node-secret"},
    )


@pytest.mark.parametrize(
    "bad",
    [
        True,
        False,
        "20",
        20.5,
        float("nan"),
        float("inf"),
        -float("inf"),
        [],
        {},
    ],
)
def test_unusable_diff_lines_fails_closed(bad):
    result = _evaluate(_signed_envelope(diff_lines=bad))

    assert result["accepted"] is False
    assert result["effective_status"] == "FAILED"
    assert "invalid_diff_lines" in result["reasons"]


@pytest.mark.parametrize(
    "bad",
    [
        True,
        False,
        0.5,
        "0",
        float("nan"),
        float("inf"),
        -float("inf"),
        None,
        [],
    ],
)
def test_unusable_verification_returncode_fails_closed(bad):
    envelope = _signed_envelope(
        verification=[{"command": COMMAND, "returncode": bad}]
    )

    result = _evaluate(envelope)

    assert result["accepted"] is False
    assert result["effective_status"] == "FAILED"
    assert "verification_failed:pytest -q tests/test_example.py" in result["reasons"]


def test_integral_float_evidence_is_still_accepted():
    result = _evaluate(
        _signed_envelope(
            diff_lines=20.0,
            verification=[{"command": COMMAND, "returncode": 0.0}],
        )
    )

    assert result["accepted"] is True
    assert result["reasons"] == []
