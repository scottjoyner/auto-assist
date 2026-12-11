import json

import pytest
from fastapi.testclient import TestClient
from test_magnitude_execution_observations import SingleReceiptSession, sample

from assistx import api as api_module
from assistx.api_router import app

TOKEN = "synthetic-magnitude-publisher-token-0123456789"
PATH = "/api/fleet/magnitude-execution-observations/{}"


class FakeNeo:
    def __init__(self, session):
        self.session = session
        self.closed = 0

    def _session(self):
        return self.session

    def close(self):
        self.closed += 1


@pytest.fixture
def publisher_client(monkeypatch):
    monkeypatch.setenv("MAGNITUDE_ASSISTX_PUBLISHER_TOKEN", TOKEN)
    session = SingleReceiptSession()
    neo = FakeNeo(session)
    monkeypatch.setattr(api_module, "_neo", lambda: neo)
    return TestClient(app), session, neo


def test_authenticated_outbox_post_returns_durable_ack(publisher_client):
    client, session, neo = publisher_client
    receipt = sample()
    response = client.post(
        PATH.format(receipt["receipt_id"]),
        headers={"X-Magnitude-Publisher-Token": TOKEN},
        json=receipt,
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "receipt_id": receipt["receipt_id"],
        "payload_sha256": __import__("realtask.magnitude_receipt", fromlist=["digest"]).digest(receipt),
    }
    replay = client.post(
        PATH.format(receipt["receipt_id"]),
        headers={"X-Magnitude-Publisher-Token": TOKEN},
        json=receipt,
    )
    assert replay.status_code == 200 and replay.json() == response.json()
    assert neo.closed == 2


def test_missing_wrong_or_duplicate_publisher_auth_rejected(publisher_client):
    client, _, neo = publisher_client
    receipt = sample()
    path = PATH.format(receipt["receipt_id"])
    assert client.post(path, json=receipt).status_code == 401
    assert client.post(path, headers={"X-Magnitude-Publisher-Token": "wrong"}, json=receipt).status_code == 401
    assert (
        client.post(
            path, headers=[("X-Magnitude-Publisher-Token", TOKEN), ("X-Magnitude-Publisher-Token", TOKEN)], json=receipt
        ).status_code
        == 401
    )
    assert neo.closed == 0


def test_missing_server_secret_fails_closed(monkeypatch):
    monkeypatch.delenv("MAGNITUDE_ASSISTX_PUBLISHER_TOKEN", raising=False)
    client = TestClient(app)
    receipt = sample()
    assert (
        client.post(
            PATH.format(receipt["receipt_id"]), headers={"X-Magnitude-Publisher-Token": TOKEN}, json=receipt
        ).status_code
        == 503
    )


def test_non_json_body_is_rejected_before_graph_access(publisher_client):
    client, _, neo = publisher_client
    receipt = sample()
    response = client.post(
        PATH.format(receipt["receipt_id"]),
        headers={"X-Magnitude-Publisher-Token": TOKEN},
        content=json.dumps(receipt),
    )
    assert response.status_code == 415
    assert neo.closed == 0


def test_missing_graph_constraints_returns_retryable_503(monkeypatch):
    monkeypatch.setenv("MAGNITUDE_ASSISTX_PUBLISHER_TOKEN", TOKEN)
    receipt = sample()
    neo = FakeNeo(SingleReceiptSession(missing_constraints=True))
    monkeypatch.setattr(api_module, "_neo", lambda: neo)
    response = TestClient(app).post(
        PATH.format(receipt["receipt_id"]),
        headers={"X-Magnitude-Publisher-Token": TOKEN},
        json=receipt,
    )
    assert response.status_code == 503
    assert neo.closed == 1


def test_invalid_identity_duplicate_json_and_oversized_body_rejected(publisher_client):
    client, _, neo = publisher_client
    receipt = sample()
    headers = {"X-Magnitude-Publisher-Token": TOKEN, "Content-Type": "application/json"}
    mismatch = client.post(PATH.format("f" * 64), headers=headers, content=json.dumps(receipt))
    assert mismatch.status_code == 409
    duplicate = client.post(
        PATH.format(receipt["receipt_id"]), headers=headers, content=b'{"receipt_id":"a","receipt_id":"b"}'
    )
    assert duplicate.status_code == 422
    oversized = client.post(PATH.format(receipt["receipt_id"]), headers=headers, content=b" " * 32769)
    assert oversized.status_code == 413
    chunked = client.post(
        PATH.format(receipt["receipt_id"]),
        headers={"X-Magnitude-Publisher-Token": TOKEN, "Content-Type": "application/json"},
        content=iter([b" " * 16_000, b" " * 17_000]),
    )
    assert chunked.status_code == 413
    assert neo.closed == 0


def test_schema_conflict_does_not_ack(monkeypatch):
    monkeypatch.setenv("MAGNITUDE_ASSISTX_PUBLISHER_TOKEN", TOKEN)
    receipt = sample()
    neo = FakeNeo(SingleReceiptSession(conflict=True))
    monkeypatch.setattr(api_module, "_neo", lambda: neo)
    response = TestClient(app).post(
        PATH.format(receipt["receipt_id"]), headers={"X-Magnitude-Publisher-Token": TOKEN}, json=receipt
    )
    assert response.status_code == 409
    assert neo.closed == 1
