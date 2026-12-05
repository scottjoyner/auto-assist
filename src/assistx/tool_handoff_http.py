"""Opt-in authenticated HTTP ingress for signed tool proposal custody."""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import re

from fastapi import APIRouter, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .tool_proposal_custody import ToolProposal, _json, _unique
from .tool_proposal_handoff import MAX_RESPONSE, SignedProposalHandoff, ToolProposalHandoff

PATH = "/api/executor/tool-proposals/v1/record"
MAX_WIRE = 3 * 1024 * 1024


def _decode(value: str, limit: int) -> bytes:
    if type(value) is not str or not 0 < len(value) <= 4 * ((limit + 2) // 3):
        raise ValueError("invalid_wire_field")
    raw = base64.b64decode(value, validate=True)
    if not 0 < len(raw) <= limit or base64.b64encode(raw).decode("ascii") != value:
        raise ValueError("invalid_wire_field")
    return raw


def _object(raw: bytes) -> dict:
    value = json.loads(raw, object_pairs_hook=_unique)
    if not isinstance(value, dict) or _json(value) != raw:
        raise ValueError("invalid_wire_object")
    return value


def build_tool_handoff_router(receiver: ToolProposalHandoff, *, service_token: str) -> APIRouter:
    if (not isinstance(receiver, ToolProposalHandoff) or type(service_token) is not str
            or not 32 <= len(service_token) <= 4096
            or any(not 33 <= ord(c) <= 126 for c in service_token)):
        raise ValueError("invalid_handoff_http_configuration")
    expected = ("Bearer " + service_token).encode("ascii")
    router = APIRouter()

    @router.post(PATH)
    async def record(request: Request):
        auth = request.headers.getlist("authorization")
        if len(auth) != 1 or not hmac.compare_digest(auth[0].encode("utf-8"), expected):
            raise HTTPException(401, "handoff_authentication_required")
        if (request.headers.getlist("content-type") != ["application/json"]
                or request.headers.getlist("content-encoding") not in ([], ["identity"])):
            raise HTTPException(415, "unsupported_handoff_encoding")
        lengths = request.headers.getlist("content-length")
        if lengths and (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,8}", lengths[0])
                        or int(lengths[0]) > MAX_WIRE):
            raise HTTPException(413, "handoff_body_too_large")
        try:
            body = bytearray()
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    if len(body) + len(chunk) > MAX_WIRE:
                        raise HTTPException(413, "handoff_body_too_large")
                    body.extend(chunk)
            if lengths and len(body) != int(lengths[0]):
                raise ValueError("length_mismatch")
            wire = _object(bytes(body))
            if set(wire) != {"proposal_b64", "handoff_b64", "signature_b64", "response_b64", "executor_token"}:
                raise ValueError("invalid_envelope")
            token = wire["executor_token"]
            if (type(token) is not str or not 1 <= len(token) <= 16384
                    or any(not 33 <= ord(c) <= 126 for c in token)):
                raise ValueError("invalid_executor_token")
            fields = _object(_decode(wire["proposal_b64"], 32768))
            fields["arguments_json"] = fields["arguments_json"].encode("utf-8")
            proposal = ToolProposal(**fields)
            signature = _decode(wire["signature_b64"], 64)
            if len(signature) != 64:
                raise ValueError("invalid_signature")
            handoff = SignedProposalHandoff(**_object(_decode(wire["handoff_b64"], 4096)),
                                            signature=signature)
            response = _decode(wire["response_b64"], MAX_RESPONSE)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(422, "invalid_handoff_envelope") from None
        try:
            receipt = await run_in_threadpool(receiver.record, proposal, handoff,
                                               executor_token=token, response_bytes=response)
        except Exception:
            # Includes post-commit failure: never tell a caller it is safe to retry.
            raise HTTPException(503, "handoff_outcome_unverified") from None
        return {"proposal_sha256": receipt.proposal_sha256, "status": receipt.status,
                "execution_authorized": False}

    return router
