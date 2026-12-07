"""Trusted explicit application bootstrap; never supplies owner credentials.

A deployment must call this with its independently provisioned authority,
terminal store, pinned transport and physical resources before starting ASGI.
No default provider discovery, dynamic imports, new grants or legacy fallback.
"""
from .core_endpoint_harnesses import CORE_HARNESSES, resolve_projected_endpoint
from .core_service_composition import compose_core_dispatch
from .core_startup import bind_core_executor, CoreStartupHold


def bootstrap_core_application(app, *, required_aliases, **dependencies):
    if (not isinstance(required_aliases, (tuple, list))
            or not required_aliases
            or any(type(alias) is not str or alias not in CORE_HARNESSES
                   for alias in required_aliases)
            or len(set(required_aliases)) != len(required_aliases)):
        raise CoreStartupHold("invalid required native targets")
    if (hasattr(app.state, "_assistx_core_startup_binding")
            or getattr(app.state, "_assistx_core_startup_sealed", False)):
        raise CoreStartupHold("core startup binding already sealed or installed")
    try:
        dispatch = compose_core_dispatch(**dependencies)
        projection = dispatch.projection_loader()
        generation = projection.generation
        endpoints = {a: resolve_projected_endpoint(projection, a)
                     for a in required_aliases}
        for alias in required_aliases:
            if dispatch.preflight(alias, projection) is not True:
                raise CoreStartupHold("required native target unavailable")
        current = dispatch.projection_loader()
        if (current.generation != generation
                or any(resolve_projected_endpoint(current, a) != ep
                       for a, ep in endpoints.items())):
            raise CoreStartupHold("native startup projection changed")
        bind_core_executor(app, dispatch)
    except Exception:
        # Do not expose owner service details, credentials or partial fallback.
        # A failed bootstrap must stop the trusted deployment's launch.
        raise CoreStartupHold("required native deployment bootstrap held") from None
    return app
