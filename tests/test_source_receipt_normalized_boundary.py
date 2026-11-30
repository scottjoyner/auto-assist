"""Hermetic stdlib tests for the source-receipt request-boundary helper.

No Neo4j, sockets, pytest, services or network are used. Only the pure
``_normalized`` validator/digest helper is exercised, including its fail-closed
rejection of malformed or unsafe inputs.
"""
from __future__ import annotations

import unittest

from assistx.hermes_source_generation_research import GenerationProtocolError
from assistx.hermes_source_receipt_research import _normalized

KEY = "4f36489f-3b2c-4410-a22f-acf5467528a1"  # canonical lowercase v4 UUID


def _valid(**overrides):
    params = dict(
        operation="heartbeat",
        receipt_key=KEY,
        expected_generation=2,
        task_id="synthetic-task",
        claim_id="synthetic-claim",
        session_id="synthetic-session",
        attempt=1,
        ttl_ms=15000,
    )
    params.update(overrides)
    return params


class NormalizedBoundaryTests(unittest.TestCase):
    def test_heartbeat_request_shape_and_digest(self):
        digest, request = _normalized(**_valid())
        self.assertEqual(request, {
            "operation": "heartbeat",
            "expected_generation": 2,
            "task_id": "synthetic-task",
            "claim_id": "synthetic-claim",
            "session_id": "synthetic-session",
            "attempt": 1,
            "ttl_ms": 15000,
        })
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertNotIn("receipt_key", request)

    def test_digest_is_deterministic(self):
        self.assertEqual(_normalized(**_valid())[0], _normalized(**_valid())[0])

    def test_digest_binds_every_request_field(self):
        base = _normalized(**_valid())[0]
        for field, value in (
            ("operation", "complete"),
            ("expected_generation", 3),
            ("task_id", "other-task"),
            ("claim_id", "other-claim"),
            ("session_id", "other-session"),
            ("attempt", 2),
            ("ttl_ms", 15001),
        ):
            overrides = {field: value}
            if field == "operation":
                overrides["ttl_ms"] = None
            with self.subTest(field=field):
                self.assertNotEqual(base, _normalized(**_valid(**overrides))[0])

    def test_complete_omits_ttl(self):
        _, request = _normalized(**_valid(operation="complete", ttl_ms=None))
        self.assertNotIn("ttl_ms", request)
        self.assertEqual(request["operation"], "complete")

    def test_fail_closed_on_malformed_input(self):
        bad = (
            {"operation": "delete"},
            {"operation": None},
            {"receipt_key": "not-a-uuid"},
            {"receipt_key": KEY.upper()},
            {"receipt_key": "00000000-0000-1000-8000-000000000000"},
            {"receipt_key": None},
            {"expected_generation": -1},
            {"expected_generation": True},
            {"attempt": 0},
            {"attempt": "1"},
            {"task_id": "bad id"},
            {"task_id": "x" * 129},
            {"claim_id": ""},
            {"session_id": "bad/id"},
            {"ttl_ms": 999},
            {"ttl_ms": 60001},
            {"ttl_ms": "15000"},
            {"ttl_ms": None},
            {"operation": "complete"},
        )
        for overrides in bad:
            with self.subTest(**overrides):
                with self.assertRaises(GenerationProtocolError):
                    _normalized(**_valid(**overrides))


if __name__ == "__main__":
    unittest.main(verbosity=2)
