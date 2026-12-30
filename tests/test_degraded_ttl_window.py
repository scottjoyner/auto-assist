"""Pure, hermetic contract tests for the degraded heartbeat TTL window helper.

``_bounded_ttl`` is a pure integer coercion + clamp with no service, DB, clock,
network or credential dependency. Its boundary and coercion behaviour was
exercised only incidentally through route handlers with in-range literals, so
the lower/upper clamps, the ``None``-only default, and the reject path had no
direct coverage. All fixtures below are in-memory literals.
"""

from __future__ import annotations

import pytest

from assistx.degraded_control_plane import _bounded_ttl


@pytest.mark.parametrize(
    "value,expected",
    [
        (5, 5),  # inclusive lower boundary
        (45, 45),
        (300, 300),
        (86_400, 86_400),  # inclusive upper boundary
    ],
)
def test_in_window_value_is_returned_unchanged(value, expected):
    assert _bounded_ttl(value) == expected


@pytest.mark.parametrize("value", [4, 0, -10, True, 1.9])
def test_out_of_range_low_values_clamp_to_five(value):
    # bool->int and float truncation are coercions of int(), not endorsed as
    # a ttl input contract; they are pinned only to document current behaviour.
    assert _bounded_ttl(value) == 5


@pytest.mark.parametrize("value", [86_401, 10**9])
def test_out_of_range_high_values_clamp_to_one_day(value):
    assert _bounded_ttl(value) == 86_400


def test_default_applies_only_when_value_is_none():
    assert _bounded_ttl(None) == 60
    assert _bounded_ttl(None, default=2) == 5  # default is also clamped
    assert _bounded_ttl(None, default=999_999) == 86_400
    assert _bounded_ttl(0, default=999) == 5  # explicit 0 wins over default


@pytest.mark.parametrize("value", ["bad", [], {}, object()])
def test_non_integer_input_fails_closed(value):
    with pytest.raises(ValueError, match="ttl_seconds must be an integer"):
        _bounded_ttl(value)
