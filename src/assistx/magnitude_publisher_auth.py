"""Least-privilege authentication for the Magnitude observation publisher."""

from __future__ import annotations

import hmac
import os

from fastapi import HTTPException, Request


def magnitude_publisher_identity(request: Request) -> str:
    """Require the dedicated publisher secret; never fall back to operator tokens."""
    expected = os.getenv("MAGNITUDE_ASSISTX_PUBLISHER_TOKEN", "").strip()
    values = request.headers.getlist("X-Magnitude-Publisher-Token")
    if len(expected) < 32 or not expected.isascii():
        raise HTTPException(status_code=503, detail="Magnitude publisher authentication is not configured securely")
    if (
        len(values) != 1
        or not values[0]
        or not expected.isascii()
        or not values[0].isascii()
        or not hmac.compare_digest(values[0], expected)
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")
    return "magnitude-observation-publisher"
