"""Hermetic tests for the pure fleet dashboard data-mapping helpers.

``benchmark_projection_index`` and ``node_routing_policy_index`` in
``assistx.fleet_routing_projection`` translate Neo4j rows into the policy /
benchmark evidence maps consumed by the fleet dashboard and router projection.
They take a ``neo_factory`` callable and perform no I/O of their own, so a tiny
in-memory fake is enough to exercise every branch — no database, network, or
LLM is involved.
"""
from __future__ import annotations

from typing import Any

from assistx.fleet_routing_projection import (
    _json_list,
    benchmark_projection_index,
    node_routing_policy_index,
)


class _FakeSession:
    def __init__(self, node_rows: list[dict[str, Any]],
                 profile_rows: list[dict[str, Any]]) -> None:
        self._node_rows = node_rows
        self._profile_rows = profile_rows
        self.closed = False

    def __enter__(self) -> "_FakeSession":
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False

    def run(self, query: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        if "FleetNode" in query:
            return list(self._node_rows)
        if "BenchmarkRoutingProfile" in query:
            # The Cypher query returns ``properties(p) AS profile``.
            return [{"profile": row} for row in self._profile_rows]
        return []


class _FakeNeo:
    def __init__(self, node_rows: list[dict[str, Any]] | None = None,
                 profile_rows: list[dict[str, Any]] | None = None,
                 *, fail_session: bool = False) -> None:
        self._node_rows = node_rows or []
        self._profile_rows = profile_rows or []
        self._fail_session = fail_session
        self.closed = False

    def _session(self) -> _FakeSession:
        if self._fail_session:
            raise RuntimeError("session unavailable")
        return _FakeSession(self._node_rows, self._profile_rows)

    def close(self) -> None:
        self.closed = True


def _node(node_id: str, **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "node_id": node_id,
        "roles_json": '["full_agent","code_agent"]',
        "worker_mode": "agent",
        "allow_agent_runtime": 1,
        "allow_code_execution": 0,
    }
    row.update(overrides)
    return row


def _profile(node_id: str, model_id: str, family: str = "coding",
             **overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "node_id": node_id,
        "model_id": model_id,
        "task_family": family,
        "quality_score": 0.81,
        "quality_confidence": 0.9,
        "reliability": 0.95,
        "tokens_per_second": 42.0,
        "speed_score": 0.7,
        "utility_score": 0.88,
        "quality_floor": 0.6,
        "quality_floor_passed": True,
        "loadout_fingerprint": "fp-1",
    }
    row.update(overrides)
    return row


DEFAULT_POLICY = {
    "routing_roles": [],
    "worker_mode": "observer_only",
    "allow_agent_runtime": False,
    "allow_code_execution": False,
}


# ─── _json_list ────────────────────────────────────────────────────────────

def test_json_list_deduplicates_and_sorts_list_values() -> None:
    assert _json_list(["b", "a", "b", "", "  ", 7]) == ["7", "a", "b"]


def test_json_list_parses_json_string() -> None:
    assert _json_list('["summarization","llm"]') == ["llm", "summarization"]


def test_json_list_fails_closed_on_invalid_or_unsupported_values() -> None:
    for value in ("not json", "{broken", "", "   ", None, 42, {"a": 1}, (), True):
        assert _json_list(value) == [], value


# ─── node_routing_policy_index ─────────────────────────────────────────────

def test_node_policy_index_maps_roles_flags_and_worker_mode() -> None:
    neo = _FakeNeo(node_rows=[
        _node("x1", roles_json=["auxiliary_llm", "auxiliary_llm", "summarization"],
              worker_mode="auxiliary", allow_agent_runtime=0, allow_code_execution=1),
    ])
    result = node_routing_policy_index(lambda: neo)
    assert result == {
        "x1": {
            "routing_roles": ["auxiliary_llm", "summarization"],
            "worker_mode": "auxiliary",
            "allow_agent_runtime": False,
            "allow_code_execution": True,
        }
    }
    assert neo.closed is True


def test_node_policy_index_defaults_and_skips_missing_ids() -> None:
    neo = _FakeNeo(node_rows=[
        {"node_id": "observer", "roles_json": None, "worker_mode": None,
         "allow_agent_runtime": None, "allow_code_execution": None},
        {"node_id": "", "roles_json": '["full_agent"]'},
        {"node_id": None},
        {},
    ])
    result = node_routing_policy_index(lambda: neo)
    assert result == {"observer": DEFAULT_POLICY}


def test_node_policy_index_closes_neo_when_session_fails() -> None:
    neo = _FakeNeo(fail_session=True)
    try:
        node_routing_policy_index(lambda: neo)
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected the session failure to propagate")
    assert neo.closed is True


# ─── benchmark_projection_index ────────────────────────────────────────────

def test_benchmark_index_maps_profile_evidence_with_node_policy() -> None:
    neo = _FakeNeo(
        node_rows=[_node("x1")],
        profile_rows=[_profile("x1", "qwen", "coding")],
    )
    result = benchmark_projection_index(lambda: neo)
    assert set(result) == {("x1", "qwen")}
    entry = result[("x1", "qwen")]
    assert entry["routing_roles"] == ["code_agent", "full_agent"]
    assert entry["worker_mode"] == "agent"
    assert entry["allow_agent_runtime"] is True
    assert entry["allow_code_execution"] is False
    assert entry["task_family_scores"] == {
        "coding": {
            "quality_score": 0.81,
            "quality_confidence": 0.9,
            "reliability": 0.95,
            "tokens_per_second": 42.0,
            "speed_score": 0.7,
            "utility_score": 0.88,
            "quality_floor": 0.6,
            "quality_floor_passed": True,
            "loadout_fingerprint": "fp-1",
        }
    }
    assert neo.closed is True


def test_benchmark_index_preserves_quality_floor_failure() -> None:
    neo = _FakeNeo(
        node_rows=[_node("x1")],
        profile_rows=[_profile("x1", "weak", quality_score=0.2,
                               quality_floor=0.55, quality_floor_passed=False,
                               loadout_fingerprint="fp-weak")],
    )
    entry = benchmark_projection_index(lambda: neo)[("x1", "weak")]
    score = entry["task_family_scores"]["coding"]
    assert score["quality_floor_passed"] is False
    assert score["quality_floor"] == 0.55
    assert score["loadout_fingerprint"] == "fp-weak"


def test_benchmark_index_groups_multiple_families_per_node_model() -> None:
    neo = _FakeNeo(
        node_rows=[_node("x1")],
        profile_rows=[
            _profile("x1", "qwen", "coding", utility_score=0.9),
            _profile("x1", "qwen", "summarization", utility_score=0.4),
        ],
    )
    entry = benchmark_projection_index(lambda: neo)[("x1", "qwen")]
    assert set(entry["task_family_scores"]) == {"coding", "summarization"}
    assert entry["task_family_scores"]["coding"]["utility_score"] == 0.9
    assert entry["task_family_scores"]["summarization"]["utility_score"] == 0.4


def test_benchmark_index_uses_default_policy_for_unknown_node() -> None:
    neo = _FakeNeo(node_rows=[], profile_rows=[_profile("orphan", "m")])
    entry = benchmark_projection_index(lambda: neo)[("orphan", "m")]
    for key, value in DEFAULT_POLICY.items():
        assert entry[key] == value
    assert set(entry["task_family_scores"]) == {"coding"}


def test_benchmark_index_skips_incomplete_rows() -> None:
    neo = _FakeNeo(
        node_rows=[_node("x1")],
        profile_rows=[
            _profile("", "m"),
            _profile("x1", ""),
            _profile(None, "m"),
            _profile("x1", None),
            _profile("x1", "no-family", task_family=""),
            _profile("x1", "no-family", task_family=None),
            {},  # profile with no identifiers at all
        ],
    )
    result = benchmark_projection_index(lambda: neo)
    assert list(result) == [("x1", "no-family")]
    assert result[("x1", "no-family")]["task_family_scores"] == {}


def test_benchmark_index_preserves_profile_without_any_family() -> None:
    neo = _FakeNeo(profile_rows=[_profile("n", "m", task_family="")])
    result = benchmark_projection_index(lambda: neo)
    assert result[("n", "m")]["task_family_scores"] == {}
    for key, value in DEFAULT_POLICY.items():
        assert result[("n", "m")][key] == value


def test_benchmark_index_empty_snapshot() -> None:
    assert benchmark_projection_index(lambda: _FakeNeo()) == {}


def test_benchmark_index_closes_neo_when_session_fails() -> None:
    neo = _FakeNeo(fail_session=True)
    try:
        benchmark_projection_index(lambda: neo)
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected the session failure to propagate")
    assert neo.closed is True
