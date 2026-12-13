"""Historical Strata journal observations are authenticated and read-only."""
from contextlib import contextmanager

from fastapi.testclient import TestClient

from assistx import api, strata_journal_ingestion
from assistx.api_router import app


def test_strata_journal_observation_http_contract(monkeypatch):
    monkeypatch.setattr(api, "USER", "qualification")
    monkeypatch.setattr(api, "PASS", "synthetic-test-only")
    monkeypatch.setattr(api, "TRUSTED_AUTH_HEADER", None)
    session = object()
    closed = []
    calls = []

    class Neo:
        @contextmanager
        def _session(self):
            yield session

        def close(self):
            closed.append(True)

    def summarize(actual_session, journal_id=None):
        calls.append((actual_session, journal_id))
        return {
            "schema": "assistx.strata-journal-observations.v1",
            "historical_only": True,
            "production_admission": False,
            "journal_id": journal_id,
            "sessions": [],
        }

    monkeypatch.setattr(api, "_neo", lambda: Neo())
    monkeypatch.setattr(strata_journal_ingestion, "summarize", summarize)
    client = TestClient(app)
    path = "/api/fleet/strata-journal-observations"

    assert client.get(path).status_code == 401
    assert client.get(path, auth=("qualification", "wrong")).status_code == 401
    assert calls == []
    assert closed == []

    response = client.get(path, auth=("qualification", "synthetic-test-only"))
    assert response.status_code == 200
    assert response.json()["historical_only"] is True
    assert response.json()["production_admission"] is False
    assert response.json()["journal_id"] is None

    filtered = client.get(
        path,
        params={"journal_id": "x1-370-strata"},
        auth=("qualification", "synthetic-test-only"),
    )
    assert filtered.status_code == 200
    assert filtered.json()["journal_id"] == "x1-370-strata"
    assert calls == [(session, None), (session, "x1-370-strata")]
    assert len(closed) == 2
