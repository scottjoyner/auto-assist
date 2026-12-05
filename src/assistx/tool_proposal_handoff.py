"""Verify a signed gateway proposal before recording custody; never execute tools.

The producer attests to the canonical response bytes. Independent trusted
callbacks must verify executor credentials, current claim and consumed inference
evidence. Recording custody does not authorize execution or replace a review.
"""
from __future__ import annotations

import json
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from .tool_proposal_custody import (
    ToolCustodyHold, ToolProposal, ToolProposalCustody, _hash, _hex, _identity, _json, _unique,
)

MAX_RESPONSE = 2 * 1024 * 1024
MAX_HANDOFF_MS = 60_000


@dataclass(frozen=True)
class SignedProposalHandoff:
    authority_id: str
    producer_id: str
    proposal_sha256: str
    executor_sha256: str
    issued_at_ms: int
    expires_at_ms: int
    signature: bytes

    def message(self) -> bytes:
        return _json(["assistx-tool-handoff-v1", self.authority_id, self.producer_id,
                      self.proposal_sha256, self.executor_sha256,
                      self.issued_at_ms, self.expires_at_ms])


@dataclass(frozen=True)
class HandoffReceipt:
    proposal_sha256: str
    status: str = "recorded"

    @property
    def execution_authorized(self) -> bool:
        return False


class ToolProposalHandoff:
    def __init__(self, custody: ToolProposalCustody, *, producer_id: str,
                 producer_key: Ed25519PublicKey, approved_schema_digests: Mapping[str, str],
                 verify_executor: Callable[[str], Mapping[str, Any]],
                 read_claim: Callable[[str], Mapping[str, Any]],
                 assert_consumed: Callable[[ToolProposal, Mapping[str, Any]], None] | None = None,
                 assert_consumed_token: Callable[[ToolProposal, Mapping[str, Any], str], None] | None = None):
        if (not _identity(producer_id) or not isinstance(producer_key, Ed25519PublicKey)
                or producer_key.public_bytes(Encoding.Raw, PublicFormat.Raw)
                == custody.review_key.public_bytes(Encoding.Raw, PublicFormat.Raw)
                or not approved_schema_digests
                or any(not _identity(k) or not _hex(v) for k, v in approved_schema_digests.items())
                or not all(callable(f) for f in (verify_executor, read_claim))
                or (assert_consumed is None) == (assert_consumed_token is None)
                or (assert_consumed is not None and not callable(assert_consumed))
                or (assert_consumed_token is not None and not callable(assert_consumed_token))):
            raise ToolCustodyHold("handoff_configuration_invalid")
        self._custody, self._producer, self._key = custody, producer_id, producer_key
        self._schemas = dict(approved_schema_digests)
        self._verify_executor, self._read_claim = verify_executor, read_claim
        self._assert_consumed = assert_consumed
        self._assert_consumed_token = assert_consumed_token

    def _check_time(self, handoff: SignedProposalHandoff) -> None:
        now = int(time.time() * 1000)
        if (type(handoff.issued_at_ms) is not int or type(handoff.expires_at_ms) is not int
                or not 0 < handoff.issued_at_ms <= now < handoff.expires_at_ms < 2**63
                or not 0 < handoff.expires_at_ms - handoff.issued_at_ms <= MAX_HANDOFF_MS):
            raise ToolCustodyHold("handoff_expired_or_invalid")

    def _check_response(self, proposal: ToolProposal, raw: bytes) -> None:
        if (type(raw) is not bytes or not 0 < len(raw) <= MAX_RESPONSE
                or _hash(raw) != proposal.response_sha256):
            raise ToolCustodyHold("handoff_response_mismatch")
        try:
            response = json.loads(raw, object_pairs_hook=_unique)
            if _json(response) != raw:
                raise ValueError("noncanonical_response")
            choices = response["choices"]
            if not isinstance(choices, list) or len(choices) != 1:
                raise ValueError("choice_count")
            choice = choices[0]
            message = choice["message"]
            calls = message["tool_calls"]
            if (choice.get("finish_reason") != "tool_calls" or message.get("role") != "assistant"
                    or message.get("function_call") is not None
                    or not isinstance(calls, list) or len(calls) != 1):
                raise ValueError("invalid_tool_response")
            call = calls[0]
            function = call["function"]
            if (set(call) != {"id", "type", "function"} or call["type"] != "function"
                    or call["id"] != proposal.tool_call_id or set(function) != {"name", "arguments"}
                    or function["name"] != proposal.tool_name or type(function["arguments"]) is not str
                    or _json(json.loads(function["arguments"], object_pairs_hook=_unique)) != proposal.arguments_json):
                raise ValueError("call_mismatch")
        except (ValueError, TypeError, AttributeError, KeyError, IndexError, RecursionError):
            raise ToolCustodyHold("handoff_tool_response_invalid") from None

    def _check_claim(self, proposal: ToolProposal, token: str,
                     handoff: SignedProposalHandoff) -> Mapping[str, Any]:
        self._check_time(handoff)
        claims = self._verify_executor(token)
        for field in ("task_id", "claim_id", "owner_issuer", "owner_subject", "projection_generation"):
            value = getattr(proposal, field)
            if type(claims.get(field)) is not type(value) or claims.get(field) != value:
                raise ToolCustodyHold("handoff_claim_mismatch")
        allowed = claims.get("allowed_tools")
        scopes = claims.get("scopes")
        exp = claims.get("exp")
        if (not isinstance(allowed, list) or not all(type(v) is str for v in allowed)
                or proposal.tool_name not in allowed or not isinstance(scopes, list)
                or "inference" not in scopes or type(exp) is not int
                or handoff.expires_at_ms > exp * 1000 or not _identity(claims.get("agent_id"))):
            raise ToolCustodyHold("handoff_tool_scope_denied")
        state = self._read_claim(proposal.task_id)
        if state.get("active") is not True:
            raise ToolCustodyHold("handoff_claim_inactive")
        for field in ("task_id", "claim_id", "owner_issuer", "owner_subject", "projection_generation", "agent_id"):
            if type(state.get(field)) is not type(claims.get(field)) or state.get(field) != claims.get(field):
                raise ToolCustodyHold("handoff_live_claim_changed")
        for field in ("lease_expires_at_ts", "projection_expires_at_ts"):
            expiry = state.get(field)
            if type(expiry) is not int or expiry < exp * 1000:
                raise ToolCustodyHold("handoff_live_claim_expired")
        if self._assert_consumed_token is not None:
            self._assert_consumed_token(proposal, claims, token)
        else:
            assert self._assert_consumed is not None
            self._assert_consumed(proposal, claims)
        self._check_time(handoff)
        return claims

    def record(self, proposal: ToolProposal, handoff: SignedProposalHandoff, *,
               executor_token: str, response_bytes: bytes) -> HandoffReceipt:
        try:
            if (type(executor_token) is not str or not 1 <= len(executor_token) <= 16384
                    or handoff.authority_id != self._custody.authority_id
                    or handoff.producer_id != self._producer or handoff.proposal_sha256 != proposal.digest
                    or handoff.executor_sha256 != _hash(executor_token.encode())
                    or self._schemas.get(proposal.tool_name) != proposal.schema_sha256):
                raise ToolCustodyHold("handoff_binding_mismatch")
            self._check_time(handoff)
            self._key.verify(handoff.signature, handoff.message())
            self._check_response(proposal, response_bytes)
            self._check_claim(proposal, executor_token, handoff)
            self._custody.record(proposal)
            # Post-commit revocation or an uncertain response is a hold, not a
            # refund or a second record. A reviewer must recheck independently.
            self._check_claim(proposal, executor_token, handoff)
            return HandoffReceipt(proposal.digest)
        except ToolCustodyHold:
            raise
        except Exception:
            raise ToolCustodyHold("handoff_not_verified") from None
