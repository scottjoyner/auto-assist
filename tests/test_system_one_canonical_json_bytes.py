"""Pure contract pins for System-One canonical receipt bytes.

canonical_json_bytes() is deterministic and I/O-free. The existing receipt
tests hash its output with sha256_json(), which is self-referential: a change
to the canonicalization rules would change both sides and go unnoticed. These
cases pin the byte-level contract directly using only in-memory values.
"""
from __future__ import annotations

import pytest
from pydantic import BaseModel

from assistx.system_one_receipt import canonical_json_bytes


def test_keys_sorted_and_compact_with_trailing_newline():
    assert canonical_json_bytes({"b": 1, "a": 2}) == b'{"a":2,"b":1}\n'


def test_insertion_order_does_not_change_bytes():
    assert canonical_json_bytes({"a": 2, "b": 1}) == canonical_json_bytes(
        {"b": 1, "a": 2}
    )


def test_non_ascii_is_utf8_not_backslash_escaped():
    assert canonical_json_bytes({"k": "caf\u00e9"}) == (
        '{"k":"caf\u00e9"}\n'
    ).encode("utf-8")


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_nonfinite_floats_fail_closed(value):
    with pytest.raises(ValueError):
        canonical_json_bytes({"x": value})


def test_base_model_is_dumped_in_json_mode_before_encoding():
    class Sample(BaseModel):
        b: int
        a: str | None = None

    assert canonical_json_bytes(Sample(b=2, a="x")) == b'{"a":"x","b":2}\n'
