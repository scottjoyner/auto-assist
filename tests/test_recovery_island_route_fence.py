from __future__ import annotations

from assistx.api_router import app

try:  # FastAPI >= 0.16 keeps included routers lazy instead of flattening them.
    from fastapi.routing import iter_route_contexts
except ImportError:  # FastAPI 0.115 (the pinned version) already exposes flat routes.

    def _effective_routes(routes):
        return list(routes)

else:

    def _effective_routes(routes):
        # RouteContext exposes path/methods/endpoint of the effective route,
        # including routes nested inside an included router.
        return list(iter_route_contexts(routes))


def test_recovery_execute_route_is_replaced_once():
    path = "/api/fleet/recovery-control/proposals/{proposal_id}/execute"
    routes = [
        route
        for route in _effective_routes(app.router.routes)
        if getattr(route, "path", None) == path
        and "POST" in (getattr(route, "methods", None) or set())
    ]

    assert len(routes) == 1
    assert routes[0].endpoint.__module__ == "assistx.recovery_island_routes"
    assert routes[0].endpoint.__name__ == "execute_recovery_proposal"
