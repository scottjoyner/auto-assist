import importlib.util
from pathlib import Path

import pytest

path = Path(__file__).resolve().parents[1] / "scripts/fleet-runtime-admission-preflight.py"
spec = importlib.util.spec_from_file_location("admission_preflight", path)
assert spec and spec.loader
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


def target():
    return {
        "node_id": "x1-370",
        "expected_model": "k2-horizon-0.9b",
        "access_paths": {
            "lan": "http://192.168.1.237:1234/v1",
            "tailscale": "http://100.64.43.123:1234/v1",
        },
    }


def test_only_private_dual_paths():
    with pytest.raises(preflight.UnsafeEndpoint):
        preflight.private_url("http://8.8.8.8:1234/v1", transport="lan")
    with pytest.raises(preflight.UnsafeEndpoint):
        preflight.private_url("http://192.168.1.237:1234/v1", transport="tailscale")
    with pytest.raises(preflight.UnsafeEndpoint):
        preflight.private_url("http://100.64.43.123:1234/v1", transport="lan")
    assert preflight.private_url("http://100.64.43.123:1234/v1", transport="tailscale")


def test_visible_only_never_admission(monkeypatch):
    monkeypatch.setattr(preflight, "get_json", lambda url, timeout: {"data": [{"id": "k2-horizon-0.9b"}]})
    r = preflight.build_report([target()])
    assert r["api_visible_count"] == 1
    assert r["admission_applied"] is False
    assert r["not_an_approval"] is True
    assert r["nodes"][0]["physical_attestation"] is False


def test_mismatch_and_timeout_block(monkeypatch):
    monkeypatch.setattr(preflight, "get_json", lambda url, timeout: {"data": [{"id": "other"}]})
    assert preflight.build_report([target()])["blocked_count"] == 1

    def fail(url, timeout):
        raise TimeoutError()

    monkeypatch.setattr(preflight, "get_json", fail)
    assert preflight.build_report([target()])["blocked_count"] == 1


def test_duplicate_and_missing_path_fail():
    with pytest.raises(ValueError, match="duplicate"):
        preflight.build_report([target(), target()])
    t = target()
    del t["access_paths"]["lan"]
    assert preflight.probe_target(t)["status"] == "blocked"


def test_redirect_rejected():
    with pytest.raises(preflight.UnsafeEndpoint, match="redirects"):
        preflight.NoRedirect().redirect_request(None, None, 302, "", {}, "http://8.8.8.8")


def test_missing_port_rejected():
    with pytest.raises(preflight.UnsafeEndpoint, match="port"):
        preflight.private_url("http://192.168.1.237/v1", transport="lan")


def test_redirect_handler_cannot_follow_public_location():
    with pytest.raises(preflight.UnsafeEndpoint, match="redirects"):
        preflight.NoRedirect().redirect_request(None, None, 302, "", {}, "http://8.8.8.8")



def test_observer_reports_actual_model_id_but_never_admits(monkeypatch):
    monkeypatch.setattr(
        preflight, "get_json",
        lambda url, timeout: {"data": [{"id": "recursivesi/flint"}]},
    )
    report = preflight.build_report([target()])
    assert report["blocked_count"] == 1
    assert report["admission_applied"] is False
    assert report["not_an_approval"] is True
    node = report["nodes"][0]
    assert node["operator_approved"] is False
    assert node["physical_attestation"] is False
    assert node["paths"]["lan"]["advertised_model_count"] == 1
    assert node["paths"]["lan"]["advertised_model_ids"] == ["recursivesi/flint"]
    assert node["paths"]["tailscale"]["advertised_model_ids"] == ["recursivesi/flint"]


def test_observed_ids_bounded_and_match_uses_entire_list(monkeypatch):
    ids = [f"model-{i:02}" for i in range(20)]
    ids += ["k2-horizon-0.9b", "control\nsequence", "x" * 200]
    monkeypatch.setattr(
        preflight, "get_json",
        lambda url, timeout: {"data": [{"id": item} for item in ids]},
    )
    report = preflight.build_report([target()])
    assert report["api_visible_count"] == 1
    entry = report["nodes"][0]["paths"]["lan"]
    assert entry["model_advertised"] is True
    assert entry["advertised_model_count"] == len(ids)
    assert len(entry["advertised_model_ids"]) == 8
    assert entry["advertised_model_ids_truncated"] is True
    assert all(len(value) <= 160 and "\n" not in value
               for value in entry["advertised_model_ids"])


def test_malformed_model_list_fails_closed(monkeypatch):
    monkeypatch.setattr(
        preflight, "get_json",
        lambda url, timeout: {"data": "not-an-array"},
    )
    report = preflight.build_report([target()])
    assert report["blocked_count"] == 1
    assert report["nodes"][0]["paths"]["lan"]["reachable"] is False
    assert report["nodes"][0]["operator_approved"] is False


def test_multi_model_observations_preserve_independent_status(monkeypatch):
    calls = []

    def models(url, timeout):
        calls.append(url)
        return {"data": [{"id": "qwen4-35b-a3b-compact"}]}

    monkeypatch.setattr(preflight, "get_json", models)
    compact = {**target(), "expected_model": "qwen4-35b-a3b-compact"}
    inkling = {**target(), "expected_model": "inkling-2-mini"}
    report = preflight.build_model_report([compact, inkling])
    assert report["schema_version"] == 2
    assert "nodes" not in report
    assert report["distinct_node_count"] == 1
    assert report["target_count"] == 2
    assert report["api_visible_count"] == report["blocked_count"] == 1
    assert len(calls) == 4
    assert report["admission_applied"] is False
    assert report["not_an_approval"] is True
    assert all(not row["physical_attestation"] and not row["operator_approved"]
               for row in report["targets"])


def test_multi_model_duplicate_identity_rejected_before_any_probe(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("probe must not run on duplicate targets")

    monkeypatch.setattr(preflight, "probe_target", fail)
    with pytest.raises(ValueError, match="duplicate node/model"):
        preflight.build_model_report([target(), target()])


@pytest.mark.parametrize("identity", [None, 123, " x ", "a\nb", "x" * 161])
def test_multi_model_rejects_invalid_identity_before_probe(monkeypatch, identity):
    monkeypatch.setattr(preflight, "probe_target",
                        lambda *a, **k: pytest.fail("invalid identity probed"))
    with pytest.raises(ValueError, match="invalid node/model"):
        preflight.build_model_report([{**target(), "expected_model": identity}])


def test_multi_model_checksum_covers_observation(monkeypatch):
    import hashlib
    import json

    monkeypatch.setattr(preflight, "get_json", lambda *a: {"data": []})
    report = preflight.build_model_report([target()])
    digest = report.pop("observation_sha256")
    assert digest == hashlib.sha256(
        json.dumps(report, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def test_legacy_schema_is_unchanged(monkeypatch):
    monkeypatch.setattr(preflight, "get_json", lambda *a: {"data": []})
    report = preflight.build_report([target()])
    assert report["schema_version"] == 1
    assert "nodes" in report and "targets" not in report
