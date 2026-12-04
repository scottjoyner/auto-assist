import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from assistx.inference_attempt_broker import build_attempt_broker
from assistx.inference_attempt_ledger import DurableAttemptLedger
from test_inference_attempt_ledger import authority, token  # noqa: F401

SERVICE = "synthetic-broker-credential-for-tests-only"


def setup(authority, *, change=None):
    path, signer, verifier, grant = authority
    calls = []
    state = dict(active=True, task_id="task", claim_id="claim", agent_id="agent",
                 owner_issuer="issuer", owner_subject="owner", projection_generation=4,
                 lease_expires_at_ts=grant.expires_at_ms,
                 projection_expires_at_ts=grant.expires_at_ms)

    def read_claim(task_id):
        calls.append(task_id)
        result = dict(state)
        if change:
            change(result, len(calls))
        return result

    app = FastAPI()
    app.include_router(build_attempt_broker(
        DurableAttemptLedger(path, "lab", verifier), read_claim, service_token=SERVICE,
    ))
    body = dict(executor_token=token(signer), request_id="request-1",
                model="local/model", input_tokens=10, output_tokens=10)
    return TestClient(app), body, calls


def send(client, body, credential=SERVICE):
    return client.post("/api/executor/attempts/reserve", json=body,
                       headers={"Authorization": "Bearer " + credential})


def spent(authority):
    with sqlite3.connect(authority[0]) as conn:
        return conn.execute("SELECT spent FROM grants").fetchone()[0]


def test_authenticated_reservation_is_not_dispatch_authority(authority):
    client, body, calls = setup(authority)
    response = send(client, body)
    assert response.status_code == 200
    assert response.json() == dict(request_id="request-1", attempt=1,
                                   status="reserved", dispatch_authorized=False)
    assert calls == ["task", "task"]
    assert send(client, body).status_code == 409
    assert spent(authority) == 1


def test_wrong_service_credential_never_reads_claim(authority):
    client, body, calls = setup(authority)
    assert send(client, body, "incorrect").status_code == 401
    assert calls == []
    assert spent(authority) == 0


@pytest.mark.parametrize(("field", "value"), [
    ("active", False), ("owner_subject", "other"), ("owner_issuer", "other"),
    ("claim_id", "other"), ("agent_id", "other"), ("task_id", "other"),
    ("projection_generation", 5), ("lease_expires_at_ts", 1),
    ("projection_expires_at_ts", 1),
])
def test_inactive_or_changed_claim_never_spends(authority, field, value):
    client, body, _ = setup(authority, change=lambda row, _: row.update({field: value}))
    assert send(client, body).status_code == 409
    assert spent(authority) == 0


def test_revocation_between_checks_burns_reservation_without_receipt(authority):
    def revoke(row, count):
        if count >= 2:
            row["active"] = False
    client, body, _ = setup(authority, change=revoke)
    response = send(client, body)
    assert response.status_code == 409
    assert "attempt" not in response.json() or "reserved" not in response.text
    assert spent(authority) == 1
    assert send(client, body).status_code == 409
    assert spent(authority) == 1


@pytest.mark.parametrize("after_commit", [False, True])
def test_unavailable_claim_authority_never_returns_receipt(authority, after_commit):
    def unavailable(row, count):
        if count >= (2 if after_commit else 1):
            raise OSError("synthetic private diagnostic")
    client, body, _ = setup(authority, change=unavailable)
    response = send(client, body)
    assert response.status_code == 503
    assert "synthetic private diagnostic" not in response.text
    assert spent(authority) == int(after_commit)


def test_bad_signature_is_denied_before_authority_read(authority):
    client, body, calls = setup(authority)
    body["executor_token"] = "invalid"
    assert send(client, body).status_code == 409
    assert calls == []
    assert spent(authority) == 0


@pytest.mark.parametrize("extra", [{"input_tokens": True}, {"output_tokens": 0},
                                    {"owner_subject": "injected"}])
def test_strict_request_schema(authority, extra):
    client, body, calls = setup(authority)
    body.update(extra)
    assert send(client, body).status_code == 422
    assert calls == []
    assert spent(authority) == 0


def test_validation_errors_never_echo_executor_token(authority):
    client, body, calls = setup(authority)
    secret = body["executor_token"]
    del body["model"]
    response = send(client, body)
    assert response.status_code == 422
    assert response.json() == {"detail": "invalid_reservation_request"}
    assert secret not in response.text
    assert calls == []
    assert spent(authority) == 0
