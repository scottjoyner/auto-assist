"""Claim-fenced continuous fleet executor.

The executor is deliberately a consumer of AssistX authority, never an
independent discovery or scheduling authority. It:

* reads only the current approved AssistX runtime projection;
* claims READY ``llm`` tasks through Neo4j's atomic claim contract;
* requires and propagates the current ``claim_id``;
* heartbeats every active attempt while inference is running;
* sends inference through auto-router with claim lineage metadata;
* runs each inference request in a supervised process that is terminated before
  capacity is released on timeout or lost ownership;
* never executes arbitrary shell strings.

Recurring execution is protected by a Neo4j ``DurableController`` lease, so
multiple API processes or hosts do not create independent executor leaders.
"""

from __future__ import annotations

import json
import logging
import multiprocessing as mp
import os
import queue
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, Callable, Optional

import httpx

from .controller_runtime import (
    DurableController,
    Neo4jControllerStore,
    start_durable_controller_loop,
)
from .neo4j_client import Neo4jClient
from .fleet_supply_effect_gate import current_supply_permits_effect
from .runtime_projection import RuntimeProjectionBlocked, build_runtime_projection
from .core_endpoint_harnesses import CORE_HARNESSES, RETIRED_CORE_ALIASES, resolve_projected_endpoint, plan_core_endpoint
from .core_executor_dispatch import CoreExecutorDispatch, DEFAULT_FAMILY

logger = logging.getLogger(__name__)

EXECUTOR_INTERVAL = max(2, int(os.getenv("FLEET_EXECUTOR_INTERVAL", "5")))
MAX_CONCURRENT_LLM = max(
    1, min(128, int(os.getenv("FLEET_EXECUTOR_LLM_CONCURRENCY", "16")))
)
TASK_WALL_TIMEOUT = max(30, int(os.getenv("FLEET_TASK_WALL_TIMEOUT", "600")))
TASK_LEASE_SECONDS = max(
    60,
    int(os.getenv("FLEET_TASK_LEASE_SECONDS", str(TASK_WALL_TIMEOUT + 120))),
)
HEARTBEAT_INTERVAL = max(
    5,
    min(
        TASK_LEASE_SECONDS // 3,
        int(os.getenv("FLEET_TASK_HEARTBEAT_INTERVAL", "15")),
    ),
)
ROUTER_CALL_TIMEOUT = max(
    10, int(os.getenv("FLEET_ROUTER_CALL_TIMEOUT", str(TASK_WALL_TIMEOUT - 5)))
)
ROUTER_URL = os.getenv("FLEET_ROUTER_URL", "http://router:8088").rstrip("/")
ROUTER_BEARER_TOKEN = os.getenv("FLEET_ROUTER_BEARER_TOKEN", "").strip()
EXECUTOR_AGENT_ID = os.getenv("FLEET_EXECUTOR_AGENT_ID", "fleet-executor").strip()
BACKGROUND_MAX_FRACTION = min(
    0.9,
    max(0.0, float(os.getenv("FLEET_BACKGROUND_MAX_FRACTION", "0.9"))),
)
PROJECTION_TTL_SECONDS = max(
    5, min(300, int(os.getenv("FLEET_EXECUTOR_PROJECTION_TTL_SECONDS", "60")))
)
COMPLEXITY_HINTS = {"high", "medium"}
QUALITY_MODEL_FLOOR_B = float(os.getenv("FLEET_QUALITY_MODEL_FLOOR_B", "9"))

_fleet_executor_instance: Optional["FleetExecutor"] = None
_executor_start_lock = threading.Lock()
_executor_started = False


def _model_billions(model_key: str) -> float:
    """Best-effort parameter count parsed from a model identifier."""

    best = 0.0
    for match in re.finditer(
        r"(\d+(?:\.\d+)?)\s*([bm])", model_key or "", re.IGNORECASE
    ):
        value = float(match.group(1))
        billions = value / 1000.0 if match.group(2).lower() == "m" else value
        best = max(best, billions)
    return best


def _resident_quality_models(loaded_models: list[str]) -> list[str]:
    return sorted(
        [
            model
            for model in loaded_models
            if _model_billions(model) >= QUALITY_MODEL_FLOOR_B
        ],
        key=_model_billions,
        reverse=True,
    )


def _auto_weight(
    specs: Optional[dict], loaded_models: Optional[list[str]] = None
) -> int:
    """Compatibility helper retained for callers that display capacity hints.

    Runtime admission never trusts this estimate. The safe executor uses only
    approved ``parallel_slots`` from the current projection.
    """

    loaded_models = loaded_models or []
    if specs and isinstance(specs, dict):
        cores = max(0, int(specs.get("cpu_cores") or 0))
        vram = max(0.0, float(specs.get("vram_gib") or 0.0))
        return max(1, min(16, 1 + cores // 4 + int(vram >= 8)))
    biggest = max((_model_billions(model) for model in loaded_models), default=0.0)
    if biggest >= 20:
        return 8
    if biggest >= 9:
        return 6
    if biggest >= 3:
        return 4
    return 2


def _decode_json(value: Any, default: Any) -> Any:
    if isinstance(value, type(default)):
        return value
    if isinstance(value, str) and value.strip():
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, type(default)) else default
        except json.JSONDecodeError:
            return default
    return default


def _task_priority(task: dict[str, Any]) -> str:
    return str(task.get("priority") or "background").strip().lower()


def _is_background(task: dict[str, Any]) -> bool:
    return _task_priority(task) in {"background", "batch", "low", "unset", ""}


def _router_headers() -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if ROUTER_BEARER_TOKEN:
        headers["Authorization"] = f"Bearer {ROUTER_BEARER_TOKEN}"
    return headers


def _router_call_worker(
    result_queue: Any,
    url: str,
    headers: dict[str, str],
    payload: dict[str, Any],
    timeout_seconds: int,
) -> None:
    """Process target for one cancellable router request."""

    try:
        with httpx.Client(
            timeout=max(1, timeout_seconds),
            follow_redirects=False,
        ) as client:
            response = client.post(url, headers=headers, json=payload)
        try:
            body: Any = response.json()
        except ValueError:
            body = {"text": response.text[:4000]}
        result_queue.put(
            {
                "status_code": response.status_code,
                "body": body,
            }
        )
    except BaseException as exc:  # process boundary must always report a result
        result_queue.put(
            {
                "status_code": 0,
                "body": {"error": f"{type(exc).__name__}: {exc}"},
            }
        )


@dataclass(frozen=True)
class ProjectionInventory:
    generation: int
    revision: str
    expires_at_ms: int
    providers: tuple[dict[str, Any], ...]
    aliases: tuple[str, ...]
    total_slots: int

    @classmethod
    def from_document(cls, document: dict[str, Any]) -> "ProjectionInventory":
        now_ms = int(time.time() * 1000)
        generation = int(document.get("generation") or 0)
        expires_at_ms = int(document.get("expires_at_ms") or 0)
        providers = tuple(
            provider
            for provider in document.get("providers") or []
            if isinstance(provider, dict) and provider.get("enabled", True)
        )
        if generation <= 0 or expires_at_ms <= now_ms or not providers:
            raise RuntimeProjectionBlocked("executor projection is absent or expired")

        aliases: list[str] = []
        runtime_slots: dict[str, int] = {}
        for provider in providers:
            runtime_id = str(provider.get("runtime_instance_id") or "").strip()
            slots = int(provider.get("parallel_slots") or 0)
            if not runtime_id or slots <= 0:
                continue
            previous = runtime_slots.get(runtime_id)
            if previous is not None and previous != slots:
                raise RuntimeProjectionBlocked(
                    f"conflicting capacity for runtime {runtime_id}"
                )
            runtime_slots[runtime_id] = slots
            for model in provider.get("models") or []:
                if not isinstance(model, dict):
                    continue
                alias = str(model.get("alias") or "").strip()
                if alias and alias not in aliases:
                    aliases.append(alias)
        if not runtime_slots or not aliases:
            raise RuntimeProjectionBlocked(
                "projection has no admitted runtime capacity or model aliases"
            )
        return cls(
            generation=generation,
            revision=str(document.get("revision") or ""),
            expires_at_ms=expires_at_ms,
            providers=providers,
            aliases=tuple(aliases),
            total_slots=sum(runtime_slots.values()),
        )

    def choose_model(self, requested: str, complexity: str = "") -> str:
        requested = requested.strip()
        if requested:
            exact = next((alias for alias in self.aliases if alias == requested), None)
            if exact:
                return exact
            lowered = requested.lower()
            partial = next(
                (alias for alias in self.aliases if lowered in alias.lower()),
                None,
            )
            if partial:
                return partial
            raise RuntimeProjectionBlocked(
                f"requested model {requested!r} is not admitted by the projection"
            )
        if complexity in COMPLEXITY_HINTS:
            return max(self.aliases, key=_model_billions)
        return min(
            self.aliases,
            key=lambda value: (_model_billions(value) or 9999, value),
        )


class FleetRouting:
    """Compatibility facade over the approved projection inventory."""

    def __init__(self) -> None:
        self._projection: ProjectionInventory | None = None
        # Per-node hardware/spec map, read defensively by /api/fleet/dashboard.
        # Populated when the routing layer tracks node specs; empty until then.
        self._node_specs: dict[str, dict[str, Any]] = {}
        # model -> best-node and routing-table maps, serialized into the dashboard
        # response. Empty until the routing layer computes them.
        self._model_to_node: dict[str, str] = {}
        self._routing: dict[str, Any] = {}

    @staticmethod
    def _estimate_model_size(model: str) -> float:
        billions = _model_billions(model)
        return billions * 0.5 if billions else 2.0

    def update(self, projection: ProjectionInventory) -> None:
        self._projection = projection

    def get_model_perf(self, hostname: str, model: str) -> dict[str, Any] | None:
        return None

    def check_model_fit(self, hostname: str, model: str) -> dict[str, Any]:
        aliases = set(self._projection.aliases if self._projection else ())
        return {
            "fits": model in aliases,
            "reason": "approved_projection" if model in aliases else "not_admitted",
        }

    def snapshot(self) -> dict[str, Any]:
        if not self._projection:
            return {"generation": 0, "providers": [], "aliases": []}
        return {
            "generation": self._projection.generation,
            "revision": self._projection.revision,
            "providers": list(self._projection.providers),
            "aliases": list(self._projection.aliases),
            "total_slots": self._projection.total_slots,
        }


class FleetExecutor:
    """Projection-driven, claim-fenced executor for continuous LLM work."""

    def __init__(
        self,
        *,
        neo_factory: Callable[[], Any] = Neo4jClient,
        projection_loader: Callable[[], dict[str, Any]] | None = None,
        router_runner: Callable[
            [dict[str, Any], int, threading.Event], dict[str, Any]
        ]
        | None = None,
        clock: Callable[[], float] = time.time,
        core_dispatch: CoreExecutorDispatch | None = None,
    ) -> None:
        self.neo_factory = neo_factory
        self.projection_loader = projection_loader or self._load_projection
        self.router_runner = router_runner or self._run_router_supervised
        self.clock = clock
        self.core_dispatch = core_dispatch
        self._pool = ThreadPoolExecutor(
            max_workers=MAX_CONCURRENT_LLM,
            thread_name_prefix="safe-fleet-task",
        )
        self._lock = threading.RLock()
        self._active: dict[str, dict[str, Any]] = {}
        self._futures: dict[str, Future[Any]] = {}
        self._projection: ProjectionInventory | None = None
        self._routing = FleetRouting()
        self._nodes: list[dict[str, Any]] = []
        self._stop = threading.Event()
        # Per-node telemetry maps. This executor delegates node assignment to the
        # router layer, so these are maintained by the router/heartbeat path and
        # read defensively (via .get(key, default)) by /api/fleet/dashboard.
        # Initialized here so the handler never hits AttributeError on a fresh
        # instance before any task has been claimed.
        self._node_inflight: dict[str, int] = {}
        self._node_latency: dict[str, float] = {}
        self._pick_count: dict[str, int] = {}

    def _load_projection(self) -> dict[str, Any]:
        # This internal read uses the same approved evidence contract as the
        # signed router projection. The router independently verifies the signed
        # schema-v2 document before forwarding inference.
        return build_runtime_projection(
            self.neo_factory,
            secret="assistx-internal-executor-projection",
            ttl_seconds=PROJECTION_TTL_SECONDS,
        )

    def _list_ready_llm_tasks(self, neo: Any, limit: int) -> list[dict[str, Any]]:
        with neo._session() as session:
            rows = session.run(
                """
                MATCH (t:Task {status:'READY'})
                WHERE 'llm' IN coalesce(t.required_capabilities, [])
                  AND coalesce(t.requires_approval, false)=false
                RETURN t
                ORDER BY CASE toLower(toString(coalesce(t.priority, 'background')))
                    WHEN 'critical' THEN 0
                    WHEN 'repo_critical' THEN 1
                    WHEN 'interactive' THEN 2
                    WHEN 'local_only' THEN 3
                    WHEN 'medium' THEN 4
                    WHEN 'batch' THEN 5
                    ELSE 6 END,
                    coalesce(t.created_at_ts, 0)
                LIMIT $limit
                """,
                {"limit": max(1, min(int(limit), 500))},
            )
            return [dict(row["t"]) for row in rows]

    @staticmethod
    def _payload(task: dict[str, Any]) -> dict[str, Any]:
        return _decode_json(task.get("payload") or task.get("payload_json"), {})

    @staticmethod
    def _messages(payload: dict[str, Any]) -> list[dict[str, str]]:
        raw = payload.get("messages")
        if isinstance(raw, list):
            messages = [
                {
                    "role": str(item.get("role") or "user"),
                    "content": str(item.get("content") or ""),
                }
                for item in raw
                if isinstance(item, dict) and str(item.get("content") or "").strip()
            ]
            if messages:
                return messages
        prompt = str(payload.get("prompt") or payload.get("command") or "").strip()
        return [{"role": "user", "content": prompt}] if prompt else []

    @staticmethod
    def _pick_fast_model(models: list[str]) -> str:
        return min(models, key=lambda value: (_model_billions(value) or 9999, value)) if models else ""

    @staticmethod
    def _validate_response(content: str, completion_tokens: int = 0) -> dict[str, Any]:
        stripped = str(content or "").strip()
        if not stripped:
            return {"valid": False, "reason": "empty_response", "metrics": {}}
        if len(stripped) < 10:
            return {
                "valid": False,
                "reason": "too_short",
                "metrics": {"length": len(stripped)},
            }
        return {
            "valid": True,
            "reason": "ok",
            "metrics": {
                "length": len(stripped),
                "completion_tokens": max(0, int(completion_tokens or 0)),
            },
        }

    def _select_task_alias(self, payload, projection, *, pinned=None, task=None):
        """Plan a core task only inside its declared scope; a signed claim and
        independent physical slot are still required at effect time."""
        requested = str(payload.get("model") or "").strip()
        if requested in RETIRED_CORE_ALIASES or pinned in RETIRED_CORE_ALIASES:
            raise RuntimeProjectionBlocked("retired core alias requires fresh admission")
        family = payload.get("core_task_family")
        allowed = payload.get("allowed_model_aliases")
        if allowed is None:
            allowed = [requested] if requested else []
        elif not isinstance(allowed,list) or not all(isinstance(a,str) for a in allowed):
            raise RuntimeProjectionBlocked("invalid task model scope")
        if family is not None and not isinstance(family,str):
            raise RuntimeProjectionBlocked("invalid core task family")
        if family is not None or requested in CORE_HARNESSES or pinned in CORE_HARNESSES:
            family = family or DEFAULT_FAMILY.get(requested or pinned)
            if pinned is not None and requested and requested != pinned:
                raise RuntimeProjectionBlocked("core task changed model after selection")
            with self._lock:
                busy = () if pinned is not None else tuple(
                    item.get("resource_group") for item in self._active.values())
                counts = dict(self._pick_count)
            candidate = plan_core_endpoint(projection, task_family=family,
                allowed_aliases=allowed, requested_alias=pinned or requested or None,
                busy_groups=busy, dispatch_counts=counts)
            if candidate is None:
                raise RuntimeProjectionBlocked("no scoped core endpoint available")
            return candidate.alias
        # Preserve existing virtual task-family routing for non-core work.
        from .task_family_routing import infer_task_family, virtual_model_for_family
        virtual = virtual_model_for_family(infer_task_family(task, payload))
        if requested.startswith("auto/"):
            alias = requested
        elif not requested and virtual:
            alias = virtual
        else:
            alias = projection.choose_model(requested,
                str(payload.get("complexity") or payload.get("quality") or "").strip().lower())
        if alias in RETIRED_CORE_ALIASES:
            raise RuntimeProjectionBlocked("retired core alias requires fresh admission")
        if alias in CORE_HARNESSES:
            # Do not silently infer a core alias through legacy partial matching
            # or a parameter-count heuristic with no task model scope.
            if requested or alias not in allowed:
                raise RuntimeProjectionBlocked("core model requires exact task scope")
            resolve_projected_endpoint(projection, alias)
        if pinned is not None and alias != pinned:
            raise RuntimeProjectionBlocked("task model changed after claim")
        return alias

    def _request_payload(
        self,
        task: dict[str, Any],
        claim_id: str,
        projection: ProjectionInventory,
        selected_alias: str | None = None,
    ) -> dict[str, Any]:
        payload = self._payload(task)
        messages = self._messages(payload)
        if not messages:
            raise ValueError("task does not contain messages or a prompt")
        complexity = str(
            payload.get("complexity") or payload.get("quality") or ""
        ).strip().lower()
        model = self._select_task_alias(payload, projection, pinned=selected_alias, task=task)
        metadata = dict(payload.get("metadata") or {})
        metadata["assistx_executor"] = {
            "task_id": str(task.get("id") or ""),
            "claim_id": claim_id,
            "agent_id": EXECUTOR_AGENT_ID,
            "projection_generation": projection.generation,
        }
        return {
            "model": model,
            "messages": messages,
            "temperature": float(payload.get("temperature", 0.2)),
            "max_tokens": max(1, min(int(payload.get("max_tokens", 4096)), 32768)),
            "stream": False,
            "metadata": metadata,
        }

    def _run_router_supervised(
        self,
        request_payload: dict[str, Any],
        timeout_seconds: int,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        context = mp.get_context("spawn")
        result_queue = context.Queue(maxsize=1)
        process = context.Process(
            target=_router_call_worker,
            args=(
                result_queue,
                f"{ROUTER_URL}/v1/chat/completions",
                _router_headers(),
                request_payload,
                min(timeout_seconds, ROUTER_CALL_TIMEOUT),
            ),
            name=f"fleet-router:{request_payload.get('model', 'unknown')}",
            daemon=True,
        )
        process.start()
        deadline = self.clock() + timeout_seconds
        try:
            while process.is_alive():
                remaining = deadline - self.clock()
                if cancel_event.is_set() or remaining <= 0:
                    process.terminate()
                    process.join(timeout=5)
                    if process.is_alive():
                        process.kill()
                        process.join(timeout=5)
                    return {
                        "status_code": 0,
                        "body": {
                            "error": "claim_lost"
                            if cancel_event.is_set()
                            else "task_wall_timeout"
                        },
                    }
                process.join(timeout=min(0.5, remaining))
            try:
                return result_queue.get(timeout=2)
            except queue.Empty:
                return {
                    "status_code": 0,
                    "body": {"error": "router_worker_exited_without_result"},
                }
        finally:
            if process.is_alive():
                process.terminate()
                process.join(timeout=5)
            result_queue.close()

    @staticmethod
    def _router_accounting(body: dict[str, Any], status_code: int) -> dict[str, Any]:
        """Evidence only: router-reported counts are not verified work or billing.

        Never coerce strings, booleans, floats or negative counts into tokens.
        Missing counts remain null; a partial report is never a measured total.
        """
        usage = body.get("usage")
        counts = {}
        issues = []
        ceiling = (1 << 63) - 1
        for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(name) if isinstance(usage, dict) else None
            if value is None:
                counts[name] = None
            elif type(value) is int and 0 <= value <= ceiling:
                counts[name] = value
            else:
                counts[name] = None
                issues.append("invalid_" + name)
        if usage is not None and not isinstance(usage, dict):
            issues.append("invalid_usage_object")
        prompt = counts["prompt_tokens"]
        completion = counts["completion_tokens"]
        supplied_total = counts["total_tokens"]
        total = None
        if prompt is not None and completion is not None:
            if prompt + completion > ceiling:
                issues.append("token_sum_overflow")
            elif supplied_total is not None and supplied_total != prompt + completion:
                issues.append("inconsistent_total_tokens")
            elif not issues:
                total = prompt + completion
        if issues:
            usage_state = "INVALID"
            total = None
        elif total is not None:
            usage_state = "COMPLETE_REPORTED"
        elif any(value is not None for value in counts.values()):
            usage_state = "PARTIAL_REPORTED"
        else:
            usage_state = "NOT_REPORTED"

        choices = body.get("choices")
        first = choices[0] if isinstance(choices, list) and choices else None
        message = first.get("message") if isinstance(first, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        finish = first.get("finish_reason") if isinstance(first, dict) else None
        if status_code != 200:
            response_state = "HTTP_NOT_SUCCESS"
        elif not isinstance(content, str) or not content.strip():
            response_state = "NO_NONEMPTY_TEXT"
        elif finish == "stop":
            response_state = "TEXT_STOP_REPORTED"
        elif finish == "length":
            response_state = "TEXT_TRUNCATED_REPORTED"
        elif finish is None:
            response_state = "TEXT_FINISH_UNKNOWN"
        else:
            response_state = "TEXT_OTHER_FINISH"
        return {
            "schema": "fleet-router-response-accounting-v1",
            "usage_state": usage_state,
            "reported_prompt_tokens": prompt,
            "reported_completion_tokens": completion,
            "reported_total_tokens": supplied_total,
            "reconciled_reported_total_tokens": total,
            "issues": issues,
            "response_state": response_state,
            "provider_execution_verified": False,
            "independent_quality_verified": False,
            "accepted_work_units": None,
            "billing_verified": False,
        }

    @staticmethod
    def _result_from_router(response: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        status_code = int(response.get("status_code") or 0)
        body = response.get("body")
        if not isinstance(body, dict):
            body = {"response": body}
        accounting = FleetExecutor._router_accounting(body, status_code)
        if status_code != 200:
            return "FAILED", {
                "exit_code": 1,
                "status_code": status_code,
                "response_accounting": accounting,
                "error": body,
            }
        choices = body.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            message = choices[0].get("message") or {}
            if isinstance(message, dict):
                content = str(message.get("content") or "")
        if not content.strip():
            return "FAILED", {
                "exit_code": 1,
                "status_code": status_code,
                "response_accounting": accounting,
                "error": "empty_response",
                "router_response": body,
            }
        return "DONE", {
            "exit_code": 0,
            "status_code": status_code,
            "response_accounting": accounting,
            "content": content,
            "model": body.get("model"),
            "usage": body.get("usage") or {},
        }

    def _execute_claimed(
        self,
        task: dict[str, Any],
        claim_id: str,
        projection: ProjectionInventory,
        selected_alias: str | None = None,
    ) -> None:
        task_id = str(task.get("id") or "")
        cancel_event = threading.Event()
        core_task = selected_alias in CORE_HARNESSES
        core_endpoint = None
        neo = self.neo_factory()
        try:
            # The signed projection is not an effect-time resource grant.
            # Require fresh matching WorkSupply AND an owner-receipt-bearing
            # canonical generation before sending anything to the model.
            pre_effect = current_supply_permits_effect(neo, projection)
            if not pre_effect.allowed:
                logger.warning("fleet executor: refusing model effect task=%s reason=%s", task_id, pre_effect.reason)
                return  # leave claim to expire; never commit without authority
            request_payload = self._request_payload(task, claim_id, projection, selected_alias)
            core_task = request_payload["model"] in CORE_HARNESSES
            if core_task:
                if self.core_dispatch is None:
                    return
                core_endpoint = resolve_projected_endpoint(projection,request_payload["model"])
            holder: dict[str, Any] = {}

            def invoke() -> None:
                if core_task:
                    # Core requests cannot fall back to the legacy router path.
                    try:
                        holder["core_result"] = self.core_dispatch(
                            alias=request_payload["model"],
                            task_family=self._payload(task).get("core_task_family"),
                            request=json.dumps(request_payload["messages"], ensure_ascii=False),
                            task_id=task_id, claim_id=claim_id, agent_id=EXECUTOR_AGENT_ID,
                            projection=projection, neo_factory=self.neo_factory,
                            cancel_event=cancel_event, wall_seconds=TASK_WALL_TIMEOUT)
                    except Exception:
                        logger.warning("fleet executor: core effect unconfirmed task=%s",task_id)
                    return
                holder["response"] = self.router_runner(
                    request_payload,
                    TASK_WALL_TIMEOUT,
                    cancel_event,
                )

            invocation = threading.Thread(
                target=invoke,
                name=f"router-invocation:{task_id}",
                daemon=True,
            )
            invocation.start()
            while invocation.is_alive():
                invocation.join(timeout=HEARTBEAT_INTERVAL)
                if not invocation.is_alive():
                    break
                if not current_supply_permits_effect(neo, projection).allowed:
                    logger.warning("fleet executor: controller authority lost during task=%s", task_id)
                    cancel_event.set()
                    invocation.join(timeout=10)
                    return
                heartbeat = neo.heartbeat_task(
                    task_id,
                    EXECUTOR_AGENT_ID,
                    status="RUNNING",
                    lease_seconds=TASK_LEASE_SECONDS,
                    claim_id=claim_id,
                    metadata={
                        "executor": "safe-fleet-executor",
                        "projection_generation": projection.generation,
                        "model": request_payload["model"],
                    },
                )
                if not heartbeat:
                    logger.warning(
                        "fleet executor: claim lost while task %s was running",
                        task_id,
                    )
                    cancel_event.set()
                    invocation.join(timeout=10)
                    return

            # A completed model response from an expired grant must not become
            # an authoritative Task COMMIT. Check the effective generation.
            if not current_supply_permits_effect(neo, projection).allowed:
                logger.warning("fleet executor: withholding stale Task completion task=%s", task_id)
                return
            response = holder.get(
                "response",
                {
                    "status_code": 0,
                    "body": {"error": "router_invocation_failed"},
                },
            )
            if core_task:
                result = holder.get("core_result")
                if not isinstance(result,dict) or cancel_event.is_set():
                    return
                # Re-resolve from the authoritative loader, not the cached
                # inventory captured before the inference. This is a final
                # read fence, not an atomic graph completion transaction.
                fresh = ProjectionInventory.from_document(self.projection_loader())
                ep = resolve_projected_endpoint(fresh,request_payload["model"])
                if (fresh.generation != projection.generation
                        or fresh.revision != projection.revision
                        or ep != core_endpoint
                        or not current_supply_permits_effect(neo,fresh).allowed):
                    return
                import hashlib
                content = result.get("content")
                expected = {"model":ep.alias,"provider_model":ep.policy.provider_model,
                            "node_id":ep.policy.node_id,"runtime_instance_id":ep.runtime_id,
                            "model_instance_id":ep.model_instance_id,
                            "artifact_fingerprint":ep.artifact_fingerprint,
                            "execution_path":"claim_bound_core_harness"}
                if (not isinstance(content,str) or not content.strip()
                        or type(result.get("exit_code")) is not int or result["exit_code"] != 0
                        or any(result.get(k)!=v for k,v in expected.items())
                        or result.get("content_sha256") != hashlib.sha256(content.encode("utf-8")).hexdigest()
                        or type(result.get("harness_rounds")) is not int
                        or not 1<=result["harness_rounds"]<=ep.policy.rounds
                        or cancel_event.is_set()):
                    return
                status = "DONE"
            else:
                status, result = self._result_from_router(response)
            summary = str(result.get("content") or result.get("error") or "")[:1000]
            if core_task:
                completed = neo.complete_core_task(
                    task_id=task_id, agent_id=EXECUTOR_AGENT_ID, claim_id=claim_id,
                    projection=fresh, result=result)
            else:
                completed = neo.complete_task(
                    task_id,
                    EXECUTOR_AGENT_ID,
                    status,
                    summary=summary or None,
                    result={
                        **result,
                        "projection_generation": projection.generation,
                        "projection_revision": projection.revision,
                        "claim_id": claim_id,
                    },
                    idempotency_key=f"safe-fleet/complete/{task_id}/{claim_id}",
                    claim_id=claim_id,
                )
            if not completed:
                logger.warning(
                    "fleet executor: stale completion rejected for task %s",
                    task_id,
                )
        except Exception as exc:
            logger.exception("fleet executor: task %s failed: %s", task_id, exc)
            if core_task:
                # The broker retains ambiguous physical effects; the executor
                # must not claim completion based on an exception.
                return
            try:
                neo.complete_task(
                    task_id,
                    EXECUTOR_AGENT_ID,
                    "FAILED",
                    summary=str(exc)[:1000],
                    result={"exit_code": 1, "error": str(exc)[:4000]},
                    idempotency_key=f"safe-fleet/failure/{task_id}/{claim_id}",
                    claim_id=claim_id,
                )
            except Exception:
                logger.exception(
                    "fleet executor: could not persist failure for task %s", task_id
                )
        finally:
            try:
                neo.close()
            finally:
                with self._lock:
                    self._active.pop(task_id, None)
                    self._futures.pop(task_id, None)

    def _claim(
        self,
        neo: Any,
        task: dict[str, Any],
        projection: ProjectionInventory,
    ) -> bool:
        task_id = str(task.get("id") or "").strip()
        if not task_id:
            return False
        # No Task claim without current authoritative controller capacity;
        # an in-memory projection alone cannot mint a resource claim.
        decision = current_supply_permits_effect(neo, projection)
        if not decision.allowed:
            logger.warning("fleet executor: refusing claim task=%s reason=%s", task_id, decision.reason)
            return False
        # Preflight core tasks before consuming a task claim. The independent
        # token and resource checks still occur after the atomic claim.
        try:
            payload = self._payload(task)
            alias = self._select_task_alias(payload, projection, task=task)
            if alias in CORE_HARNESSES:
                if self.core_dispatch is None:
                    return False
                resolve_projected_endpoint(projection,alias)
                if self.core_dispatch.preflight is not None and self.core_dispatch.preflight(alias, projection) is not True:
                    return False
        except (ValueError,RuntimeProjectionBlocked):
            return False
        claimed = neo.claim_task(
            task_id,
            EXECUTOR_AGENT_ID,
            capabilities=["llm"],
            lease_seconds=TASK_LEASE_SECONDS,
        )
        if not claimed or claimed.get("claimed") is not True:
            return False
        claimed_task = claimed.get("task")
        if not isinstance(claimed_task, dict):
            logger.error("fleet executor: task %s claim omitted task state", task_id)
            return False
        claim_id = str(claimed_task.get("claim_id") or "").strip()
        if not claim_id:
            logger.error(
                "fleet executor: task %s claim did not return claim_id; refusing execution",
                task_id,
            )
            return False
        with self._lock:
            if task_id in self._active:
                return False
            self._active[task_id] = {
                "claim_id": claim_id,
                "priority": _task_priority(task),
                "projection_generation": projection.generation,
                "started_at_ts": int(self.clock() * 1000),
                "model": alias,
                "resource_group": CORE_HARNESSES[alias].resource_group if alias in CORE_HARNESSES else None,
            }
            if alias in CORE_HARNESSES:
                self._pick_count[alias] = self._pick_count.get(alias,0)+1
            future = self._pool.submit(
                self._execute_claimed,
                claimed_task,
                claim_id,
                projection,
                alias,
            )
            self._futures[task_id] = future
        return True

    def _refresh_nodes(self) -> None:
        projection = ProjectionInventory.from_document(self.projection_loader())
        self._projection = projection
        self._routing.update(projection)
        self._nodes = list(projection.providers)

    def _process_tasks(self) -> dict[str, Any]:
        return self.run_once()

    @staticmethod
    def _probe_models(ip: str) -> None:
        # Retained only to make the retired behavior explicit to compatibility
        # callers. OpenAI-compatible model visibility is not loaded-state proof.
        return None

    @staticmethod
    def _run_script(command: str, timeout: int = 120) -> dict[str, Any]:
        return {
            "stdout": "",
            "stderr": "unsafe_shell_disabled",
            "exit_code": 126,
        }

    def run_once(self) -> dict[str, Any]:
        if self._stop.is_set():
            return {"executed": False, "reason": "stopping"}
        try:
            projection = ProjectionInventory.from_document(self.projection_loader())
        except Exception as exc:
            logger.warning("fleet executor: projection unavailable: %s", exc)
            return {
                "executed": False,
                "reason": "projection_unavailable",
                "error": str(exc),
            }
        self._projection = projection
        self._routing.update(projection)
        self._nodes = list(projection.providers)

        with self._lock:
            active = len(self._active)
            active_background = sum(
                1
                for item in self._active.values()
                if item.get("priority")
                in {"background", "batch", "low", "unset", ""}
            )
        capacity = min(MAX_CONCURRENT_LLM, projection.total_slots)
        free = max(0, capacity - active)
        if free <= 0:
            return {
                "executed": True,
                "claimed": 0,
                "active": active,
                "capacity": capacity,
                "projection_generation": projection.generation,
            }

        neo = self.neo_factory()
        claimed_count = 0
        try:
            decision = current_supply_permits_effect(neo, projection)
            if not decision.allowed:
                return {
                    "executed": False, "claimed": 0,
                    "reason": "work_supply_or_owner_grant_unavailable",
                    "gate": decision.reason,
                    "capacity": 0,
                    "projection_generation": projection.generation,
                }
            candidates = self._list_ready_llm_tasks(neo, max(free * 4, 20))
            high_priority_waiting = any(not _is_background(task) for task in candidates)
            if BACKGROUND_MAX_FRACTION <= 0:
                background_limit = 0
            elif capacity == 1:
                background_limit = 1
            else:
                background_limit = min(
                    max(1, int(capacity * BACKGROUND_MAX_FRACTION)),
                    capacity - 1,
                )
            for task in candidates:
                if claimed_count >= free:
                    break
                if _is_background(task):
                    if high_priority_waiting:
                        continue
                    if active_background >= background_limit:
                        continue
                if self._claim(neo, task, projection):
                    claimed_count += 1
                    if _is_background(task):
                        active_background += 1
        finally:
            neo.close()
        return {
            "executed": True,
            "claimed": claimed_count,
            "active": active + claimed_count,
            "capacity": capacity,
            "projection_generation": projection.generation,
            "background_limit": background_limit,
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            active = {key: dict(value) for key, value in self._active.items()}
        return {
            "enabled": not self._stop.is_set(),
            "agent_id": EXECUTOR_AGENT_ID,
            "active": active,
            "active_count": len(active),
            "projection": self._routing.snapshot(),
            "unsafe_shell_enabled": False,
        }

    def get_nodes(self) -> list[dict[str, Any]]:
        return list(self._nodes)

    def run_once_for_testing(self) -> dict[str, Any]:
        return self.run_once()

    def stop(self) -> None:
        self._stop.set()
        self._pool.shutdown(wait=False, cancel_futures=True)


def _start_executor_loop(*, core_dispatch: CoreExecutorDispatch | None = None) -> None:
    """Start one fleet-wide executor leader through a durable Neo4j lease."""

    global _fleet_executor_instance, _executor_started
    enabled = os.getenv("ASSISTX_FLEET_EXECUTOR_ENABLED", "true").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if not enabled:
        logger.info("fleet executor: disabled by ASSISTX_FLEET_EXECUTOR_ENABLED")
        return
    with _executor_start_lock:
        if _executor_started:
            return
        _executor_started = True
        executor = FleetExecutor(core_dispatch=core_dispatch)
        _fleet_executor_instance = executor

        def store_factory() -> tuple[Neo4jControllerStore, Callable[[], None]]:
            neo = Neo4jClient()
            return Neo4jControllerStore(neo), neo.close

        controller = DurableController(
            "safe-fleet-executor",
            store_factory,
            lease_seconds=max(60, EXECUTOR_INTERVAL * 6),
        )
        start_durable_controller_loop(
            controller,
            executor.run_once,
            interval_seconds=EXECUTOR_INTERVAL,
        )
        logger.info("fleet executor: durable claim-fenced loop started")


def get_fleet_executor() -> Optional[FleetExecutor]:
    return _fleet_executor_instance
