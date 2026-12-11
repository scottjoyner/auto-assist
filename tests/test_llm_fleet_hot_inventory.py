"""Hot-model inventory uses explicit LM Studio residency or llama-server's loaded catalog."""
from assistx.llm import client as llm


class Response:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def prepare_inventory(monkeypatch, base):
    monkeypatch.setattr(llm, "_refresh_fleet_nodes", lambda: setattr(llm, "_fleet_nodes", [base]))
    monkeypatch.setattr(llm, "_fleet_nodes", [base])
    monkeypatch.setattr(llm, "_fleet_inventory", {})
    monkeypatch.setattr(llm, "_fleet_inventory_at", 0.0)
    monkeypatch.setattr(llm, "_loader_target_models", set())


def test_bare_llama_server_model_is_hot_only_when_present_in_process_catalog(monkeypatch):
    base = "http://100.78.106.121:1236/v1"
    model = "deathstar-lfm3-omni-2b-q8-rx480"
    prepare_inventory(monkeypatch, base)
    calls = []

    def get(url, timeout):
        calls.append(url)
        if url.endswith("/api/v1/models"):
            return Response(404, {"error": "not found"})
        if url == base + "/models":
            return Response(200, {"data": [{"id": model}]})
        raise AssertionError(url)

    monkeypatch.setattr(llm.requests, "get", get)
    inventory = llm._fleet_model_inventory()

    assert inventory == {model: [base]}
    assert model in llm._loader_target_models
    assert calls == ["http://100.78.106.121:1236/api/v1/models", base + "/models"]


def test_lm_studio_native_residency_wins_and_cold_library_models_are_excluded(monkeypatch):
    base = "http://100.85.64.117:1234/v1"
    hot = "lfm3-omni-2b"
    cold = "qwen4-35b"
    prepare_inventory(monkeypatch, base)
    calls = []

    def get(url, timeout):
        calls.append(url)
        assert url == "http://100.85.64.117:1234/api/v1/models"
        return Response(200, {"models": [
            {"key": hot, "loaded_instances": [{"id": "resident-1"}]},
            {"key": cold, "loaded_instances": []},
        ]})

    monkeypatch.setattr(llm.requests, "get", get)
    inventory = llm._fleet_model_inventory()

    assert inventory == {hot: [base]}
    assert hot in llm._loader_target_models
    assert cold not in llm._loader_target_models
    assert len(calls) == 1


def test_unreachable_bare_server_never_becomes_a_hot_candidate(monkeypatch):
    base = "http://100.78.106.121:1236/v1"
    prepare_inventory(monkeypatch, base)

    def get(url, timeout):
        raise TimeoutError("fixture offline")

    monkeypatch.setattr(llm.requests, "get", get)
    assert llm._fleet_model_inventory() == {}
