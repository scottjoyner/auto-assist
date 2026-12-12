"""Hermetic contract tests for the pure derived-workspace verifier.

``verify_derived_source`` compares two in-memory records and grades an isolated
execution worktree (``git worktree add --detach``). It reads no filesystem,
database, network or live state, and grants no authority. These cases pin the
one deliberate asymmetry with ``verify_source_binding``: the bound branch is
NOT compared, because every legitimate derived worktree is DETACHED, while the
HEAD commit remains the identity that must match.
"""

from __future__ import annotations

import pytest

from assistx.contracts.schemas.repository_source_binding import (
    ObservedSourceState,
    RepositorySourceBinding,
    SourceBindingState,
)
from assistx.repository_source_verifier import verify_derived_source

REPO = "/srv/repos/auto-assist"
HEAD = "a" * 40


def _binding(**overrides):
    values = {
        "repository": "auto-assist",
        "repo_realpath": REPO,
        "worktree_realpath": "/srv/worktrees/bound",
        "branch": "main",
        "head_sha": HEAD,
        "task_id": "task-1",
        "work_id": "work-1",
    }
    values.update(overrides)
    return RepositorySourceBinding(**values)


def _observed(**overrides):
    values = {
        "available": True,
        "repo_realpath": REPO,
        "worktree_realpath": "/srv/worktrees/derived-run",
        "branch": "DETACHED",
        "head_sha": HEAD,
        "dirty": False,
    }
    values.update(overrides)
    return ObservedSourceState(**values)


def test_derived_match_ignores_bound_branch_and_never_falls_back():
    verdict = verify_derived_source(_binding(), _observed())

    assert verdict.state is SourceBindingState.MATCH
    assert verdict.accepted is True
    assert verdict.reasons == []
    assert verdict.fallback_candidates_considered == []
    assert verdict.observed_worktree_realpath == "/srv/worktrees/derived-run"
    assert verdict.observed_branch == "DETACHED"
    for flag in (
        "dispatch_allowed",
        "approval_granted",
        "claim_acquired",
        "mutation_allowed",
        "execution_authority_granted",
        "routing_authority_changed",
    ):
        assert getattr(verdict, flag) is False


@pytest.mark.parametrize(
    ("observed", "state"),
    [
        (
            ObservedSourceState.unavailable("path_does_not_exist"),
            SourceBindingState.SOURCE_UNAVAILABLE,
        ),
        (
            _observed(repo_realpath="/home/scott/embed_x1"),
            SourceBindingState.REPOSITORY_MISMATCH,
        ),
        (_observed(head_sha="b" * 40), SourceBindingState.HEAD_MISMATCH),
        (_observed(dirty=True), SourceBindingState.DIRTY_STATE_MISMATCH),
    ],
)
def test_derived_verification_rejects_fail_closed(observed, state):
    verdict = verify_derived_source(_binding(), observed)

    assert verdict.state is state
    assert verdict.accepted is False
    assert verdict.reasons
    assert verdict.fallback_candidates_considered == []
    assert verdict.provenance()["state"] == state.value
