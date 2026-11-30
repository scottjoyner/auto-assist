"""Stdlib-only, hermetic fail-closed checks for ``assistx.policy.tool_allowed``.

No external services, database, network, or pytest plugins are required.
Run with:

    PYTHONPATH=src python3 -m unittest tests.test_policy_stdlib
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

import assistx.policy as policy
from assistx.policy import tool_allowed


class ToolAllowedFailClosedTests(unittest.TestCase):
    def test_allowlisted_tools_are_permitted(self) -> None:
        for name in policy.DEFAULT_POLICY:
            with self.subTest(name=name):
                ok, reason = tool_allowed(name, {})
                self.assertTrue(ok, f"{name} should be permitted")
                self.assertEqual(reason, "")

    def test_unknown_tool_is_denied(self) -> None:
        ok, reason = tool_allowed("not-a-registered-tool", {})
        self.assertFalse(ok)
        self.assertIn("not-a-registered-tool", reason)

    def test_payload_cannot_self_authorize(self) -> None:
        # Caller-supplied payload keys must never promote an unregistered tool.
        ok, _ = tool_allowed("shell", {"allowed": True})
        self.assertFalse(ok)
        ok, _ = tool_allowed("not-a-registered-tool", {"allowed": True})
        self.assertFalse(ok)

    def test_rule_without_allowed_flag_fails_closed(self) -> None:
        with patch.dict(policy.DEFAULT_POLICY, {"half_configured": {}}):
            ok, reason = tool_allowed("half_configured", {})
            self.assertFalse(ok)
            self.assertIn("half_configured", reason)

    def test_explicit_deny_rule_fails_closed(self) -> None:
        with patch.dict(policy.DEFAULT_POLICY, {"disabled": {"allowed": False}}):
            ok, _ = tool_allowed("disabled", {})
            self.assertFalse(ok)

    def test_missing_policy_fails_closed_without_silent_fallback(self) -> None:
        # If the policy table is absent/empty, there is no implicit allow-list:
        # even normally-permitted tools must be denied, with a named reason.
        with patch.dict(policy.DEFAULT_POLICY, {}, clear=True):
            for name in ("python", "web_search", "write_text"):
                with self.subTest(name=name):
                    ok, reason = tool_allowed(name, {})
                    self.assertFalse(ok, f"{name} must fail closed on empty policy")
                    self.assertIn(name, reason)


if __name__ == "__main__":
    unittest.main()
