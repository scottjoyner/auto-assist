from __future__ import annotations

import pytest

pytest.importorskip("langgraph", reason="assistx.api requires the optional langgraph dependency")
from assistx.api_router import app


def _effective_routes(router):
    """Flatten included routers; newer FastAPI keeps them as lazy wrappers."""
    routes = []
    for route in getattr(router, "routes", []):
        original = getattr(route, "original_router", None)
        if original is not None:
            routes.extend(_effective_routes(original))
        else:
            routes.append(route)
    return routes


def test_recovery_execute_route_is_replaced_once():
    path = "/api/fleet/recovery-control/proposals/{proposal_id}/execute"
    routes = [
        route
        for route in _effective_routes(app.router)
        if getattr(route, "path", None) == path
        and "POST" in (getattr(route, "methods", None) or set())
    ]

    assert len(routes) == 1
    assert routes[0].endpoint.__module__ == "assistx.recovery_island_routes"
    assert routes[0].endpoint.__name__ == "execute_recovery_proposal"
