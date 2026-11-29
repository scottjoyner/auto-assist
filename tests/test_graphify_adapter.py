import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from assistx.graphify_adapter import (
    GraphifyAdapter,
    assert_graph_preview_read_only,
    load_graph_preview_artifact,
    normalize_graphify_graph,
)


def _fake_graphify(tmp_path: Path) -> Path:
    binary = tmp_path / "graphify"
    binary.write_text(
        '''#!/usr/bin/env python3
import json, pathlib, sys
if sys.argv[1:] == ["--version"]:
    print("graphify 0.9.77")
    raise SystemExit(0)
if len(sys.argv) > 2 and sys.argv[1] == "extract":
    out = pathlib.Path(sys.argv[sys.argv.index("--out") + 1]) / "graphify-out"
    out.mkdir(parents=True, exist_ok=True)
    graph = {
      "nodes": [{"id":"a","label":"A"},{"id":"b","label":"B"}],
      "links": [{"source":"a","target":"b","relation":"calls","confidence":"EXTRACTED"}]
    }
    (out / "graph.json").write_text(json.dumps(graph))
    print("ok")
    raise SystemExit(0)
raise SystemExit(2)
'''
    )
    binary.chmod(0o755)
    return binary


def _git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Fixture"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "fixture@example.com"], check=True)
    (repo / "app.py").write_text("def a(): return 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "fixture"], check=True)
    return repo


def test_code_only_extraction_produces_non_authoritative_preview(tmp_path):
    binary = _fake_graphify(tmp_path)
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    repo = _git_repo(tmp_path)
    preview = GraphifyAdapter(
        str(binary), expected_version="0.9.77", expected_sha256=digest
    ).extract_code(str(repo), artifact_dir=str(tmp_path / "artifacts"), require_clean=True)

    assert preview.status == "ok"
    assert preview.node_count == 2
    assert preview.edge_count == 1
    assert preview.extracted_edges == 1
    assert preview.inferred_edges == 0
    payload = json.loads(Path(preview.preview_path).read_text())
    assert payload["authority"] == "preview-only"
    assert payload["neo4j_write_allowed"] is False
    assert payload["commit_sha"] == subprocess.check_output(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], text=True
    ).strip()


def test_dirty_repository_can_be_required_clean(tmp_path):
    binary = _fake_graphify(tmp_path)
    repo = _git_repo(tmp_path)
    (repo / "app.py").write_text("changed\n")
    with pytest.raises(RuntimeError, match="dirty"):
        GraphifyAdapter(str(binary)).extract_code(
            str(repo), artifact_dir=str(tmp_path / "artifacts"), require_clean=True
        )


def test_graphify_digest_mismatch_fails_closed(tmp_path):
    binary = _fake_graphify(tmp_path)
    with pytest.raises(RuntimeError, match="SHA-256"):
        GraphifyAdapter(str(binary), expected_sha256="0" * 64).verify_binary()


def test_normalizer_rejects_duplicate_node_ids():
    graph = {"nodes": [{"id": "a"}, {"id": "a"}], "links": []}
    with pytest.raises(ValueError, match="duplicate Graphify node id"):
        normalize_graphify_graph(graph, repository="repo", commit_sha="abc")


def test_normalizer_rejects_edges_to_unknown_nodes():
    graph = {
        "nodes": [{"id": "a"}],
        "links": [{"source": "a", "target": "missing", "relation": "calls"}],
    }
    with pytest.raises(ValueError, match="unknown node"):
        normalize_graphify_graph(graph, repository="repo", commit_sha="abc")


def test_normalizer_rejects_unknown_confidence_values():
    graph = {
        "nodes": [{"id": "a"}, {"id": "b"}],
        "links": [{"source": "a", "target": "b", "confidence": "guess"}],
    }
    with pytest.raises(ValueError, match="unsupported edge confidence"):
        normalize_graphify_graph(graph, repository="repo", commit_sha="abc")


def test_normalizer_coerces_valid_confidence_score():
    graph = {
        "nodes": [{"id": "a"}, {"id": "b"}],
        "links": [{"source": "a", "target": "b", "confidence_score": 1}],
    }
    projection = normalize_graphify_graph(graph, repository="repo", commit_sha="abc")
    assert projection.edges[0]["confidence_score"] == 1.0
    assert isinstance(projection.edges[0]["confidence_score"], float)


def test_normalizer_rejects_out_of_range_confidence_score():
    graph = {
        "nodes": [{"id": "a"}, {"id": "b"}],
        "links": [{"source": "a", "target": "b", "confidence_score": 1.5}],
    }
    with pytest.raises(ValueError, match="between 0 and 1"):
        normalize_graphify_graph(graph, repository="repo", commit_sha="abc")


def test_normalizer_rejects_non_numeric_confidence_score():
    graph = {
        "nodes": [{"id": "a"}, {"id": "b"}],
        "links": [{"source": "a", "target": "b", "confidence_score": "high"}],
    }
    with pytest.raises(ValueError, match="must be a number"):
        normalize_graphify_graph(graph, repository="repo", commit_sha="abc")


def test_emitted_preview_and_metadata_pass_read_only_guard(tmp_path):
    """Both emitted artifacts must carry the preview-only, non-writing proof."""
    binary = _fake_graphify(tmp_path)
    repo = _git_repo(tmp_path)
    preview = GraphifyAdapter(str(binary)).extract_code(
        str(repo), artifact_dir=str(tmp_path / "artifacts")
    )

    payload = json.loads(Path(preview.preview_path).read_text())
    metadata = json.loads(Path(preview.metadata_path).read_text())
    assert_graph_preview_read_only(payload)
    assert_graph_preview_read_only(metadata)
    assert metadata["authority"] == "preview-only"
    assert metadata["neo4j_write_allowed"] is False


@pytest.mark.parametrize("tampered", [
    {"authority": "canonical"},
    {"authority": None},
    {"neo4j_write_allowed": True},
    {"neo4j_push": True},
    {"graph_write_allowed": True},
    {"write_allowed": True},
    {"mutate": True},
])
def test_read_only_guard_rejects_write_surface(tampered):
    payload = {
        "authority": "preview-only", "neo4j_write_allowed": False,
        "nodes": [], "edges": [],
    }
    payload.update(tampered)
    with pytest.raises(ValueError):
        assert_graph_preview_read_only(payload)


def test_read_only_guard_rejects_non_object():
    with pytest.raises(ValueError, match="must be an object"):
        assert_graph_preview_read_only(["preview-only", False])


def _emitted_metadata(tmp_path: Path) -> Path:
    binary = _fake_graphify(tmp_path)
    repo = _git_repo(tmp_path)
    preview = GraphifyAdapter(str(binary)).extract_code(
        str(repo), artifact_dir=str(tmp_path / "artifacts")
    )
    return Path(preview.metadata_path)


@pytest.mark.parametrize("artifact", ["preview_path", "metadata_path"])
def test_legitimate_artifact_loads_through_read_only_boundary(tmp_path, artifact):
    """The on-disk load path must accept genuine emitted artifacts."""
    binary = _fake_graphify(tmp_path)
    repo = _git_repo(tmp_path)
    preview = GraphifyAdapter(str(binary)).extract_code(
        str(repo), artifact_dir=str(tmp_path / "artifacts")
    )
    payload = load_graph_preview_artifact(getattr(preview, artifact))
    assert payload["authority"] == "preview-only"
    assert payload["neo4j_write_allowed"] is False


@pytest.mark.parametrize("tampered", [
    {"authority": "canonical"},
    {"neo4j_write_allowed": True},
    {"neo4j_push": True},
    {"graph_write_allowed": True},
])
def test_tampered_metadata_is_rejected_on_load(tmp_path, tampered):
    """Emit a valid artifact, tamper it on disk, and fail closed when loaded."""
    metadata_path = _emitted_metadata(tmp_path)
    payload = json.loads(metadata_path.read_text())
    payload.update(tampered)
    metadata_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    with pytest.raises(ValueError):
        load_graph_preview_artifact(metadata_path)


def test_non_object_metadata_is_rejected_on_load(tmp_path):
    metadata_path = _emitted_metadata(tmp_path)
    metadata_path.write_text('["preview-only", false]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="must be an object"):
        load_graph_preview_artifact(metadata_path)


def test_read_only_guard_is_enforced_on_emit_and_load(tmp_path, monkeypatch):
    """Anti-regression: both guards must stay named, callable, and wired in.

    The read-only boundary only holds if ``assert_graph_preview_read_only`` is
    actually *invoked* before emitting artifacts and again on load. Renaming it,
    deleting either call, or bypassing the load-time re-check fails this test.
    """
    import assistx.graphify_adapter as module

    # Name/contract: both guard entry points must remain exported and callable.
    assert callable(module.assert_graph_preview_read_only)
    assert callable(module.load_graph_preview_artifact)

    seen = []
    real_guard = module.assert_graph_preview_read_only

    def spy(payload):
        seen.append(payload)
        return real_guard(payload)

    monkeypatch.setattr(module, "assert_graph_preview_read_only", spy)

    binary = _fake_graphify(tmp_path)
    repo = _git_repo(tmp_path)
    preview = module.GraphifyAdapter(str(binary)).extract_code(
        str(repo), artifact_dir=str(tmp_path / "artifacts")
    )

    # Emit path: guard applied to both the preview and the metadata payload.
    assert len(seen) == 2, "emit must re-check both preview and metadata"

    seen.clear()
    loaded = module.load_graph_preview_artifact(preview.preview_path)
    # Load path: artifact is re-validated before crossing to graph/MCP.
    assert len(seen) == 1, "load must re-check the read-only boundary"
    assert loaded["authority"] == "preview-only"

    # The enforced contract still rejects a canonical-authority payload at load.
    tampered_path = Path(preview.metadata_path)
    payload = json.loads(tampered_path.read_text())
    payload["authority"] = "canonical"
    tampered_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="preview-only"):
        module.load_graph_preview_artifact(tampered_path)
