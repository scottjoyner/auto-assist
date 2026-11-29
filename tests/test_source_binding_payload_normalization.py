"""Hermetic normalization tests for the source-binding transport seam.

No git, network, filesystem, or environment fixtures are used: these tests pin
only the dict that travels on a task and the fail-closed parse that turns it
back into a binding. The regression they guard is a payload that quietly gains
a key (for example ``schema_version`` or a capability grant) on the way out and
then fails to parse on the way in.
"""

from __future__ import annotations

import json

import pytest

from assistx.contracts.schemas.repository_source_binding import (
    BINDING_AUTHORITY_SOURCE,
    DirtyStateExpectation,
    RepositorySourceBinding,
)
from assistx.repository_source_binding import binding_to_document, document_to_binding

HEAD_A = "a" * 40

#: The complete, deliberately closed set of provenance fields on the wire.
CANONICAL_DOCUMENT_KEYS = frozenset(
    {
        "authority_source",
        "repository",
        "repo_realpath",
        "worktree_realpath",
        "branch",
        "head_sha",
        "expected_dirty",
        "task_id",
        "work_id",
        "source_manifest_sha256",
    }
)

#: Authority flags belong to a verdict, never to a binding document.
CAPABILITY_KEYS = (
    "dispatch_allowed",
    "approval_granted",
    "claim_acquired",
    "mutation_allowed",
    "execution_authority_granted",
    "routing_authority_changed",
)


def _binding(**overrides) -> RepositorySourceBinding:
    values = {
        "repository": "auto-assist",
        "repo_realpath": "/srv/repos/auto-assist",
        "worktree_realpath": "/srv/worktrees/auto-ingest-swarm-20261002",
        "branch": "main",
        "head_sha": HEAD_A,
        "expected_dirty": DirtyStateExpectation.CLEAN,
        "task_id": "task-1",
        "work_id": "work-1",
    }
    values.update(overrides)
    return RepositorySourceBinding(**values)


def test_document_is_the_canonical_contract_payload():
    binding = _binding()
    document = binding_to_document(binding)

    assert document == binding.to_contract_payload()
    assert frozenset(document) == CANONICAL_DOCUMENT_KEYS
    assert document["authority_source"] == BINDING_AUTHORITY_SOURCE
    assert document["expected_dirty"] == "clean"
    assert "schema_version" not in document
    for key in CAPABILITY_KEYS:
        assert key not in document


def test_json_wire_round_trip_is_exact():
    binding = _binding(
        expected_dirty=DirtyStateExpectation.DIRTY,
        source_manifest_sha256="d" * 64,
        work_id="swarm-review-1",
    )
    document = binding_to_document(binding)

    wire = json.dumps(document, sort_keys=True, separators=(",", ":"))
    restored = document_to_binding(json.loads(wire))

    assert restored == binding
    assert restored.to_contract_payload() == document


def test_document_round_trip_preserves_identity_fields():
    binding = _binding()
    restored = document_to_binding(binding.to_contract_payload())
    assert restored == binding
    assert RepositorySourceBinding.from_contract_payload(
        restored.to_contract_payload()
    ) == binding


def test_document_with_unknown_key_fails_closed():
    document = binding_to_document(_binding())
    document["fallback_path"] = "/home/scott/embed_x1"

    with pytest.raises(ValueError):
        document_to_binding(document)
    with pytest.raises(ValueError):
        RepositorySourceBinding.from_contract_payload(document)


def test_document_with_caller_supplied_authority_fails_closed():
    document = binding_to_document(_binding())
    document["authority_source"] = "caller_supplied_path"

    with pytest.raises(ValueError):
        document_to_binding(document)


def test_document_with_capability_grant_fails_closed():
    document = binding_to_document(_binding())
    document["dispatch_allowed"] = True

    with pytest.raises(ValueError):
        document_to_binding(document)


def test_document_normalization_is_stable():
    binding = _binding()
    first = binding_to_document(binding)
    second = binding_to_document(binding)

    assert first == second
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
