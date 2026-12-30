"""Route-introspection compatibility across FastAPI releases.

FastAPI 0.160+ keeps ``include_router`` children as ``_IncludedRouter``
wrappers in ``app.routes`` instead of flattening them. Tests that inspect the
registered endpoints therefore need to expand those wrappers; the assertions
on path/method/operation ID stay exactly as strict as before.
"""

from __future__ import annotations

from typing import Any, Iterable


def effective_routes(app_or_router: Any | Iterable[Any]) -> list[Any]:
    """Return the route objects FastAPI actually serves, with resolved paths."""
    routes = (
        app_or_router
        if isinstance(app_or_router, (list, tuple))
        else getattr(app_or_router, "routes", ())
    )
    expanded: list[Any] = []
    for route in routes:
        candidates = getattr(route, "effective_candidates", None)
        if callable(candidates):
            expanded.extend(effective_routes(candidates()))
            continue
        original = getattr(route, "original_router", None)
        if original is not None:
            expanded.extend(effective_routes(original))
            continue
        expanded.append(route)
    return expanded
