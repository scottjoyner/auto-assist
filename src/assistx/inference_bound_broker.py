"""Opt-in bound reservation and consumption API; not dispatch permission.

Separate service credentials isolate budget reservation from consumption.
Only a recoverable witnessed ledger is accepted. A trusted gateway must still
verify physical provider custody, exact request bytes and live revocation.
"""
from __future__ import annotations

import hmac
from collections.abc import Callable, Mapping
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .executor_security import ExecutorTokenError
from .inference_attempt_broker import ReservationRequest, _check_live, _RedactedValidationRoute
from .inference_attempt_ledger import AttemptDenied, DispatchBinding
from .inference_attempt_recovery import RecoverableWitnessedAttemptLedger
from .owner_identity import TaskOwnerError


class PhysicalBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    runtime_id: str = Field(min_length=1, max_length=300)
    provider_model: str = Field(min_length=1, max_length=300)
    artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    payload_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    route: Literal["chat_completions", "responses", "completions", "embeddings"]


class BoundRequest(ReservationRequest):
    dispatch: PhysicalBinding


class BoundReceipt(BaseModel):
    request_id: str
    attempt: int
    binding_sha256: str
    status: Literal["reserved", "consumed"]
    dispatch_authorized: Literal[False] = False


# Do not classify an ambiguous witness/IO error as a definite refusal.
_DEFINITE_DENIALS = frozenset({
    "claim_inactive", "claim_binding_changed", "claim_owner_changed",
    "claim_expired", "claim_or_projection_expired", "invalid_task_identity",
    "invalid_attempt_identity", "invalid_attempt_limit", "model_or_scope_denied",
    "invalid_dispatch_digest", "invalid_dispatch_route", "claim_grant_unavailable",
    "request_already_reserved", "token_budget_or_identity_denied", "dispatch_fence_denied",
})


def _credential(value: str) -> bytes:
    if (type(value) is not str or not 32 <= len(value) <= 4096
            or any(not 33 <= ord(c) <= 126 for c in value)):
        raise ValueError("bound_broker_service_credential_required")
    return value.encode("ascii")


def build_bound_attempt_broker(
    ledger: RecoverableWitnessedAttemptLedger,
    read_claim: Callable[[str], Mapping[str, Any]],
    *, reserve_token: str, consume_token: str,
) -> APIRouter:
    if not isinstance(ledger, RecoverableWitnessedAttemptLedger):
        raise ValueError("recoverable_witnessed_ledger_required")
    reserve_secret, consume_secret = _credential(reserve_token), _credential(consume_token)
    if hmac.compare_digest(reserve_secret, consume_secret):
        raise ValueError("separate_broker_credentials_required")
    router = APIRouter(prefix="/api/executor/attempts/v2", tags=["bound-attempt-authority"],
                       route_class=_RedactedValidationRoute)

    def execute(body: BoundRequest, authorization: str | None, *, consume: bool) -> BoundReceipt:
        expected = consume_secret if consume else reserve_secret
        supplied = authorization or ""
        if not supplied.startswith("Bearer ") or not hmac.compare_digest(
            supplied[7:].encode("utf-8"), expected,
        ):
            raise HTTPException(401, "broker_authentication_required")
        try:
            claims = ledger.verifier.decode(body.executor_token, audience="auto-router")
            task_id = claims.get("task_id")
            if type(task_id) is not str or not 1 <= len(task_id) <= 300:
                raise AttemptDenied("invalid_task_identity")
            binding = DispatchBinding(**body.dispatch.model_dump())
            digest = binding.digest
            def check_current():
                state = read_claim(task_id)
                _check_live(claims, state)
                # PAUSING is still a live claim for legacy heartbeat/recovery,
                # but must not reserve or consume a NEW physical effect.
                if state.get("status") not in ("CLAIMED", "RUNNING"):
                    raise AttemptDenied("claim_inactive")

            check_current()
            operation = ledger.consume_dispatch if consume else ledger.reserve
            attempt = operation(
                body.executor_token, request_id=body.request_id, model=body.model,
                input_tokens=body.input_tokens, output_tokens=body.output_tokens, dispatch=binding,
            )
            # A post-commit refusal never refunds or reissues the consumed right.
            check_current()
        except AttemptDenied as exc:
            if str(exc) in _DEFINITE_DENIALS:
                raise HTTPException(409, "attempt_not_authorized") from None
            raise HTTPException(503, "attempt_authority_unavailable") from None
        except (ExecutorTokenError, TaskOwnerError):
            raise HTTPException(409, "attempt_not_authorized") from None
        except Exception:
            raise HTTPException(503, "attempt_authority_unavailable") from None
        return BoundReceipt(request_id=body.request_id, attempt=attempt, binding_sha256=digest,
                            status="consumed" if consume else "reserved")

    @router.post("/reserve", response_model=BoundReceipt)
    def reserve(body: BoundRequest, authorization: Annotated[str | None, Header()] = None):
        return execute(body, authorization, consume=False)

    @router.post("/consume", response_model=BoundReceipt)
    def consume(body: BoundRequest, authorization: Annotated[str | None, Header()] = None):
        return execute(body, authorization, consume=True)

    return router
