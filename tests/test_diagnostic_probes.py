from assistx.diagnostic_probes import execute_diagnostic_probes, probe_mcp_endpoint


def test_declared_probes_execute_and_replace_estimated_confidence():
    diagnosis = {
        "node_id": "node-a",
        "model_id": "model-a",
        "incident_type": "high_latency",
        "bounded_probes": ["service_probe", "inventory_probe", "capacity_probe", "canary_inference"],
        "confidence": 0.2,
    }
    snapshot = {
        "nodes": [{
            "hostname": "node-a",
            "report_fresh": True,
            "loaded_models": ["model-a"],
            "inflight_tasks": 0,
            "max_concurrent": 2,
        }]
    }

    result = execute_diagnostic_probes(
        diagnosis,
        snapshot,
        service_probe=lambda _: {"ok": True, "response_ms": 4},
        canary_probe=lambda _node, model: {"ok": model == "model-a", "latency_ms": 10},
    )

    assert result["evidence_status"] == "measured"
    assert result["probe_summary"] == {
        "requested": 4,
        "completed": 4,
        "successful": 4,
        "deadline_seconds": 20.0,
    }
    assert result["confidence"] > diagnosis["confidence"]
    assert result["mutated"] is False


def test_unavailable_probe_adapter_lowers_evidence_coverage():
    result = execute_diagnostic_probes(
        {"node_id": "node-a", "bounded_probes": ["unknown_probe"]},
        {"nodes": [{"hostname": "node-a"}]},
        service_probe=lambda _: {"ok": True},
    )

    assert result["probe_summary"]["completed"] == 0
    assert result["confidence"] < 0.5


def test_mcp_endpoint_probe_fails_closed_when_endpoint_unreachable():
    """An unreachable configured MCP endpoint must report FAIL, never healthy."""
    called: list[str] = []

    def unreachable(url: str) -> tuple[bool, str]:
        called.append(url)
        return False, "connection refused"

    result = probe_mcp_endpoint("http://mcp.invalid:9000/health", http_probe=unreachable)

    assert result["status"] == "fail"
    assert result["ok"] is False
    assert result["probe"] == "mcp_endpoint"
    assert called == ["http://mcp.invalid:9000/health"]


def test_mcp_endpoint_probe_passes_only_on_successful_stubbed_probe():
    result = probe_mcp_endpoint(
        "http://mcp.example/health",
        http_probe=lambda _url: (True, "stub:200"),
    )

    assert result["status"] == "healthy"
    assert result["ok"] is True


def test_mcp_endpoint_probe_fails_closed_on_error_or_missing_config():
    def raises(_url: str) -> tuple[bool, str]:
        raise OSError("boom")

    assert probe_mcp_endpoint("http://mcp.example/health", http_probe=raises)["status"] == "fail"

    missing = probe_mcp_endpoint(None, http_probe=lambda _url: (True, "stub:200"))
    assert missing["status"] == "fail"
    assert missing["reason"] == "mcp_endpoint_not_configured"


def test_mcp_endpoint_is_allowed_in_diagnostic_probe_allowlist():
    """The allowlist has no live MCP transport; the probe is injected and mocked."""
    result = execute_diagnostic_probes(
        {
            "node_id": "node-a",
            "bounded_probes": ["mcp_endpoint", "capacity_probe"],
        },
        {"nodes": [{"hostname": "node-a", "inflight_tasks": 0, "max_concurrent": 2}]},
        service_probe=lambda _: {"ok": True},
        mcp_endpoint="http://mcp.example/health",
        mcp_probe=lambda _url: (False, "connection refused"),
    )

    mcp_result = next(row for row in result["probe_results"] if row["probe"] == "mcp_endpoint")
    assert mcp_result["status"] == "fail"
    assert mcp_result["ok"] is False
    assert result["probe_summary"]["successful"] == 1
