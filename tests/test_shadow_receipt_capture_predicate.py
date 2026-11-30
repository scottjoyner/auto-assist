"""Narrow offline contract tests for the System-One capture acceptance predicate.

Pure, in-memory synthetic fixtures only: no network, services, databases,
real identities, tokens or credentials. The helper under test is
``validate_capture`` in ``scripts/validate-system-one-shadow-receipt.py``.
"""

from __future__ import annotations

import copy
import importlib.util
from pathlib import Path

import pytest

from assistx.system_one_receipt import bind_shadow_receipt, sha256_json

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "validate-system-one-shadow-receipt.py"
_spec = importlib.util.spec_from_file_location("shadow_receipt_capture", _SCRIPT)
capture = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(capture)

_POLICY_CONTRACT = "assistx-agent-policy-v1"
_ARTIFACT = "a" * 64


def _synthetic_questions() -> list[dict]:
    return [
        {
            "name": "route",
            "type": "choice",
            "options": ["chat", "act"],
            "probabilities": [0.9, 0.1],
            "choice": "chat",
            "confidence": 0.9,
            "noul": None,
            "score": None,
        }
    ]


def _synthetic_receipt(*, with_artifact: bool = True) -> dict:
    questions = _synthetic_questions()
    provider = {
        "provider_id": "synthetic-provider",
        "provider_version": _POLICY_CONTRACT,
        "model_id": "synthetic-model",
        "model_version": "synthetic-v1",
    }
    if with_artifact:
        provider["model_artifact_sha256"] = _ARTIFACT
    return {
        "schema": "system-one-decision-receipt-v1",
        "input_sha256": "1" * 64,
        "question_schema_sha256": "2" * 64,
        "candidate_set_sha256": "3" * 64,
        "response_sha256": sha256_json(questions),
        "provider": provider,
        "latency_ms": 1.0,
        "questions": questions,
        "resolver_result": "chat",
        "evidence_only": True,
        "authority": {
            "dispatch_allowed": False,
            "approval_granted": False,
            "claim_acquired": False,
            "mutation_allowed": False,
            "routing_authority_changed": False,
        },
    }


def _response(*, receipt=None, contract=_POLICY_CONTRACT) -> dict:
    return {
        "contract": contract,
        "decision_receipt": _synthetic_receipt() if receipt is None else receipt,
    }


def _check(**kwargs):
    return capture.validate_capture(
        {"state": {"utterance": "synthetic"}},
        _response(),
        **kwargs,
    )


def test_accepts_synthetic_capture_and_binds_request_and_receipt_digests():
    request = {"state": {"utterance": "synthetic"}}
    response = _response()
    result = capture.validate_capture(
        request,
        response,
        expected_provider_id="synthetic-provider",
        expected_model_id="synthetic-model",
        expected_model_artifact_sha256=_ARTIFACT,
        require_model_artifact=True,
    )
    assert result["schema"] == "assistx-system-one-shadow-receipt-acceptance-v1"
    assert result["status"] == "pass"
    assert result["request_sha256"] == sha256_json(request)
    # The acceptance digest covers the validated/normalized receipt (Pydantic
    # defaults such as provider.runtime are materialized), not the raw payload.
    normalized = bind_shadow_receipt(
        request_payload=request,
        receipt_value=response["decision_receipt"],
    )
    assert result["decision_receipt_sha256"] == normalized["decision_receipt_sha256"]
    assert result["evidence_only"] is True
    assert result["authoritative_behavior_changed"] is False
    assert set(result["authority"]) == {
        "dispatch_allowed",
        "approval_granted",
        "claim_acquired",
        "mutation_allowed",
        "routing_authority_changed",
    }
    assert all(value is False for value in result["authority"].values())
    assert result["provider"]["model_id"] == "synthetic-model"


def test_rejects_unexpected_policy_contract():
    with pytest.raises(ValueError, match="unexpected policy response contract"):
        capture.validate_capture({}, _response(contract="some-other-contract"))


def test_rejects_non_object_decision_receipt():
    response = _response(receipt="not-an-object")
    with pytest.raises(ValueError, match="decision_receipt must be a JSON object"):
        capture.validate_capture({}, response)


def test_requires_model_artifact_for_fleet_acceptance():
    response = _response(receipt=_synthetic_receipt(with_artifact=False))
    with pytest.raises(ValueError, match="model_artifact_sha256 is required"):
        capture.validate_capture({}, response, require_model_artifact=True)


def test_omitted_artifact_is_accepted_when_not_required():
    response = _response(receipt=_synthetic_receipt(with_artifact=False))
    result = capture.validate_capture({}, response)
    assert result["status"] == "pass"
    assert result["provider"].get("model_artifact_sha256") is None


def test_rejects_model_id_mismatch():
    with pytest.raises(ValueError, match="model_id does not match expected identity"):
        _check(expected_model_id="another-model")


def test_rejects_model_artifact_mismatch():
    with pytest.raises(ValueError, match="model_artifact_sha256 does not match"):
        _check(expected_model_artifact_sha256="b" * 64)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("evidence_only", False, "receipt binding must remain evidence-only"),
        ("authoritative_behavior_changed", True, "receipt binding cannot change authoritative behavior"),
    ],
)
def test_binding_must_remain_evidence_only(monkeypatch, field, value, message):
    binding = bind_shadow_receipt(
        request_payload={"state": {"utterance": "synthetic"}},
        receipt_value=_synthetic_receipt(),
    )
    binding[field] = value
    monkeypatch.setattr(capture, "bind_shadow_receipt", lambda **_: binding)
    with pytest.raises(ValueError, match=message):
        _check()


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda a: a.update({"unexpected_authority": False}), "unexpected receipt authority field set"),
        (lambda a: a.update({"mutation_allowed": True}), "receipt authority must remain literal false"),
    ],
)
def test_binding_authority_must_stay_exactly_false(monkeypatch, mutate, message):
    binding = bind_shadow_receipt(
        request_payload={"state": {"utterance": "synthetic"}},
        receipt_value=_synthetic_receipt(),
    )
    authority = copy.deepcopy(binding["authority"])
    mutate(authority)
    binding["authority"] = authority
    monkeypatch.setattr(capture, "bind_shadow_receipt", lambda **_: binding)
    with pytest.raises(ValueError, match=message):
        _check()
