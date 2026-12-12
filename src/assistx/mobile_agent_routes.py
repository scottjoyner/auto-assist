from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import stat
import json
import os
from pathlib import Path
import time
import uuid
from email.header import decode_header, make_header
from typing import Any, Callable, Iterable, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, ConfigDict, Field
import httpx


_TAILSCALE_LOGIN_HEADER = "Tailscale-User-Login"
_mobile_security = HTTPBasic(auto_error=False)


class MobileAgentMessageIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    role: str = Field(pattern="^(system|user|assistant|tool)$")
    content: str = Field(min_length=1, max_length=64_000)


class MobileAgentChatIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model: str = Field(default="hermes-agent", max_length=256)
    messages: list[MobileAgentMessageIn] = Field(min_length=1, max_length=80)
    stream: bool = True


class MobileModelChatIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    model_handle: str = Field(pattern=r"^model:v1:[0-9a-f]{32}$")
    messages: list[MobileAgentMessageIn] = Field(min_length=1, max_length=80)
    stream: bool = True
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int = Field(default=4096, ge=1, le=32768)


def _decode_identity_header(value: str) -> str:
    value = value.strip()
    if not value:
        return value
    try:
        return str(make_header(decode_header(value)))
    except Exception:
        return value


def _trusted_login_header_name() -> str:
    """Return the canonical Tailnet login header only when explicitly enabled.

    Executor security intentionally rewrites the legacy api module's
    TRUSTED_AUTH_HEADER variable to its own internal identity header. The mobile
    boundary must not depend on that mutable module variable. Instead it reads
    the deployment environment directly and only accepts Tailscale's canonical
    login header name. Any other configured trusted header fails closed for the
    mobile SSO path and leaves legacy Basic auth as the fallback.
    """

    configured = os.getenv("TRUSTED_AUTH_HEADER", "").strip()
    if configured.lower() != _TAILSCALE_LOGIN_HEADER.lower():
        return ""
    return _TAILSCALE_LOGIN_HEADER


def _configured_tailnet_logins() -> set[str]:
    configured = {
        item.strip().lower()
        for item in os.getenv("KIPNERTER_TAILNET_ALLOWED_LOGINS", "").split(",")
        if item.strip()
    }
    if configured:
        return configured

    # Existing production containers may predate the Compose variable. Permit
    # a durable, operator-owned allowlist in the already-mounted fleet-state
    # directory so a controlled restart can remain fail-closed without
    # recreating the container or widening its environment.
    state_dir = Path(
        os.getenv("ASSISTX_FLEET_STATE_DIR", "/app/fleet-state")
    ).expanduser()
    allowlist_path = state_dir / "kipnerter-mobile-allowlist.txt"
    try:
        raw = allowlist_path.read_text(encoding="utf-8")
    except OSError:
        return set()
    return {
        item.strip().lower()
        for line in raw.splitlines()
        for item in line.split(",")
        if item.strip()
    }


def _allowed_tailnet_login(login: str) -> bool:
    # An unconfigured allowlist must never authorize a Tailnet user on the
    # mobile agent/LLM boundary. Tailnet membership is not itself a grant to
    # execute Hermes; deployment must explicitly approve logins.
    configured = _configured_tailnet_logins()
    return bool(configured) and login.strip().lower() in configured


def _tailnet_identity(request: Request) -> tuple[str, str] | None:
    header_name = _trusted_login_header_name()
    if not header_name:
        return None
    raw_login = request.headers.get(header_name, "").strip()
    if not raw_login:
        return None
    login = _decode_identity_header(raw_login)
    if not _allowed_tailnet_login(login):
        raise HTTPException(status_code=403, detail="Tailnet identity is not authorized for Kipnerter")
    display_name = _decode_identity_header(
        request.headers.get("Tailscale-User-Name", "").strip()
    ) or login
    return login, display_name


def _require_evidence_peer(request: Request) -> None:
    """The evidence lane must originate at an explicitly provisioned proxy peer."""
    configured = os.getenv("KIPNERTER_EVIDENCE_PROXY_PEERS", "").strip()
    if not configured:
        state = Path(os.getenv("ASSISTX_FLEET_STATE_DIR", "/app/fleet-state"))
        try:
            path = state / "kipnerter-evidence-proxy-peers.txt"
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            with os.fdopen(fd, "rb") as handle:
                metadata = os.fstat(handle.fileno())
                if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o022:
                    raise ValueError("unsafe evidence peer configuration")
                if not 1 <= metadata.st_size <= 4096:
                    raise ValueError("invalid evidence peer configuration size")
                raw = handle.read(4097)
                if len(raw) > 4096:
                    raise ValueError("oversized evidence peer configuration")
                configured = raw.decode("utf-8")
        except (OSError, ValueError):
            configured = ""
    try:
        peers = {ipaddress.ip_address(v.strip()) for v in configured.replace("\n", ",").split(",") if v.strip()}
        observed = ipaddress.ip_address(request.client.host) if request.client else None
    except ValueError:
        peers, observed = set(), None
    if observed not in peers or not peers:
        raise HTTPException(status_code=403, detail={"error": "evidence_proxy_peer_required"})


def _account_id(login: str) -> str:
    digest = hashlib.sha256(login.strip().lower().encode("utf-8")).hexdigest()[:24]
    return f"tailscale:{digest}"


def _prompt_from_messages(messages: Iterable[MobileAgentMessageIn]) -> str:
    sections: list[str] = [
        "You are serving the authenticated Kipnerter mobile assistant conversation below.",
        "Preserve the supplied conversation context. Answer the latest user request directly.",
    ]
    for message in messages:
        sections.append(f"[{message.role.upper()}]\n{message.content}")
    return "\n\n".join(sections)


def _requested_hermes_model(alias: str) -> Optional[str]:
    normalized = alias.strip()
    if normalized.lower() in {"", "auto", "agent:auto", "hermes-agent", "fleet-auto"}:
        return None
    if os.getenv("KIPNERTER_AGENT_ALLOW_MODEL_OVERRIDE", "0").strip().lower() not in {"1", "true", "yes"}:
        return None
    return normalized


def _agent_timeout() -> int:
    try:
        value = int(os.getenv("KIPNERTER_AGENT_TIMEOUT", "300"))
    except ValueError:
        value = 300
    return max(30, min(value, 900))


def _run_hermes(
    prompt: str,
    *,
    timeout: int,
    model: Optional[str],
    provider: str,
) -> dict[str, Any]:
    # Import lazily so API startup and contract tests do not require the Hermes
    # executable. The executor itself remains server-side and receives its own
    # claim-scoped router credentials; no executor token is ever sent to iOS.
    from .agents.hermes_agent_adapter import run_hermes

    return run_hermes(prompt, timeout=timeout, model=model, provider=provider)


def _mobile_agent_failure_code(result: dict[str, Any]) -> str:
    """Map known fleet-admission failures to stable mobile-safe error codes."""
    diagnostic = "\n".join(
        str(result.get(key) or "") for key in ("output", "stderr")
    ).lower()
    projection_markers = (
        "runtime_projection_unavailable",
        "signed assistx runtime projection is not configured",
        "runtime projection approval evidence is expired",
    )
    if any(marker in diagnostic for marker in projection_markers):
        return "runtime_projection_unavailable"
    if result.get("error") == "executor_task_token_missing" or any(marker in diagnostic for marker in (
        "executor_task_token_missing", "invalid executor bootstrap token",
        "executor token must contain three segments", "executor token expired",
        "executor token invalid", "invalid executor token",
    )):
        return "executor_authentication_failed"
    return str(result.get("error") or "hermes_execution_failed")[:240]


def _openai_response(output: str, model: str, session_id: str) -> dict[str, Any]:
    return {
        "id": session_id,
        "object": "chat.completion",
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": output},
                "finish_reason": "stop",
            }
        ],
    }


def _sse_chunks(output: str, model: str, session_id: str, chunk_size: int = 256):
    for offset in range(0, len(output), chunk_size):
        payload = {
            "id": session_id,
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": {"content": output[offset : offset + chunk_size]},
                    "finish_reason": None,
                }
            ],
        }
        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
    yield "data: [DONE]\n\n"



_DEFAULT_MOBILE_HANDLE_SECRET_FILE = "/run/secrets/kipnerter_mobile_model_handle"


def _configured_mobile_handle_secret() -> str:
    """Use explicit environment configuration or a private mounted secret file.

    Do not create or rotate a key on read. Missing, insecure, or malformed
    files leave model handles unavailable rather than minting unstable IDs.
    """
    configured = os.getenv("KIPNERTER_MOBILE_MODEL_HANDLE_SECRET", "").strip()
    if configured:
        return configured
    path = os.getenv("KIPNERTER_MOBILE_MODEL_HANDLE_SECRET_FILE", _DEFAULT_MOBILE_HANDLE_SECRET_FILE).strip()
    if not path or not os.path.isabs(path):
        return ""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as handle:
            metadata = os.fstat(handle.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077:
                return ""
            if not 1 <= metadata.st_size <= 4096:
                return ""
            raw = handle.read(4097)
            if len(raw) > 4096:
                return ""
            secret = raw.decode("utf-8").strip()
            return secret if len(secret) >= 32 and not any(ch.isspace() or ord(ch) < 33 for ch in secret) else ""
    except (OSError, UnicodeError):
        return ""


def _mobile_model_handle(
    model: dict[str, Any],
    *,
    secret: str | None = None,
) -> str | None:
    """Derive a stable opaque mobile handle from admitted artifact identity.

    Handles are keyed so a public/known artifact fingerprint cannot be mapped to
    the mobile identifier by an offline dictionary. The version prefix gives us
    an explicit future rotation/migration boundary. Physical node/runtime/route
    identity is deliberately excluded so replica movement does not change the
    handle.
    """

    fingerprint = str(model.get("artifact_fingerprint") or "").strip().lower()
    if not fingerprint:
        return None
    handle_secret = (
        secret
        if secret is not None
        else _configured_mobile_handle_secret()
    ).strip()
    if not handle_secret:
        return None
    digest = hmac.new(
        handle_secret.encode("utf-8"),
        ("assistx-mobile-model-handle-v1\0" + fingerprint).encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    return f"model:v1:{digest}"


def _mobile_model_display_name(value: Any) -> str:
    # Artifact aliases sometimes originate from a local filename rather than
    # a presentation label. Never disclose the parent directory to a phone.
    name = str(value or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    if name.lower().endswith(".gguf"):
        name = name[:-5].strip()
    return name[:160] if name not in {"", ".", ".."} else "Fleet model"


def _sanitize_runtime_projection_for_mobile(
    projection: dict[str, Any],
    *,
    handle_secret: str | None = None,
) -> dict[str, Any]:
    """Return the minimum fleet/model metadata useful to an authenticated phone.

    The authoritative runtime projection contains internal routing coordinates,
    runtime/model instance identifiers, artifact fingerprints, and network access
    paths. Those stay server-side. Mobile receives opaque runtime/model handles,
    presentation names, readiness, and coarse capabilities only.
    """

    runtimes: list[dict[str, Any]] = []
    model_total = 0
    agent_total = 0
    code_total = 0
    model_accumulators: dict[str, dict[str, Any]] = {}

    for provider in projection.get("providers") or []:
        if not isinstance(provider, dict) or provider.get("enabled") is False:
            continue
        models = [
            item
            for item in (provider.get("models") or [])
            if isinstance(item, dict)
        ]
        if not models:
            continue

        node_id = str(provider.get("node_id") or "")
        runtime_instance_id = str(provider.get("runtime_instance_id") or "")
        runtime_name = str(provider.get("name") or "")
        opaque_seed = "|".join((node_id, runtime_instance_id, runtime_name))
        opaque_id = hashlib.sha256(opaque_seed.encode("utf-8")).hexdigest()[:20]
        opaque_runtime_id = f"runtime:{opaque_id}"

        agent_capable = bool(provider.get("allow_agent_runtime")) or any(
            bool(model.get("allow_agent_runtime")) for model in models
        )
        code_capable = bool(provider.get("allow_code_execution")) or any(
            bool(model.get("allow_code_execution")) for model in models
        )
        capabilities = sorted(
            {
                str(capability)
                for model in models
                for capability in (model.get("capabilities") or [])
                if str(capability).strip()
            }
        )
        runtime_kind = str(
            provider.get("runtime_kind") or provider.get("type") or "runtime"
        ).strip() or "runtime"

        runtimes.append(
            {
                "runtime_id": opaque_runtime_id,
                "kind": runtime_kind,
                "model_count": len(models),
                "agent_capable": agent_capable,
                "code_execution_capable": code_capable,
                "capabilities": capabilities,
            }
        )

        for model in models:
            handle = _mobile_model_handle(model, secret=handle_secret)
            if handle is None:
                # A signed production projection should already contain complete
                # artifact identity. If an older/incomplete record slips through,
                # keep aggregate visibility but do not mint an unstable handle.
                continue
            display_name = _mobile_model_display_name(model.get("alias"))
            if not display_name:
                continue
            accumulator = model_accumulators.setdefault(
                handle,
                {
                    "display_names": set(),
                    "capabilities": set(),
                    "runtime_ids": set(),
                    "agent_capable": False,
                    "code_execution_capable": False,
                },
            )
            accumulator["display_names"].add(display_name)
            accumulator["capabilities"].update(
                str(capability)
                for capability in (model.get("capabilities") or [])
                if str(capability).strip()
            )
            accumulator["runtime_ids"].add(opaque_runtime_id)
            accumulator["agent_capable"] = bool(
                accumulator["agent_capable"]
                or provider.get("allow_agent_runtime")
                or model.get("allow_agent_runtime")
            )
            accumulator["code_execution_capable"] = bool(
                accumulator["code_execution_capable"]
                or provider.get("allow_code_execution")
                or model.get("allow_code_execution")
            )

        model_total += len(models)
        agent_total += int(agent_capable)
        code_total += int(code_capable)

    mobile_models: list[dict[str, Any]] = []
    for handle, accumulator in model_accumulators.items():
        display_name = sorted(
            accumulator["display_names"],
            key=lambda value: value.casefold(),
        )[0]
        mobile_models.append(
            {
                "model_handle": handle,
                "display_name": display_name,
                "state": "ready",
                "ready_runtime_count": len(accumulator["runtime_ids"]),
                "agent_capable": bool(accumulator["agent_capable"]),
                "code_execution_capable": bool(
                    accumulator["code_execution_capable"]
                ),
                "capabilities": sorted(accumulator["capabilities"]),
            }
        )

    runtimes.sort(key=lambda item: (item["kind"], item["runtime_id"]))
    mobile_models.sort(
        key=lambda item: (
            item["display_name"].casefold(),
            item["model_handle"],
        )
    )
    runtime_total = len(runtimes)
    return {
        "schema_version": "2",
        "source": "assistx-runtime-projection",
        "generated_at_ms": projection.get("generated_at_ms"),
        "expires_at_ms": projection.get("expires_at_ms"),
        "fleet_runtime_count": runtime_total,
        "fleet_model_count": model_total,
        "fleet_unique_model_count": len(mobile_models),
        "agent_runtime_count": agent_total,
        "code_runtime_count": code_total,
        "agent_auto_available": agent_total > 0,
        "models": mobile_models,
        "runtimes": runtimes,
    }


def _unavailable_mobile_runtime_catalog() -> dict[str, Any]:
    """Represent an expected fail-closed projection state without transport ambiguity.

    This is deliberately not a stale projection and carries no backend detail.
    The phone can keep Agent Auto selected while showing it as temporarily
    unavailable, but it still has zero approved runtimes to execute against.
    """
    return {
        "schema_version": "2",
        "source": "assistx-runtime-projection",
        "generated_at_ms": None,
        "expires_at_ms": None,
        "fleet_runtime_count": 0,
        "fleet_model_count": 0,
        "fleet_unique_model_count": 0,
        "agent_runtime_count": 0,
        "code_runtime_count": 0,
        "agent_auto_available": False,
        "models": [],
        "runtimes": [],
    }


def _current_runtime_projection() -> dict[str, Any]:
    from .api import _neo
    from .runtime_projection_v2 import build_runtime_projection

    try:
        ttl_seconds = int(
            os.getenv("ASSISTX_RUNTIME_PROJECTION_TTL_SECONDS", "900")
        )
    except ValueError:
        ttl_seconds = 900
    return build_runtime_projection(
        _neo,
        ttl_seconds=max(30, min(ttl_seconds, 3600)),
    )


def _mobile_runtime_catalog() -> dict[str, Any]:
    return _sanitize_runtime_projection_for_mobile(_current_runtime_projection())


def _resolve_mobile_model_handle(
    projection: dict[str, Any],
    model_handle: str,
    *,
    handle_secret: str | None = None,
) -> dict[str, Any] | None:
    """Resolve one opaque handle against the *current* admitted projection.

    The returned artifact fingerprint is internal-only and is never serialized
    to the phone. A stale projection or missing/rotated handle fails closed.
    """

    now_ms = int(time.time() * 1000)
    try:
        expires_at_ms = int(projection.get("expires_at_ms") or 0)
    except (TypeError, ValueError):
        return None
    if expires_at_ms <= now_ms:
        return None

    matches: list[dict[str, Any]] = []
    for provider in projection.get("providers") or []:
        if not isinstance(provider, dict) or provider.get("enabled") is False:
            continue
        for model in provider.get("models") or []:
            if not isinstance(model, dict):
                continue
            candidate_handle = _mobile_model_handle(
                model,
                secret=handle_secret,
            )
            if candidate_handle != model_handle:
                continue
            fingerprint = str(model.get("artifact_fingerprint") or "").strip()
            if not fingerprint:
                continue
            matches.append(
                {
                    "artifact_fingerprint": fingerprint,
                    "display_name": _mobile_model_display_name(model.get("alias")),
                    "capabilities": {
                        str(value)
                        for value in (model.get("capabilities") or [])
                        if str(value).strip()
                    },
                }
            )

    if not matches:
        return None
    fingerprints = {item["artifact_fingerprint"] for item in matches}
    if len(fingerprints) != 1:
        # A keyed-handle collision or inconsistent projection must never choose
        # a physical route ambiguously.
        return None
    names = sorted(
        {item["display_name"] for item in matches if item["display_name"]},
        key=str.casefold,
    )
    capabilities = sorted(
        {
            capability
            for item in matches
            for capability in item["capabilities"]
        }
    )
    return {
        "model_handle": model_handle,
        "artifact_fingerprint": next(iter(fingerprints)),
        "display_name": names[0] if names else "Fleet model",
        "ready_runtime_count": len(matches),
        "capabilities": capabilities,
    }


def _mobile_router_config() -> tuple[str, str]:
    base_url = os.getenv("FLEET_ROUTER_URL", "").strip().rstrip("/")
    token = os.getenv("FLEET_ROUTER_BEARER_TOKEN", "").strip()
    if not base_url or not token:
        raise RuntimeError("mobile fleet-model router is not configured")
    return base_url, token


def _mobile_router_failure(status_code: int) -> HTTPException:
    """Distinguish upstream authority and deadline failures without exposing details."""
    code = {
        401: "fleet_model_authority_unavailable",
        403: "fleet_model_authority_unavailable",
        504: "fleet_model_deadline_exceeded",
    }.get(status_code, "fleet_model_unavailable")
    return HTTPException(status_code=503, detail={"error": code})


def _mobile_model_router_payload(
    body: MobileModelChatIn,
    resolved: dict[str, Any],
    *,
    mobile_request_id: str | None = None,
) -> dict[str, Any]:
    metadata = {
        "assistx_source": True,
        "privacy": "local_only",
        "local_only": True,
        "assistx_mobile_model_handle": body.model_handle,
        "assistx_artifact_fingerprint": resolved["artifact_fingerprint"],
    }
    if mobile_request_id:
        metadata["assistx_mobile_request_id"] = mobile_request_id
    return {
        "model": "auto/local",
        "messages": [
            message.model_dump()
            for message in body.messages
        ],
        "temperature": body.temperature,
        "max_tokens": body.max_tokens,
        "stream": body.stream,
        "local_only": True,
        "allow_cloud": False,
        "metadata": metadata,
    }


def _sanitize_router_completion(
    payload: dict[str, Any],
    model_handle: str,
) -> dict[str, Any]:
    """Keep OpenAI response semantics without leaking backend coordinates."""

    sanitized: dict[str, Any] = {
        "id": str(payload.get("id") or "kipnerter-fleet-model"),
        "object": str(payload.get("object") or "chat.completion"),
        "model": model_handle,
        "choices": payload.get("choices") if isinstance(payload.get("choices"), list) else [],
    }
    if isinstance(payload.get("created"), (int, float)):
        sanitized["created"] = payload["created"]
    if isinstance(payload.get("usage"), dict):
        sanitized["usage"] = payload["usage"]
    return sanitized


async def _sanitized_router_stream(
    response: httpx.Response,
    stream_context: Any,
    client: httpx.AsyncClient,
    model_handle: str,
):
    try:
        async for line in response.aiter_lines():
            if not line:
                yield "\n"
                continue
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                yield "data: [DONE]\n\n"
                continue
            try:
                payload = json.loads(data)
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            yield (
                "data: "
                + json.dumps(
                    _sanitize_router_completion(payload, model_handle),
                    ensure_ascii=False,
                )
                + "\n\n"
            )
    finally:
        await stream_context.__aexit__(None, None, None)
        await client.aclose()


def register_mobile_agent_routes(
    router: APIRouter, auth_dependency: Callable[..., str],
    *, fleet_evidence_factory: Callable[..., Any] | None = None,
) -> None:
    def mobile_auth(
        request: Request,
        credentials: HTTPBasicCredentials | None = Depends(_mobile_security),
    ) -> str:
        """Authenticate the mobile boundary without sharing executor identity state.

        Tailscale Serve is authoritative for Agent Auto and injects the canonical
        identity header. If no Tailnet identity is present, preserve the existing
        operator Basic-auth dependency as the explicit legacy fallback.
        """

        identity = _tailnet_identity(request)
        if identity is not None:
            return identity[0]
        return auth_dependency(request, credentials)

    @router.get("/api/v1/auth/whoami", tags=["kipnerter-mobile"])
    def tailnet_whoami(
        request: Request,
        user: str = Depends(mobile_auth),
    ) -> dict[str, Any]:
        identity = _tailnet_identity(request)
        if identity is None:
            # A legacy Basic-authenticated operator may reach this route, but it
            # is intentionally not represented to the app as Tailnet SSO.
            return {
                "authenticated": False,
                "provider": "legacy",
                "login": user,
                "display_name": user,
                "account_id": f"legacy:{user}",
                "session_expires_at": None,
            }

        login, display_name = identity
        return {
            "authenticated": True,
            "provider": "tailscale",
            "login": login,
            "display_name": display_name,
            "account_id": _account_id(login),
            "session_expires_at": None,
        }

    def trace_surface_enabled(*, receipts=False):
        if (os.getenv("KIPNERTER_GATEWAY_TRACE_SURFACE", "0") != "1"
                or (receipts and os.getenv("KIPNERTER_MOBILE_GRAPH_RECEIPTS", "0") != "1")):
            raise HTTPException(status_code=404, detail="Trace surface unavailable",
                                headers={"Cache-Control": "private, no-store"})

    def trace_identity(request: Request):
        try:
            _require_evidence_peer(request)
            return _tailnet_identity(request)
        except HTTPException as exc:
            # Never cache identity failures from this privileged surface.
            raise HTTPException(status_code=exc.status_code, detail="Trace access denied",
                                headers={"Cache-Control": "private, no-store"}) from None

    def trace_operator_account(request: Request) -> str:
        # Fleet-wide metadata is a separate privileged scope, not implied by
        # permission to chat. The deployment must explicitly grant this scope.
        trace_surface_enabled()
        identity = trace_identity(request)
        allowed = {item.strip().lower() for item in
                   os.getenv("KIPNERTER_TRACE_OPERATOR_LOGINS", "").split(",")
                   if item.strip()}
        if identity is None or identity[0].strip().lower() not in allowed:
            raise HTTPException(status_code=403, detail="Trace operator access required",
                                headers={"Cache-Control": "private, no-store"})
        return _account_id(identity[0])

    @router.get("/api/v1/traces", tags=["kipnerter-mobile"])
    def mobile_trace_index(request: Request):
        from .mobile_trace_projection import read_index
        account = trace_operator_account(request)
        try:
            result = read_index(account)
        except Exception:
            raise HTTPException(status_code=503, detail="Trace index unavailable",
                                headers={"Cache-Control": "private, no-store"})
        if trace_operator_account(request) != account:
            raise HTTPException(status_code=403, detail="Trace identity changed",
                                headers={"Cache-Control": "private, no-store"})
        return JSONResponse(content=result, headers={"Cache-Control": "private, no-store"})

    @router.get("/api/v1/traces/timeline", tags=["kipnerter-mobile"])
    def mobile_trace_timeline(request: Request, correlation_id: str):
        from .mobile_trace_projection import read_timeline, valid_id
        account = trace_operator_account(request)
        if not valid_id(correlation_id):
            raise HTTPException(status_code=422, detail="Invalid trace identifier",
                                headers={"Cache-Control": "private, no-store"})
        try:
            result = read_timeline(correlation_id, account)
        except Exception:
            raise HTTPException(status_code=503, detail="Trace timeline unavailable",
                                headers={"Cache-Control": "private, no-store"})
        if trace_operator_account(request) != account:
            raise HTTPException(status_code=403, detail="Trace identity changed",
                                headers={"Cache-Control": "private, no-store"})
        if result is None:
            raise HTTPException(status_code=404, detail="Trace unavailable",
                                headers={"Cache-Control": "private, no-store"})
        return JSONResponse(content=result, headers={"Cache-Control": "private, no-store"})

    @router.get("/api/v1/traces/execution-accounting", tags=["kipnerter-mobile"])
    def mobile_execution_accounting(request: Request):
        from .execution_receipt_selection import read_selected, parse_selection
        no_cache = {"Cache-Control": "private, no-store"}

        def authorize():
            if os.getenv("KIPNERTER_EXECUTION_ACCOUNTING_ENABLED", "0") != "1":
                raise HTTPException(status_code=404, detail="Execution accounting unavailable", headers=no_cache)
            # Direct receipt access has its own independent enable switch.
            trace_surface_enabled(receipts=True)
            return trace_operator_account(request)

        account = authorize()
        try:
            pairs = list(request.query_params.multi_items())
            if len(pairs) > 2 or len({key for key, _ in pairs}) != len(pairs):
                raise ValueError("invalid selection")
            values = dict(pairs)
            if set(values) - {"mobile_ids", "specialist_ids"}:
                raise ValueError("invalid selection")
            mobile, specialist = parse_selection(values.get("mobile_ids", ""), values.get("specialist_ids", ""))
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid accounting selection", headers=no_cache) from None
        try:
            result = read_selected(account, mobile, specialist)
        except Exception:
            # Missing, foreign, malformed or unavailable graph data share one
            # response; never disclose which selected ID belongs to another user.
            if authorize() != account:
                raise HTTPException(status_code=403, detail="Trace identity changed", headers=no_cache)
            raise HTTPException(status_code=503, detail="Execution accounting unavailable", headers=no_cache) from None
        if authorize() != account:
            raise HTTPException(status_code=403, detail="Trace identity changed", headers=no_cache)
        return JSONResponse(content=result, headers=no_cache)

    @router.get("/api/v1/model/inference-receipt", tags=["kipnerter-mobile"])
    def mobile_inference_receipt(request: Request, request_id: str):
        trace_surface_enabled(receipts=True)
        from . import mobile_inference_receipts as receipts
        identity = trace_identity(request)
        no_cache = {"Cache-Control": "private, no-store"}
        if identity is None:
            raise HTTPException(status_code=403, detail="Account access required", headers=no_cache)
        account = _account_id(identity[0])
        if not receipts.valid_request_id(request_id):
            raise HTTPException(status_code=422, detail="Invalid request identifier", headers=no_cache)
        try:
            result = receipts.read(request_id, account)
        except Exception:
            raise HTTPException(status_code=503, detail="Receipt unavailable", headers=no_cache)
        trace_surface_enabled(receipts=True)
        confirmed = trace_identity(request)
        if confirmed is None or _account_id(confirmed[0]) != account:
            raise HTTPException(status_code=403, detail="Identity changed", headers=no_cache)
        if result is None:
            raise HTTPException(status_code=404, detail="Receipt unavailable", headers=no_cache)
        return JSONResponse(content=result, headers=no_cache)

    @router.get("/api/v1/runtime/catalog", tags=["kipnerter-mobile"])
    def mobile_runtime_catalog(
        request: Request,
        user: str = Depends(mobile_auth),
    ) -> dict[str, Any]:
        # Re-evaluate Tailnet identity so an allowlist change cannot be bypassed
        # after dependency resolution. Legacy Basic auth remains an operator-only
        # fallback exactly as it is for whoami/chat.
        _tailnet_identity(request)
        try:
            return _mobile_runtime_catalog()
        except Exception as exc:
            # Projection expiry or signing unavailability is an expected
            # fail-closed admission state, not a broken mobile transport.
            # Return a sanitized zero-runtime catalog so clients can represent
            # the degraded state without ever treating stale runtimes as usable.
            # Both approval/expiry and v2 signer failures raise the canonical
            # RuntimeProjectionBlocked. Do not import a non-existent v2 exception:
            # that used to turn a deliberately fail-closed catalog into HTTP 500.
            from .runtime_projection import RuntimeProjectionBlocked

            if isinstance(exc, RuntimeProjectionBlocked):
                return _unavailable_mobile_runtime_catalog()
            raise HTTPException(
                status_code=503,
                detail={"error": "runtime_catalog_unavailable"},
            ) from exc

    @router.get("/api/v1/agent/harness-targets", tags=["kipnerter-mobile"])
    def mobile_harness_targets(request: Request):
        # Deliberately separate from legacy Basic authentication and the
        # artifact-only direct catalog. No dispatch authority is issued here.
        headers = {"Cache-Control": "private, no-store"}

        def authorize():
            try:
                _require_evidence_peer(request)
                identity = _tailnet_identity(request)
                allowed = {value.strip().lower() for value in
                           os.getenv("KIPNERTER_HARNESS_ALLOWED_LOGINS", "").split(",")
                           if value.strip()}
                if identity is None or identity[0].strip().lower() not in allowed:
                    raise HTTPException(status_code=403)
                return _account_id(identity[0])
            except HTTPException:
                raise HTTPException(status_code=403, detail="Harness catalog access denied",
                                    headers=headers) from None

        if os.getenv("KIPNERTER_MOBILE_HARNESS_CATALOG", "0") != "1":
            raise HTTPException(status_code=404, detail="Harness catalog unavailable",
                                headers=headers)
        account = authorize()
        try:
            from .mobile_harness_targets import candidates, public_candidate
            projection = _current_runtime_projection()
            if projection.get("schema_version") != "2":
                raise ValueError("canonical projection required")
            targets = candidates(projection, handle_secret=_configured_mobile_handle_secret())
            # Fixed policy labels, never raw provider routing coordinates.
            labels = {
                "local/inkling-2-mini": ("Inkling 2 Mini", "X1-370"),
                "local/qwen4-35b-a3b": ("Qwen4 35B A3B", "X1-370"),
                "local/qwen4-35b-a3b-strata": ("Qwen4 35B Strata Balanced", "X1-370"),
                "local/qwen4-35b-a3b-strata-compact": ("Qwen4 35B Strata Compact", "X1-370"),
                "local/xwing-qwen4-35b-a3b-strata-compact": ("Qwen4 35B Strata Compact", "X-Wing"),
                "local/xwing-inkling-2-mini": ("Inkling 2 Mini", "X-Wing"),
                "local/deathstar-lfm3-omni-2b-q8": ("LFM3 Omni 2B", "Deathstar"),
                "local/macbook-air-lfm3-omni-2b": ("LFM3 Omni 2B", "MacBook Air"),
            }
            rows = []
            for target in targets:
                name, host = labels[target.endpoint.alias]
                rows.append({**public_candidate(target), "display_name": name,
                             "host_label": host})
            result = {
                "schema_version": "1",
                "source": "assistx-core-harness-candidates",
                "account_id": account,
                "generated_at_ms": projection["generated_at_ms"],
                "expires_at_ms": projection["expires_at_ms"],
                "targets": rows,
            }
        except Exception:
            raise HTTPException(status_code=503, detail="Harness catalog unavailable",
                                headers=headers) from None
        if (os.getenv("KIPNERTER_MOBILE_HARNESS_CATALOG", "0") != "1"
                or authorize() != account):
            raise HTTPException(status_code=403, detail="Harness catalog access denied",
                                headers=headers)
        if result["expires_at_ms"] <= int(time.time() * 1000):
            raise HTTPException(status_code=503, detail="Harness catalog unavailable",
                                headers=headers)
        return JSONResponse(content=result, headers=headers)

    def native_turn_owner(request: Request):
        from .owner_identity import authenticated_owner, owner_required
        headers = {"Cache-Control": "private, no-store"}
        if os.getenv("KIPNERTER_MOBILE_HARNESS_TURNS", "0") != "1" or not owner_required():
            raise HTTPException(status_code=404, detail="Harness turns unavailable", headers=headers)
        try:
            _require_evidence_peer(request)
            identity = _tailnet_identity(request)
            allowed = {v.strip().lower() for v in
                       os.getenv("KIPNERTER_HARNESS_ALLOWED_LOGINS", "").split(",") if v.strip()}
            if identity is None or identity[0].strip().lower() not in allowed:
                raise ValueError("harness scope required")
            # Establish the ASGI principal only after the evidence-peer check,
            # canonical Tailscale login validation and explicit harness allowlist.
            # Never copy an owner from request JSON or an arbitrary client header.
            state = request.scope.setdefault("state", {})
            if not isinstance(state, dict):
                raise ValueError("verified gateway owner state unavailable")
            verified = {
                "owner_issuer": "tailscale",
                "owner_subject": identity[0],
                "authenticated": True,
            }
            existing = state.get("verified_owner")
            if existing is not None and existing != verified:
                raise ValueError("verified gateway owner conflicts with Tailnet identity")
            state["verified_owner"] = verified
            return authenticated_owner(request.scope, identity[0])
        except (HTTPException, ValueError):
            raise HTTPException(status_code=403, detail="Harness turn access denied", headers=headers) from None

    def native_turn_store():
        if fleet_evidence_factory is None:
            raise HTTPException(status_code=503, detail="Harness turn store unavailable",
                                headers={"Cache-Control": "private, no-store"})
        return fleet_evidence_factory()

    @router.post("/api/v1/agent/harness-turns", tags=["kipnerter-mobile"])
    async def mobile_submit_harness_turn(request: Request):
        from .mobile_harness_turns import TurnConflict, submit_turn, validate_wire
        headers = {"Cache-Control": "private, no-store"}
        owner = native_turn_owner(request)
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 65536:
                raise HTTPException(status_code=413, detail="Native turn too large", headers=headers)
            raw.extend(chunk)
        def unique(pairs):
            out = {}
            for key, value in pairs:
                if key in out:
                    raise ValueError("duplicate field")
                out[key] = value
            return out
        try:
            wire = validate_wire(json.loads(raw, object_pairs_hook=unique))
        except (ValueError, UnicodeError, RecursionError):
            raise HTTPException(status_code=422, detail="Invalid native turn", headers=headers) from None
        def submit():
            neo = native_turn_store()
            try:
                return submit_turn(neo, owner=owner, wire=wire,
                    projection_loader=_current_runtime_projection,
                    secret=_configured_mobile_handle_secret(),
                    agent_id=os.getenv("FLEET_EXECUTOR_AGENT_ID", "fleet-executor").strip(),
                    authorize=lambda: native_turn_owner(request))
            finally:
                neo.close()
        try:
            result = await asyncio.to_thread(submit)
        except HTTPException:
            raise
        except PermissionError:
            raise HTTPException(status_code=403, detail="Harness turn access denied", headers=headers) from None
        except TurnConflict:
            raise HTTPException(status_code=409, detail="Native turn conflict", headers=headers) from None
        except Exception:
            # An acknowledgement may have been lost. Observe the same turn ID;
            # this response must not encourage resubmission under a new ID.
            raise HTTPException(status_code=503, detail="Native turn unconfirmed; observe existing turn",
                                headers=headers) from None
        if native_turn_owner(request) != owner:
            raise HTTPException(status_code=403, detail="Harness turn access denied", headers=headers)
        return JSONResponse(content={"schema_version":"1", "account_id":_account_id(owner["owner_subject"]),
                                     **result}, status_code=202, headers=headers)

    @router.get("/api/v1/agent/harness-turns/{turn_id}", tags=["kipnerter-mobile"])
    def mobile_observe_harness_turn(turn_id: str, request: Request):
        from .mobile_harness_turns import observe_turn
        headers = {"Cache-Control": "private, no-store"}
        owner = native_turn_owner(request)
        import re
        if not re.fullmatch(r"[0-9a-f]{32}", turn_id):
            raise HTTPException(status_code=404, detail="Native turn unavailable", headers=headers)
        try:
            neo = native_turn_store()
            try:
                result = observe_turn(neo, owner=owner, turn_id=turn_id,
                    secret=_configured_mobile_handle_secret(),
                    agent_id=os.getenv("FLEET_EXECUTOR_AGENT_ID", "fleet-executor").strip())
            finally:
                neo.close()
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=503, detail="Native turn observation unavailable", headers=headers) from None
        if native_turn_owner(request) != owner:
            raise HTTPException(status_code=403, detail="Harness turn access denied", headers=headers)
        if result is None:
            raise HTTPException(status_code=404, detail="Native turn unavailable", headers=headers)
        return JSONResponse(content={"schema_version":"1", "account_id":_account_id(owner["owner_subject"]),
                                     **result}, headers=headers)

    @router.post("/api/v1/model/chat/completions", tags=["kipnerter-mobile"])
    async def mobile_model_chat(
        body: MobileModelChatIn,
        request: Request,
        user: str = Depends(mobile_auth),
    ):
        identity = _tailnet_identity(request)

        try:
            projection = _current_runtime_projection()
            resolved = _resolve_mobile_model_handle(
                projection,
                body.model_handle,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail={"error": "runtime_projection_unavailable"},
            ) from exc
        if resolved is None:
            raise HTTPException(
                status_code=409,
                detail={"error": "model_handle_not_ready"},
            )

        try:
            router_url, router_token = _mobile_router_config()
        except RuntimeError as exc:
            raise HTTPException(
                status_code=503,
                detail={"error": "fleet_model_router_unavailable"},
            ) from exc

        mobile_request_id = f"kmr:{uuid.uuid4().hex}"
        receipt_account = None
        if (not body.stream and identity is not None
                and os.getenv("KIPNERTER_GATEWAY_TRACE_SURFACE", "0") == "1"
                and os.getenv("KIPNERTER_MOBILE_GRAPH_RECEIPTS", "") == "1"):
            _require_evidence_peer(request)
            from . import mobile_inference_receipts as receipts
            receipt_account = _account_id(identity[0])
            try:
                await asyncio.to_thread(receipts.start, mobile_request_id, receipt_account, body.model_handle)
            except Exception:
                raise HTTPException(status_code=503, detail={"error": "receipt_start_unavailable"},
                                    headers={"Cache-Control": "no-store"})

        async def finish_receipt(decoded=None):
            if receipt_account is None:
                return "not_recorded"
            from . import mobile_inference_receipts as receipts
            try:
                attribution = None
                if isinstance(decoded, dict) and isinstance(resolved.get("artifact_fingerprint"), str):
                    attribution = receipts.validated_attribution(
                        decoded.get("mobile_execution_attribution"), mobile_request_id,
                        body.model_handle, resolved["artifact_fingerprint"])
                    if attribution is not None and decoded.get("model") != attribution["provider_model"]:
                        attribution = None
                if attribution is not None:
                    return await asyncio.to_thread(receipts.finish, mobile_request_id, receipt_account,
                                                   decoded, attribution=attribution)
                return await asyncio.to_thread(receipts.finish, mobile_request_id, receipt_account, decoded)
            except Exception:
                # Never turn a delivered completion into an automatic retry.
                return "unavailable"

        async def confirm_receipt_identity():
            if receipt_account is None:
                return
            try:
                trace_surface_enabled(receipts=True)
                confirmed = trace_identity(request)
                if confirmed is None or _account_id(confirmed[0]) != receipt_account:
                    raise HTTPException(status_code=403, detail="Inference identity changed",
                                        headers={"Cache-Control": "private, no-store"})
            except HTTPException:
                await finish_receipt()
                raise

        payload = _mobile_model_router_payload(
            body,
            resolved,
            mobile_request_id=mobile_request_id,
        )
        await confirm_receipt_identity()
        response_headers = {
            "Cache-Control": "no-store",
            "X-Kipnerter-Model-Authority": "assistx-runtime-projection",
            "X-Kipnerter-Model-Request-ID": mobile_request_id,
        }
        headers = {
            "Authorization": f"Bearer {router_token}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if body.stream else "application/json",
        }
        client = httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=5.0))
        endpoint = f"{router_url}/v1/chat/completions"

        if not body.stream:
            try:
                response = await client.post(endpoint, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                await client.aclose()
                await finish_receipt()
                raise HTTPException(
                    status_code=503,
                    detail={"error": "fleet_model_unavailable"},
                ) from exc
            try:
                if response.status_code >= 400:
                    await finish_receipt()
                    raise _mobile_router_failure(response.status_code)
                try:
                    decoded = response.json()
                except ValueError:
                    decoded = None
                if not isinstance(decoded, dict):
                    await finish_receipt()
                    raise HTTPException(
                        status_code=502,
                        detail={"error": "invalid_fleet_model_response"},
                    )
                response_headers["X-Kipnerter-Trace-Receipt"] = await finish_receipt(decoded)
                # Do not publish the completion to an account revoked during execution.
                if receipt_account is not None:
                    trace_surface_enabled(receipts=True)
                    confirmed = trace_identity(request)
                    if confirmed is None or _account_id(confirmed[0]) != receipt_account:
                        raise HTTPException(status_code=403, detail="Inference identity changed",
                                            headers={"Cache-Control": "private, no-store"})
                return JSONResponse(
                    content=_sanitize_router_completion(
                        decoded,
                        body.model_handle,
                    ),
                    headers=response_headers,
                )
            finally:
                await client.aclose()

        stream_context = client.stream(
            "POST",
            endpoint,
            headers=headers,
            json=payload,
        )
        try:
            response = await stream_context.__aenter__()
        except httpx.HTTPError as exc:
            await client.aclose()
            raise HTTPException(
                status_code=503,
                detail={"error": "fleet_model_unavailable"},
            ) from exc
        if response.status_code >= 400:
            await response.aread()
            await stream_context.__aexit__(None, None, None)
            await client.aclose()
            raise _mobile_router_failure(response.status_code)
        return StreamingResponse(
            _sanitized_router_stream(
                response,
                stream_context,
                client,
                body.model_handle,
            ),
            media_type="text/event-stream",
            headers=response_headers,
        )

    @router.get("/api/v1/agent/capabilities", tags=["kipnerter-mobile"])
    def mobile_agent_capabilities(
        request: Request,
        user: str = Depends(mobile_auth),
    ):
        if _tailnet_identity(request) is None:
            raise HTTPException(status_code=403, detail={"error": "tailnet_identity_required"})
        _require_evidence_peer(request)
        from .mobile_agent_evidence import capability_profile
        return JSONResponse(
            content=capability_profile(evidence_configured=fleet_evidence_factory is not None),
            headers={"Cache-Control": "no-store"},
        )

    @router.post("/api/v1/agent/chat/completions", tags=["kipnerter-mobile"])
    async def mobile_agent_chat(
        body: MobileAgentChatIn,
        request: Request,
        user: str = Depends(mobile_auth),
        x_hermes_session_id: str | None = Header(default=None),
        x_hermes_session_key: str | None = Header(default=None),
    ):
        # If this request authenticated through the trusted Tailscale header,
        # enforce the optional Kipnerter login allowlist here as well. Basic
        # auth remains available as an explicit legacy operator fallback.
        _tailnet_identity(request)

        # Only the explicitly allowlisted Tailnet identity can access the
        # aggregate fleet tool. Legacy Basic and generic chat remain unchanged.
        from .mobile_agent_evidence import (
            is_fleet_status, fleet_status, render_fleet_status,
            is_inference_status, inference_status, render_inference_status,
            is_gateway_status, gateway_health, render_gateway_health,
            is_workflow_status, workflow_status, render_workflow_status,
            is_handbook_query, render_handbook,
        )
        fleet_intent = is_fleet_status(body.messages)
        inference_intent = is_inference_status(body.messages)
        gateway_intent = is_gateway_status(body.messages)
        workflow_intent = is_workflow_status(body.messages)
        handbook_intent = is_handbook_query(body.messages)
        if fleet_evidence_factory is not None and (fleet_intent or inference_intent or gateway_intent or workflow_intent or handbook_intent):
            if _tailnet_identity(request) is None:
                raise HTTPException(status_code=403, detail={"error": "tailnet_identity_required"})
            _require_evidence_peer(request)
            try:
                if fleet_intent:
                    evidence = await asyncio.to_thread(fleet_status, fleet_evidence_factory)
                    output = render_fleet_status(evidence)
                elif inference_intent:
                    projection = await asyncio.to_thread(_current_runtime_projection)
                    output = render_inference_status(inference_status(projection))
                elif workflow_intent:
                    evidence = await asyncio.to_thread(workflow_status, fleet_evidence_factory)
                    output = render_workflow_status(evidence)
                elif handbook_intent:
                    output = render_handbook(body.messages)
                else:
                    evidence = await asyncio.to_thread(gateway_health, os.getenv("AUTO_ROUTER_BASE_URL", ""))
                    output = render_gateway_health(evidence)
            except Exception:
                raise HTTPException(status_code=503, detail={"error": "fleet_evidence_unavailable"}) from None
            session_id = f"fleet-evidence:{uuid.uuid4().hex}"
            response_model = "kipnerter-agent-v1"
            headers = {
                "X-Kipnerter-Agent-Executor": "fleet-evidence",
                "X-Hermes-Session-Id": session_id,
                "Cache-Control": "no-store",
            }
            if not body.stream:
                return JSONResponse(content=_openai_response(output, response_model, session_id), headers=headers)
            return StreamingResponse(_sse_chunks(output, response_model, session_id),
                                     media_type="text/event-stream", headers=headers)

        # The mobile route must respect the same runtime admission view it
        # publishes to clients. Do not start Hermes when no agent runtime is
        # admitted, and never interpret catalog failure as permission to run.
        try:
            catalog = await asyncio.to_thread(_mobile_runtime_catalog)
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail={"error": "runtime_projection_unavailable", "executor": "hermes"},
            ) from exc
        if catalog.get("agent_auto_available") is not True:
            raise HTTPException(
                status_code=503,
                detail={"error": "agent_runtime_unavailable", "executor": "hermes"},
            )

        prompt = _prompt_from_messages(body.messages)
        model_override = _requested_hermes_model(body.model)
        result = await asyncio.to_thread(
            _run_hermes,
            prompt,
            timeout=_agent_timeout(),
            model=model_override,
            provider=os.getenv("HERMES_PROVIDER", "assistx-router").strip() or "assistx-router",
        )
        if not result.get("success"):
            error = _mobile_agent_failure_code(result)
            raise HTTPException(
                status_code=503,
                detail={"error": error, "executor": "hermes"},
            )

        output = str(result.get("output") or "").strip()
        if not output:
            raise HTTPException(status_code=502, detail={"error": "empty_hermes_response", "executor": "hermes"})

        server_session = str(result.get("session_id") or "").strip()
        client_session = (x_hermes_session_id or "").strip()[:128]
        session_id = server_session[:128] or client_session or "kipnerter-hermes"
        response_model = body.model.strip() or "hermes-agent"
        headers = {
            "X-Kipnerter-Agent-Executor": "hermes",
            "X-Hermes-Session-Id": session_id,
            "Cache-Control": "no-store",
        }
        if x_hermes_session_key:
            headers["X-Kipnerter-Conversation-Key"] = x_hermes_session_key.strip()[:256]

        if not body.stream:
            return JSONResponse(
                content=_openai_response(output, response_model, session_id),
                headers=headers,
            )

        return StreamingResponse(
            _sse_chunks(output, response_model, session_id),
            media_type="text/event-stream",
            headers=headers,
        )
