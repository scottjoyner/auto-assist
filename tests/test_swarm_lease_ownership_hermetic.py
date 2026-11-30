"""Hermetic ownership-fence test for ``set_task_lease`` fail-closed behavior.

No Neo4j container, network, or service is used: a spy object is injected in
place of the graph client and raises if any session is opened. This locks the
boundary that a missing or blank owner identity is rejected *before* a lease
mutation can be attempted, so absent credentials cannot take over a claim.
"""
from __future__ import annotations

import pytest

from assistx.swarm_core import set_task_lease


class _NoDbNeo:
    """Injected client whose session accessor must never be reached."""

    def _session(self):
        raise AssertionError(
            "set_task_lease opened a DB session for an invalid owner identity"
        )


@pytest.mark.parametrize(
    "missing",
    [
        {"agent_id": None},
        {"agent_id": ""},
        {"agent_id": "   "},
        {"session_id": None},
        {"session_id": ""},
        {"claim_id": None},
        {"claim_id": ""},
        {"claim_id": "\t"},
    ],
)
def test_lease_renewal_fails_closed_on_missing_owner_without_db(missing):
    args = {
        "lease_seconds": 120,
        "agent_id": "research-node",
        "session_id": "session-123",
        "claim_id": "claim-abc",
    }
    args.update(missing)
    assert set_task_lease(
        _NoDbNeo(),
        "swarm-ownership-fence-task",
        lease_seconds=args["lease_seconds"],
        agent_id=args["agent_id"],
        session_id=args["session_id"],
        claim_id=args["claim_id"],
    ) is False
