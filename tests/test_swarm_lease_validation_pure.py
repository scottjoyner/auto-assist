"""Pure, hermetic tests for the lease-renewal fail-closed validation boundary.

These exercise only a stdlib-only helper and require no Neo4j container, network,
or service. They lock the exact guard used by ``set_task_lease`` so a regression
that widens the accepted lease duration or weakens owner-identity checks is
caught without the integration suite.
"""
from __future__ import annotations

import pytest

from assistx.swarm_core import _lease_renewal_args_valid


def _valid(**overrides):
    args = {
        "lease_seconds": 900,
        "agent_id": "research-node",
        "session_id": "session-123",
        "claim_id": "claim-abc",
    }
    args.update(overrides)
    return _lease_renewal_args_valid(
        args["lease_seconds"], args["agent_id"], args["session_id"], args["claim_id"]
    )


def test_valid_owner_and_bounded_duration_accepted():
    assert _valid() is True
    assert _valid(lease_seconds=1) is True
    assert _valid(lease_seconds=450) is True


@pytest.mark.parametrize("lease_seconds", [0, -1, 901, 1000, 10 ** 9])
def test_out_of_bounds_duration_rejected(lease_seconds):
    assert _valid(lease_seconds=lease_seconds) is False


@pytest.mark.parametrize("lease_seconds", [True, False, 1.0, 1.5, "60", None, [], {}])
def test_non_exact_int_duration_rejected(lease_seconds):
    # type(...) is int deliberately rejects bool and numeric strings.
    assert _valid(lease_seconds=lease_seconds) is False


@pytest.mark.parametrize("field", ["agent_id", "session_id", "claim_id"])
@pytest.mark.parametrize("bad", [None, "", "   ", "\t\n", 123, [], {}])
def test_missing_or_blank_owner_identity_rejected(field, bad):
    assert _valid(**{field: bad}) is False


def test_whitespace_padded_but_nonblank_identity_accepted():
    # A non-blank string is accepted by the guard; exactness is enforced by
    # the Cypher match, not by trimming here.
    assert _valid(agent_id=" research-node ") is True


def test_short_but_nonblank_identity_accepted():
    assert _valid(claim_id="c") is True
