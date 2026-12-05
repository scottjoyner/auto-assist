from __future__ import annotations

import hmac
import os

from fastapi import Request


def internal_service_identity(request: Request) -> str | None:
    """Return a service identity only for the configured internal token.

    The token is intentionally not a general operator credential. Callers must
    attach this helper only to explicitly scoped machine-to-machine routes.
    """
    expected = os.getenv("ASSISTX_INTERNAL_SERVICE_TOKEN", "").strip()
    supplied = request.headers.get("X-AssistX-Internal-Token", "").strip()
    if expected and supplied and hmac.compare_digest(supplied, expected):
        return "assistx-internal-service"
    return None