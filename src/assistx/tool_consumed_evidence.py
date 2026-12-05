"""Read-only proof of a consumed inference reservation, not tool authority.

The witnessed ledger must be under independent custody. Consumption is not
proof that a provider ran or that a particular response came from it.
"""
from __future__ import annotations

import secrets
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .inference_attempt_ledger import ClaimGrant, _digest, _id, _integer
from .inference_attempt_witness import WitnessedAttemptLedger, state_root
from .tool_proposal_custody import ToolCustodyHold, ToolProposal, ToolProposalCustody
from .tool_proposal_handoff import ToolProposalHandoff


class WitnessedConsumedEvidence:
    def __init__(self, ledger: WitnessedAttemptLedger):
        if not isinstance(ledger, WitnessedAttemptLedger):
            raise ToolCustodyHold("witnessed_inference_ledger_required")
        self._ledger = ledger

    def _read_witness(self):
        nonce = secrets.token_hex(32)
        statement = self._ledger._witness.read(self._ledger.authority_id, nonce)
        self._ledger._verify(statement, nonce)
        return statement

    def __call__(self, proposal: ToolProposal, claims: Mapping[str, Any], token: str) -> None:
        try:
            ledger = self._ledger
            if type(token) is not str or not 1 <= len(token) <= 16384:
                raise ToolCustodyHold("consumed_evidence_token_invalid")
            verified = ledger.verifier.decode(token, audience="auto-router")
            if verified != dict(claims):
                raise ToolCustodyHold("consumed_evidence_claim_mismatch")
            for field in ("task_id", "claim_id", "owner_issuer", "owner_subject", "projection_generation"):
                value = getattr(proposal, field)
                if type(verified.get(field)) is not type(value) or verified.get(field) != value:
                    raise ToolCustodyHold("consumed_evidence_claim_mismatch")
            scopes, allowed = verified.get("scopes"), verified.get("allowed_tools")
            if (not isinstance(scopes, list) or "inference" not in scopes
                    or not isinstance(allowed, list) or proposal.tool_name not in allowed):
                raise ToolCustodyHold("consumed_evidence_scope_denied")
            expiry = _integer(verified.get("exp"), 1, (2**63-1)//1000)*1000
            maximum = _integer(verified.get("max_attempts"), 1, 100_000)
            grant = ClaimGrant(proposal.task_id, proposal.claim_id, _id(verified.get("agent_id")),
                               proposal.owner_issuer, proposal.owner_subject,
                               proposal.projection_generation, expiry, maximum)
            request = _digest("request/v1", _id(proposal.inference_request_id))
            jti = _digest("jti/v1", _id(verified.get("jti")))
            token_digest = _digest("token/v1", token)
            # _connect holds BEGIN IMMEDIATE and checks database custody/clock.
            # Never call the mutating _transaction, which would advance the witness.
            with closing(ledger._connect()) as conn:
                conn.execute("PRAGMA query_only=ON")
                before = self._read_witness()
                if before.root != state_root(conn):
                    raise ToolCustodyHold("consumed_evidence_root_mismatch")
                row = conn.execute(
                    "SELECT r.claim_key,r.jti_key,r.attempt,r.reserved_at_ms,"
                    "g.binding,g.expires_ms,g.revoked,g.spent,g.maximum,"
                    "t.token_digest,t.maximum,t.spent,t.claim_key,"
                    "f.binding_digest,f.consumed_at_ms "
                    "FROM reservations r JOIN grants g ON r.claim_key=g.claim_key "
                    "JOIN tokens t ON r.jti_key=t.jti_key "
                    "JOIN dispatch_fences f ON r.request_key=f.request_key "
                    "WHERE r.request_key=?", (request,),
                ).fetchone()
                after = self._read_witness()
                now = int(time.time()*1000)
                if (before.generation, before.root) != (after.generation, after.root):
                    raise ToolCustodyHold("consumed_evidence_witness_changed")
                if (row is None or row[0] != grant.claim_key or row[1] != jti
                        or row[4] != grant.binding or not now < expiry <= row[5] or row[6] != 0
                        or not 1 <= row[2] <= row[7] <= row[8]
                        or row[9] != token_digest or row[10] != maximum
                        or not 1 <= row[11] <= maximum or row[12] != grant.claim_key
                        or row[13] != proposal.binding_sha256 or type(row[14]) is not int
                        or not 0 < row[3] <= row[14] <= now):
                    raise ToolCustodyHold("consumed_evidence_not_verified")
                # Closing the connection releases the lock without mutation.
        except ToolCustodyHold:
            raise
        except Exception:
            raise ToolCustodyHold("consumed_evidence_unavailable") from None


def build_witnessed_tool_handoff(custody: ToolProposalCustody, *, ledger: WitnessedAttemptLedger,
                                 producer_id: str, producer_key: Ed25519PublicKey,
                                 approved_schema_digests: Mapping[str, str],
                                 read_claim: Callable[[str], Mapping[str, Any]]) -> ToolProposalHandoff:
    """Use the same pinned executor verifier as the ledger; no simulated evidence fallback."""
    evidence = WitnessedConsumedEvidence(ledger)
    return ToolProposalHandoff(custody, producer_id=producer_id, producer_key=producer_key,
        approved_schema_digests=approved_schema_digests,
        verify_executor=lambda token: ledger.verifier.decode(token, audience="auto-router"),
        read_claim=read_claim, assert_consumed_token=evidence)
