"""Historical local observations are authenticated, read-only evidence."""
from contextlib import contextmanager

from fastapi.testclient import TestClient

from assistx import api
from assistx.api_router import app


def test_historical_observation_http_contract(monkeypatch):
    monkeypatch.setattr(api, "USER", "qualification")
    monkeypatch.setattr(api, "PASS", "synthetic-test-only")
    monkeypatch.setattr(api, "TRUSTED_AUTH_HEADER", None)
    calls = []
    rows = [
        dict(host="synthetic", model="synthetic-model", queue_state="candidate",
             responses=2, prompt_tokens=30, completion_tokens=20, total_tokens=50),
        dict(host="synthetic", model="synthetic-model", queue_state="rejected",
             responses=1, prompt_tokens=4, completion_tokens=6, total_tokens=10),
    ]

    class Session:
        def run(self, query, **params):
            assert query.startswith("MATCH (o:LocalReviewObservation)")
            calls.append(query)
            return rows

    class Neo:
        @contextmanager
        def _session(self):
            yield Session()

        def close(self):
            pass

    monkeypatch.setattr(api, "_neo", lambda: Neo())
    client = TestClient(app)
    path = "/api/fleet/local-review-observations"
    assert client.get(path).status_code == 401
    assert client.get(path, auth=("qualification", "wrong")).status_code == 401
    assert not calls
    result = client.get(path, auth=("qualification", "synthetic-test-only"))
    assert result.status_code == 200
    assert len(calls) == 1
    payload = result.json()
    assert payload["historical_only"] is True
    assert payload["production_admission"] is False
    assert payload["engineering_acceptance_verified"] is False
    assert payload["totals"] == {
        "responses": 3, "prompt_tokens": 34, "completion_tokens": 26,
        "total_tokens": 60,
    }
    assert len(payload["groups"]) == 2
