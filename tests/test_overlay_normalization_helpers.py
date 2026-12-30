"""Bounded offline characterization of overlay.py's pure config-normalization helpers.

Every input here is an in-memory string: no live DB, network, service, process,
or environment mutation. These helpers were previously only exercised indirectly
through ``build_overlay_configuration`` in ``test_overlay_contract.py``.
"""

from __future__ import annotations

import pytest

from assistx.overlay import (
    OverlayServiceConfig,
    _clean_url,
    _default_health_path,
    _is_http_url,
)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("", ""),
        ("   ", ""),
        ("http://router.local:8088", "http://router.local:8088"),
        ("  http://router.local:8088/  ", "http://router.local:8088"),
        ("https://a/b///", "https://a/b"),
    ],
)
def test_clean_url_strips_outer_space_and_all_trailing_slashes(raw, expected):
    assert _clean_url(raw) == expected
    assert _clean_url(_clean_url(raw)) == expected  # idempotent


@pytest.mark.parametrize(
    "url, expected",
    [
        ("http://router.local:8088", True),
        ("https://example.test", True),
        ("HTTP://Host", True),  # urlparse lowercases the scheme
        ("http://host/path", True),
        ("ftp://host", False),
        ("//host", False),
        ("http://", False),
        ("not-a-url", False),
        ("", False),
    ],
)
def test_is_http_url_requires_http_scheme_and_netloc(url, expected):
    assert _is_http_url(url) is expected


@pytest.mark.parametrize(
    "raw, default, expected",
    [
        ("", "/health", "/health"),
        ("   ", "/health", "/health"),
        ("/custom", "/health", "/custom"),
        ("  /custom  ", "/health", "/custom"),
        ("  ", "/alive", "/alive"),
    ],
)
def test_default_health_path_strips_or_falls_back(raw, default, expected):
    assert _default_health_path(raw, default) == expected


def test_overlay_service_health_url_uses_cleaned_base_url():
    cfg = OverlayServiceConfig(name="router", base_url="  http://router.local:8088/  ")
    assert cfg.health_url == "http://router.local:8088/health"
