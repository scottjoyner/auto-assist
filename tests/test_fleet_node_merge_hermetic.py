"""Hermetic tests for the pure fleet-node diagnostic aggregation helper.

``assistx.fleet_context_projection.merge_nodes`` folds tailnet-discovered node
rows into the operator-declared projection. It takes plain dictionaries and
performs no I/O, so these tests use only synthetic in-memory rows: no graph,
router, database, network, clock or credentials are involved.
"""

from __future__ import annotations

from copy import deepcopy

from assistx.fleet_context_projection import merge_nodes


def _operator(**overrides: object) -> dict:
    row: dict = {
        "node_id": "node-a",
        "display_name": "Operator declared",
        "lane": "paperclip",
        "local": True,
        "can_use_free_api": False,
        "blocked": True,
        "running": False,
        "allow_code_execution": False,
        "capabilities": ["context_projection"],
        "services": [{"name": "static.service", "url": "http://static/service"}],
        "metadata": {"origin": "operator"},
    }
    row.update(overrides)
    return row


def _discovered(**overrides: object) -> dict:
    row: dict = {
        "node_id": "node-a",
        "display_name": "Tailnet discovered",
        "lane": "local",
        "local": True,
        "can_use_free_api": True,
        "blocked": False,
        "running": True,
        "allow_code_execution": True,
        "capabilities": ["terminal", "context_projection"],
        "services": [{"name": "discovered.service", "url": "http://tailnet/service"}],
        "metadata": {"origin": "tailnet", "tailnet_discovered": True},
    }
    row.update(overrides)
    return row


def _rows(static: list[dict], discovered: list[dict]) -> dict[str, dict]:
    return {row["node_id"]: row for row in merge_nodes(static, discovered)}


def test_uncollided_rows_are_preserved_and_running_nodes_sort_first() -> None:
    down = _operator(node_id="z-down", running=False)
    up = _operator(node_id="a-up", running=True)
    tailnet = _discovered(node_id="m-tailnet", running=True)

    merged = merge_nodes([down, up], [tailnet])

    assert [row["node_id"] for row in merged] == ["a-up", "m-tailnet", "z-down"]
    assert merged[1]["lane"] == "local"  # uncollided discovery is left intact


def test_blank_or_missing_node_ids_are_skipped() -> None:
    static = [_operator(node_id=""), _operator(node_id=None), {}]
    discovered = [_discovered(node_id="  "), _discovered(node_id="real")]

    rows = _rows(static, discovered)

    assert list(rows) == ["real"]
    assert rows["real"]["running"] is True


def test_duplicate_ids_collapse_to_a_single_row() -> None:
    merged = merge_nodes(
        [_operator(), _operator(node_id="node-b")],
        [_discovered(), _discovered(node_id="node-b")],
    )
    assert [row["node_id"] for row in merged] == ["node-a", "node-b"]


def test_discovered_evidence_cannot_relabel_or_unblock_operator_node() -> None:
    row = _rows([_operator()], [_discovered()])["node-a"]

    assert row["lane"] == "paperclip"
    assert row["blocked"] is True
    assert row["local"] is True
    assert row["can_use_free_api"] is False
    assert row["allow_code_execution"] is False
    assert row["metadata"] == {"origin": "operator"}


def test_operator_free_api_lane_survives_discovery() -> None:
    static = _operator(lane="free_api", local=False, can_use_free_api=True, blocked=False)
    row = _rows([static], [_discovered(lane="local", can_use_free_api=False)])["node-a"]

    assert row["lane"] == "free_api"
    assert row["local"] is False
    assert row["can_use_free_api"] is True
    assert row["blocked"] is False


def test_discovery_fills_only_fields_missing_from_operator_row() -> None:
    static = _operator()
    static.pop("display_name")
    static.pop("detail", None)
    row = _rows([static], [_discovered(detail="tailnet worker mode: agent")])["node-a"]

    assert row["display_name"] == "Tailnet discovered"
    assert row["detail"] == "tailnet worker mode: agent"


def test_capabilities_are_unioned_deduplicated_and_sorted() -> None:
    row = _rows([_operator()], [_discovered()])["node-a"]
    assert row["capabilities"] == ["context_projection", "terminal"]

    one_side = _rows([_operator()], [_discovered(capabilities=None)])["node-a"]
    assert one_side["capabilities"] == ["context_projection"]


def test_services_keep_operator_endpoint_then_append_discovered() -> None:
    row = _rows([_operator()], [_discovered()])["node-a"]
    assert [service["name"] for service in row["services"]] == [
        "static.service",
        "discovered.service",
    ]


def test_running_is_observational_or_not_an_authority_field() -> None:
    assert _rows([_operator(running=False)], [_discovered(running=True)])["node-a"]["running"] is True
    assert _rows([_operator(running=True)], [_discovered(running=False)])["node-a"]["running"] is True
    assert _rows([_operator(running=False)], [_discovered(running=False)])["node-a"]["running"] is False


def test_merge_does_not_mutate_input_rows() -> None:
    static = [_operator(), _operator(node_id="node-b", running=True)]
    discovered = [_discovered()]
    before = deepcopy((static, discovered))

    merge_nodes(static, discovered)

    assert (static, discovered) == before
