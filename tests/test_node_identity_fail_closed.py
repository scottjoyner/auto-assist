"""Hermetic, stdlib-only tests for the fail-closed node-token boundary.

Loads ``src/assistx/node_identity.py`` directly so the test needs neither pytest
fixtures nor the heavy ``assistx.__init__`` boundary installation. No external
services, network, DB, or third-party packages are required.
"""
from __future__ import annotations

import hmac
import importlib.util
import os
import unittest
from pathlib import Path

_SRC = Path(
    os.environ.get(
        "NODE_IDENTITY_SRC",
        Path(__file__).resolve().parents[1] / "src" / "assistx" / "node_identity.py",
    )
)


def _load_module():
    spec = importlib.util.spec_from_file_location("node_identity_under_test", _SRC)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _HmacSpy:
    """Delegate to the real hmac while recording constant-time comparisons."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def compare_digest(self, a: str, b: str) -> bool:
        self.calls.append((a, b))
        return hmac.compare_digest(a, b)


class VerifyNodeTokenFailClosedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.module = _load_module()

    def test_registered_empty_token_is_not_registered(self) -> None:
        # A registered agent with an empty configured token must not admit anyone.
        self.assertEqual(
            self.module.verify_node_token({"node-a": ""}, "node-a", "anything"),
            "node_identity_not_registered",
        )

    def test_registered_none_token_is_not_registered(self) -> None:
        self.assertEqual(
            self.module.verify_node_token({"node-a": None}, "node-a", "anything"),
            "node_identity_not_registered",
        )

    def test_unset_agent_id_is_not_registered(self) -> None:
        # agent_id=None must not fall back to a truthy token from another agent.
        self.assertEqual(
            self.module.verify_node_token({"node-a": "secret-a"}, None, "secret-a"),
            "node_identity_not_registered",
        )

    def test_empty_or_missing_supplied_token_is_invalid(self) -> None:
        tokens = {"node-a": "secret-a"}
        self.assertEqual(self.module.verify_node_token(tokens, "node-a", ""), "node_identity_invalid")
        self.assertEqual(self.module.verify_node_token(tokens, "node-a", None), "node_identity_invalid")

    def test_near_miss_token_is_invalid(self) -> None:
        self.assertEqual(
            self.module.verify_node_token({"node-a": "secret-a"}, "node-a", "secret-a "),
            "node_identity_invalid",
        )

    def test_comparison_uses_constant_time_digest(self) -> None:
        # Security boundary: equality must go through hmac.compare_digest, not ==.
        original = self.module.hmac
        spy = _HmacSpy()
        try:
            self.module.hmac = spy
            self.assertIsNone(self.module.verify_node_token({"node-a": "secret-a"}, "node-a", "secret-a"))
            self.assertEqual(
                self.module.verify_node_token({"node-a": "secret-a"}, "node-a", "wrong"),
                "node_identity_invalid",
            )
        finally:
            self.module.hmac = original
        self.assertEqual(len(spy.calls), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
