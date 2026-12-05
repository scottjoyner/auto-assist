import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from assistx.inference_attempt_ledger import DurableAttemptLedger
from assistx.inference_bound_broker import build_bound_attempt_broker
from test_inference_attempt_recovery import recoverable  # noqa: F401
from test_inference_attempt_witness import anchored  # noqa: F401
from test_inference_dispatch_fence import lab  # noqa: F401

RESERVE = "synthetic-reserve-credential-for-tests"
CONSUME = "synthetic-consume-credential-for-tests"


def setup(recoverable, change=None):
    ledger, token, grant, binding, witness, _ = recoverable
    calls = []
    state = dict(active=True, task_id=grant.task_id, claim_id=grant.claim_id,
                 agent_id=grant.agent_id, owner_issuer=grant.owner_issuer,
                 owner_subject=grant.owner_subject, projection_generation=grant.projection_generation,
                 lease_expires_at_ts=grant.expires_at_ms, projection_expires_at_ts=grant.expires_at_ms)

    def read(task_id):
        calls.append(task_id)
        result = dict(state)
        if change:
            change(result, len(calls))
        return result

    app = FastAPI()
    app.include_router(build_bound_attempt_broker(ledger, read, reserve_token=RESERVE,
                                                  consume_token=CONSUME))
    body = dict(executor_token=token, request_id="r1", model="local/model",
                input_tokens=10, output_tokens=10, dispatch=asdict(binding))
    return TestClient(app), body, calls


def send(client, body, operation="reserve", credential=None):
    if credential is None:
        credential = RESERVE if operation == "reserve" else CONSUME
    return client.post("/api/executor/attempts/v2/" + operation, json=body,
                       headers={"Authorization": "Bearer " + credential})


def state(recoverable):
    ledger, _, _, _, witness, _ = recoverable
    with sqlite3.connect(ledger.path) as conn:
        return (conn.execute("SELECT spent FROM grants").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM dispatch_fences WHERE consumed_at_ms IS NOT NULL").fetchone()[0],
                witness.generation)


def test_bound_receipts_and_replay(recoverable):
    client, body, calls = setup(recoverable)
    r = send(client, body)
    assert r.status_code == 200
    assert r.json() == dict(request_id="r1", attempt=1, status="reserved", dispatch_authorized=False,
                           binding_sha256=recoverable[3].digest)
    r = send(client, body, "consume")
    assert r.status_code == 200 and r.json()["status"] == "consumed"
    assert r.json()["dispatch_authorized"] is False
    assert r.json()["binding_sha256"] == recoverable[3].digest
    assert send(client, body, "consume").status_code == 409
    assert state(recoverable) == (1, 1, 2)
    assert calls[:4] == ["task"]*4


def test_role_credentials_are_not_interchangeable(recoverable):
    client, body, calls = setup(recoverable)
    assert send(client, body, credential=CONSUME).status_code == 401
    assert send(client, body, "consume", RESERVE).status_code == 401
    assert not calls and state(recoverable) == (0, 0, 0)


@pytest.mark.parametrize("field,value", [("runtime_id", "other"), ("provider_model", "other"),
    ("payload_sha256", "b"*64), ("artifact_sha256", "c"*64), ("route", "responses")])
def test_binding_substitution_denied(recoverable, field, value):
    client, body, _ = setup(recoverable)
    assert send(client, body).status_code == 200
    changed = {**body, "dispatch": {**body["dispatch"], field: value}}
    assert send(client, changed, "consume").status_code == 409
    assert state(recoverable) == (1, 0, 1)
    assert send(client, body, "consume").status_code == 200


def test_concurrent_consumers_exactly_one(recoverable):
    client, body, _ = setup(recoverable)
    assert send(client, body).status_code == 200
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lambda _: send(client, body, "consume").status_code, range(12)))
    assert results.count(200) == 1 and results.count(409) == 11
    assert state(recoverable) == (1, 1, 2)


def test_revocation_after_consumption_retains_spend(recoverable):
    def revoke(row, count):
        if count >= 4:
            row["active"] = False
    client, body, _ = setup(recoverable, revoke)
    assert send(client, body).status_code == 200
    assert send(client, body, "consume").status_code == 409
    assert state(recoverable) == (1, 1, 2)


def test_witness_uncertainty_is_hold_not_refusal(recoverable):
    client, body, _ = setup(recoverable)
    recoverable[4].mode = "lost"
    r = send(client, body)
    assert r.status_code == 503 and r.json() == {"detail": "attempt_authority_unavailable"}
    assert state(recoverable) == (0, 0, 1)
    recoverable[4].mode = None
    assert send(client, body).status_code == 503


def test_legacy_ledger_and_shared_credentials_rejected(recoverable):
    ledger = recoverable[0]
    bare = DurableAttemptLedger(ledger.path, ledger.authority_id, ledger.verifier)
    with pytest.raises(ValueError, match="recoverable_witnessed_ledger_required"):
        build_bound_attempt_broker(bare, lambda _: {}, reserve_token=RESERVE, consume_token=CONSUME)
    with pytest.raises(ValueError, match="separate_broker_credentials_required"):
        build_bound_attempt_broker(ledger, lambda _: {}, reserve_token=RESERVE, consume_token=RESERVE)


def test_missing_binding_redacts_executor_token(recoverable):
    client, body, calls = setup(recoverable)
    del body["dispatch"]
    response = send(client, body)
    assert response.status_code == 422 and body["executor_token"] not in response.text
    assert not calls and state(recoverable) == (0, 0, 0)


def test_sqlite_failure_during_consumption_is_hold(recoverable, monkeypatch):
    ledger = recoverable[0]
    client, body, _ = setup(recoverable)
    assert send(client, body).status_code == 200

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("synthetic storage failure")

    monkeypatch.setattr(ledger, "_transaction", unavailable)
    assert send(client, body, "consume").status_code == 503
    assert state(recoverable) == (1, 0, 1)


@pytest.mark.parametrize("marker", ["signed_scope", "legacy_task_kind", "legacy_wire"])
def test_mobile_claim_never_spends_generic_witnessed_budget(recoverable, lab, marker):
    ledger, _, grant, binding, witness, capsules = recoverable
    _, signer, claims, _, _ = lab
    # The witness fixture uses the same lab signer and claim.
    claims = dict(claims)
    if marker == "signed_scope":
        claims["mobile_artifact_scope"] = {
            "model_handle": "model:v1:" + "b"*32,
            "artifact_fingerprint": "sha256:" + "a"*64,
            "request_sha256": "c"*64,
        }
    def mark(row, count):
        if marker == "legacy_task_kind":
            row["kind"] = "mobile_model_inference_v1"
        elif marker == "legacy_wire":
            row["mobile_wire_sha256"] = "c"*64
    client, body, _ = setup(recoverable, mark)
    body["executor_token"] = signer.encode(claims)
    for operation in ("reserve", "consume"):
        response = send(client, body, operation)
        assert response.status_code == 409
        assert response.json() == {"detail": "attempt_not_authorized"}
    assert state(recoverable) == (0, 0, 0)
    assert not list(capsules.iterdir())


def test_direct_ledger_rejects_signed_mobile_scope_without_witness_mutation(recoverable, lab):
    ledger, _, _, binding, witness, capsules = recoverable
    _, signer, claims, _, _ = lab
    token = signer.encode(dict(claims, mobile_artifact_scope={
        "model_handle": "model:v1:" + "b"*32,
        "artifact_fingerprint": "sha256:" + "a"*64,
        "request_sha256": "c"*64,
    }))
    from assistx.inference_attempt_ledger import AttemptDenied
    for operation in (ledger.reserve, ledger.consume_dispatch):
        with pytest.raises(AttemptDenied, match="mobile_attempt_authority_required"):
            operation(token, request_id="r1", model="local/model",
                      input_tokens=10, output_tokens=10, dispatch=binding)
    assert state(recoverable) == (0, 0, 0)
    assert not list(capsules.iterdir())
