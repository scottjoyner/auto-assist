"""Direct contract of the pure strict-offline URL target-validation predicate.

`_private_url` is read only by the strict-offline projection fence: True means
"classified private/local", so the target survives filtering; False rejects it.
No router, graph, service or environment access is involved. The bare-hostname
and empty-input results are pinned as current behaviour, NOT as a security
endorsement.
"""
from __future__ import annotations

import pytest

from assistx.strict_offline_projection import _private_url


@pytest.mark.parametrize(
    "value,expected",
    [
        # Empty/absent means "no external target" and fails toward allow.
        (None, True),
        ("", True),
        ("   ", True),
        # Explicit local aliases (case-insensitive, trailing dot tolerated).
        ("http://localhost:8000", True),
        ("https://HOST.Docker.Internal:443/v1", True),
        ("http://api.lan", True),
        ("http://api.local.", True),
        ("http://xwing.ts.net:1234", True),
        # PINNED QUIRK, not endorsed: a bare name has no dot or port.
        ("http://api", True),
        # Loopback and all private/link-local address classes, incl. CGNAT.
        ("http://127.0.0.1:8000", True),
        ("http://[::1]:8000", True),
        ("http://10.0.0.5", True),
        ("http://172.16.0.1", True),
        ("http://192.168.1.1", True),
        ("http://169.254.1.2", True),
        ("http://100.69.158.114", True),
        # Public names/literal addresses and unsupported schemes are rejected.
        ("https://api.example.com/v1", False),
        ("http://8.8.8.8", False),
        ("ftp://localhost", False),
        ("not-a-url", False),
        (123, False),
    ],
)
def test_private_url_target_validation_contract(value, expected):
    assert _private_url(value) is expected
