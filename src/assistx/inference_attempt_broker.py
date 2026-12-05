"""Opt-in broker for the durable attempt ledger.

A reservation is a spent budget receipt, not a reusable dispatch credential.
Claim reads and SQLite commits are not a distributed atomic transaction.
Production must independently fence revocation immediately before dispatch,
authenticate the gateway, and establish external ledger custody.
"""
from __future__ import annotations

import hmac
import time
from collections.abc import Callable, Mapping
from typing import Annotated, Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field

from .executor_security import ExecutorTokenError
from .inference_attempt_ledger import AttemptDenied, DurableAttemptLedger
from .owner_identity import TaskOwnerError, canonical_identity


class ReservationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    executor_token: str = Field(min_length=1, max_length=16384, repr=False)
    request_id: str = Field(min_length=1, max_length=300)
    model: str = Field(min_length=1, max_length=300)
    input_tokens: int = Field(ge=1, le=10**9)
    output_tokens: int = Field(ge=1, le=10**9)


class ReservationReceipt(BaseModel):
    request_id: str
    attempt: int
    status: str = "reserved"
    dispatch_authorized: bool = False


def _check_live(claims: Mapping[str, Any], state: Mapping[str, Any]) -> None:
    # Also fence the authoritative task kind, including a valid legacy token
    # that omits the mobile scope. Never let a generic broker issue its spend.
    if ("mobile_artifact_scope" in claims or state.get("kind") == "mobile_model_inference_v1"
            or state.get("mobile_wire_sha256") is not None):
        raise AttemptDenied("mobile_attempt_authority_required")
    if state.get("active") is not True:
        raise AttemptDenied("claim_inactive")
    for field in ("task_id", "claim_id", "agent_id", "projection_generation"):
        if type(state.get(field)) is not type(claims.get(field)) or state.get(field) != claims.get(field):
            raise AttemptDenied("claim_binding_changed")
    if canonical_identity(state) != canonical_identity(claims):
        raise AttemptDenied("claim_owner_changed")
    now = int(time.time() * 1000)
    exp = claims.get("exp")
    if type(exp) is not int or exp * 1000 <= now:
        raise AttemptDenied("claim_expired")
    for field in ("lease_expires_at_ts", "projection_expires_at_ts"):
        expiry = state.get(field)
        if type(expiry) is not int or expiry < exp * 1000 or expiry <= now:
            raise AttemptDenied("claim_or_projection_expired")


class _RedactedValidationRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def redacted(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                # Default validation responses can echo input, including tokens.
                raise HTTPException(422, "invalid_reservation_request") from None

        return redacted


def build_attempt_broker(
    ledger: DurableAttemptLedger,
    read_claim: Callable[[str], Mapping[str, Any]],
    *,
    service_token: str,
) -> APIRouter:
    """Explicit installation only; no ambient credentials or implicit grant creation."""
    if not isinstance(service_token, str) or len(service_token) < 32:
        raise ValueError("broker_service_credential_required")
    expected = service_token.encode("utf-8")
    router = APIRouter(prefix="/api/executor/attempts", tags=["attempt-authority"],
                       route_class=_RedactedValidationRoute)

    @router.post("/reserve", response_model=ReservationReceipt)
    def reserve(
        body: ReservationRequest,
        authorization: Annotated[str | None, Header()] = None,
    ) -> ReservationReceipt:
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
            _check_live(claims, read_claim(task_id))
            attempt = ledger.reserve(
                body.executor_token, request_id=body.request_id, model=body.model,
                input_tokens=body.input_tokens, output_tokens=body.output_tokens,
            )
            # If this check fails, the reservation remains spent. Never refund
            # or issue an idempotent success for a repeated request.
            _check_live(claims, read_claim(task_id))
        except (AttemptDenied, ExecutorTokenError, TaskOwnerError, ValueError, TypeError):
            raise HTTPException(409, "attempt_not_authorized") from None
        except Exception:
            raise HTTPException(503, "attempt_authority_unavailable") from None
        return ReservationReceipt(request_id=body.request_id, attempt=attempt)

    return router
