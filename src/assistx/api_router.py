from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import APIRouter

from . import api as api_module
from . import control_room as control_room_module
from . import router_integration as router_integration_module
from .api import _neo, app, auth, auth_or_internal_service, templates
from .control_room import LEGACY_UI_PATHS, build_control_room_router
from .control_room_recovery import build_recovery_router
from .control_room_runtime import install_control_room_runtime
from .executor_claims import install_live_executor_claims
from .executor_security import install_executor_security
from .fleet_hardware_inspection import build_inspection_router
from .fleet_hardware_preview import (
    build_fleet_hardware_preview_page_router,
    build_fleet_hardware_preview_router,
)
from .fleet_node_identity_only_route import (
    build_identity_only_router, install_machine_legacy_task_guard,
)
from .mobile_agent_routes import register_mobile_agent_routes
from .overlay_routes import build_overlay_router
from .passive_agents import build_passive_agent_router
from .passive_claims import build_passive_claim_router
from .passive_control import build_passive_control_router
from .passive_events import build_passive_event_router
from .passive_status import build_passive_status_router
from .recovery_island_routes import build_recovery_island_router
from .recovery_mode import build_recovery_mode_router, install_recovery_shadow_mode
from .router_integration import build_router_integration_router
from .routers.devices import build_devices_router
from .routers.dispatch import build_dispatch_router
from .routers.feeds import build_feeds_router
from .routers.intents import build_intents_router
from .routers.memory import build_memory_router
from .routers.review import build_review_router
from .routers.tickets import build_tickets_router
from .routers.transcriptions import build_transcriptions_router
from .runtime_projection_v2 import build_runtime_projection_router
from .strict_offline_projection import install_strict_offline_projection

_LEGACY_RECOVERY_EXECUTE_PATH = (
    "/api/fleet/recovery-control/proposals/{proposal_id}/execute"
)


def _remove_superseded_operator_routes() -> None:
    """Keep legacy APIs but replace overlapping dashboard pages with one control room."""

    app.router.routes = [
        route
        for route in app.router.routes
        if not (
            getattr(route, "path", None) in LEGACY_UI_PATHS
            and "GET" in (getattr(route, "methods", None) or set())
        )
    ]


def _extract_legacy_recovery_execute() -> Callable[..., Any] | None:
    """Replace one overlapping route while preserving non-island behavior."""

    endpoint: Callable[..., Any] | None = None
    retained = []
    for route in app.router.routes:
        is_target = (
            getattr(route, "path", None) == _LEGACY_RECOVERY_EXECUTE_PATH
            and "POST" in (getattr(route, "methods", None) or set())
        )
        if is_target and endpoint is None:
            endpoint = getattr(route, "endpoint", None)
            continue
        retained.append(route)
    app.router.routes = retained
    return endpoint


# Must run during module import, before the ASGI server enters the app lifespan.
# In recovery-shadow mode this replaces the normal mutation/execution startup
# loops with a schema-only lifespan.
install_recovery_shadow_mode(api_module)
install_control_room_runtime(control_room_module)
install_strict_offline_projection(router_integration_module)
install_executor_security(app, _neo, api_module)
install_live_executor_claims(app, _neo)
_remove_superseded_operator_routes()
_legacy_recovery_execute = _extract_legacy_recovery_execute()
app.include_router(build_recovery_mode_router(auth))
app.include_router(
    build_recovery_island_router(
        _neo,
        auth_dependency=auth,
        legacy_recovery_execute=_legacy_recovery_execute,
    )
)
app.include_router(build_control_room_router(_neo, auth, templates))
# The recovery-island panel's data source. control_room.py calls
# island_recovery_snapshot() to render the panel, but the HTTP ingest route that
# feeds it was never registered, so every island heartbeat 404'd and the panel
# rendered STALE (beelink: 31,574 consecutive failures since 2026-10-08). The
# router is defined in control_room_recovery.py; this is registration only —
# the route is token-gated (X-Island-Token) and size-capped there.
app.include_router(build_recovery_router(auth))
app.include_router(build_router_integration_router(_neo))
app.include_router(build_runtime_projection_router(_neo, auth_dependency=auth_or_internal_service))
app.include_router(build_fleet_hardware_preview_router(auth_dependency=auth))
app.include_router(build_inspection_router(auth_dependency=auth, neo_factory=_neo))
app.include_router(build_fleet_hardware_preview_page_router(auth_dependency=auth, templates=templates))
# Bounded API-side identity migration only: machine tokens do not grant Tasks.
install_machine_legacy_task_guard(app)
app.include_router(build_identity_only_router())

# The iPhone, Workbench, and Tailnet Serve edge all target these exact mobile
# routes. Defining mobile_agent_routes.py alone did not expose them in the live
# assistx.api_router:app process (the public contract returned 404).
# Keep the existing Tailnet identity and Basic-auth fallback; this is routing
# registration only, not a new authentication or execution policy.
_mobile_router = APIRouter()
register_mobile_agent_routes(_mobile_router, auth, fleet_evidence_factory=_neo)
app.include_router(_mobile_router)
app.include_router(build_overlay_router())
app.include_router(build_passive_agent_router(_neo, auth_dependency=auth))
app.include_router(build_passive_claim_router(_neo, auth_dependency=auth))
app.include_router(build_passive_control_router(_neo, auth_dependency=auth))
app.include_router(build_passive_status_router(_neo, auth_dependency=auth))
app.include_router(build_passive_event_router(_neo, auth_dependency=auth))
app.include_router(build_devices_router())
app.include_router(build_feeds_router())
app.include_router(build_review_router())
app.include_router(build_intents_router())
app.include_router(build_tickets_router())
app.include_router(build_memory_router())
app.include_router(build_transcriptions_router())
app.include_router(build_dispatch_router())