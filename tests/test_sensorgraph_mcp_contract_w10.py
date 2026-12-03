"""Offline specification-contract check for the SensorGraph MCP / x1-370 bridge artifact.

Self-contained: no live DB, no MCP server, no credentials, no production change.
It keeps the r22 read-only-tool invariant testable after the production outbox
claim API diverged, and pins the w10 x1-370 physical-authority boundary.
"""

import ast
import os
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC_PATH = REPO_ROOT / "docs" / "mcp-outbox-bridge-r22.md"
SG_COORD_SRC = Path(
    os.environ.get(
        "R22_SG_COORD_SRC",
        "/home/scott/.sensorgraft-private/sensorgraph-coord-mcp/server.py",
    )
)

# The seven read-only tools declared by the specification.
EXPECTED_MCP_TOOLS = frozenset(
    {
        "sg_status",
        "sg_watermark",
        "sg_read_slice",
        "sg_query",
        "sg_neighbors",
        "sg_agent_list",
        "sg_observations",
    }
)

# Separately reviewed source declarations; historical r22 stays unchanged.
OBSERVED_EXPANDED_TOOLS = EXPECTED_MCP_TOOLS | frozenset({
    "sg_utilization_report", "sg_capacity", "sg_capacity_breakdown", "sg_lease_detail",
})

# Tools/verbs that would break the read-only boundary if offered by the MCP surface.
WRITE_TOOLS = frozenset(
    {
        "sg_write_db",
        "sg_write",
        "sg_insert",
        "sg_update",
        "sg_delete",
        "shell_exec",
        "sql_query",
        "tools/write_file",
        "commit",
        "checkpoint",
    }
)


def _doc() -> str:
    return DOC_PATH.read_text(encoding="utf-8")


def _mcp_tool_names(src: str) -> set[str]:
    """Names registered by available_tools() in the reviewed MCP server source."""
    tree = ast.parse(src)
    fn = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "available_tools"
    )
    names: set[str] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "extend":
            assert len(node.args) == 1 and not node.keywords, "unsupported dynamic tool registration"
            arg = node.args[0]
            assert isinstance(arg, (ast.Tuple, ast.List, ast.Set)), "unsupported dynamic tool registration"
            for elt in arg.elts:
                if isinstance(elt, ast.Name):
                    names.add(elt.id)
                elif isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    names.add(elt.value)
                else:
                    raise AssertionError("unresolved tool declaration")
    return names


def test_spec_invariants_are_present():
    """The r22 doc keeps its code-grounded invariants after the w10 enhancement."""
    doc = _doc()
    for phrase in (
        "SPECIFICATION ONLY",
        "separate SQLite files",
        "no write tool",
        "coordination_db_absent_or_unconfigured",
        "PRAGMA query_only=ON",
        "mode=ro",
    ):
        assert phrase in doc, phrase
    assert not any(f"`{name}`" in doc for name in WRITE_TOOLS)


def test_read_only_tool_surface_has_no_write_tool():
    """The seven-tool surface matches the spec; no write verb may leak in."""
    doc = _doc()
    for name in EXPECTED_MCP_TOOLS:
        assert f"`{name}`" in doc, name
    assert not EXPECTED_MCP_TOOLS & WRITE_TOOLS
    assert not any(f"`{name}`" in doc for name in WRITE_TOOLS)


def test_reviewed_mcp_source_if_present():
    """Cross-check the real MCP source when the reviewed copy exists on this host."""
    if not SG_COORD_SRC.is_file():
        pytest.skip(f"reviewed MCP source not present: {SG_COORD_SRC}")
    src = SG_COORD_SRC.read_text(encoding="utf-8")
    names = _mcp_tool_names(src)
    assert names in (set(EXPECTED_MCP_TOOLS), set(OBSERVED_EXPANDED_TOOLS)), f"unexpected declared tool surface: {sorted(names)}"
    assert not names & WRITE_TOOLS
    defined = {node.name for node in ast.parse(src).body if isinstance(node, ast.FunctionDef)}
    assert not defined & WRITE_TOOLS
    assert not [n for n in defined if re.search(r"write|insert|delete|shell", n, re.I)]


def test_ast_registration_extracts_actual_callable_names_and_rejects_dynamic_registration():
    assert _mcp_tool_names("def available_tools():\n    tools=[]\n    tools.extend((sg_status, sg_query))\n    return tools\n") == {"sg_status", "sg_query"}
    with pytest.raises(AssertionError):
        _mcp_tool_names("def available_tools():\n    tools=[]\n    tools.extend(get_tools())\n    return tools\n")


def test_x1_370_boundary():
    """x1-370 hardware observations are correlation, never authority."""
    doc = _doc()
    for phrase in (
        "x1-370 physical-authority boundary",
        "does not promote",
        "no write tool",
        "claim_owner` token remains the sole release fence",
        "correlation metadata, not principals",
    ):
        assert phrase in doc, phrase
