"""Hermetic, stdlib-only tests for the fail-closed claim fencing boundary.

The helpers in ``strict_claims.py`` decide whether a worker mutation must carry
a ``claim_id``. These tests pin the *fail-closed* property: an unrecognised or
mistyped mode value must never silently disable fencing, and the explicit legacy
allowlist is the only bypass. The module is loaded directly by path so importing
the ``assistx`` package (which installs runtime boundary hooks at import time)
is avoided entirely.
"""

from __future__ import annotations

import importlib.util
import os
import pathlib
import sys
import unittest
from unittest.mock import patch

_SRC = pathlib.Path(__file__).resolve().parents[1] / "src" / "assistx" / "strict_claims.py"
_spec = importlib.util.spec_from_file_location("strict_claims_under_test", _SRC)
strict_claims = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = strict_claims
_spec.loader.exec_module(strict_claims)

MODE = "ASSISTX_REQUIRE_WORKER_CLAIM_ID"
REQUIRED = "ASSISTX_CLAIM_REQUIRED_AGENTS"
LEGACY = "ASSISTX_LEGACY_CLAIMLESS_AGENTS"


class ModeParsingTests(unittest.TestCase):
    def test_default_is_modern(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(strict_claims._mode(), "modern")

    def test_disable_tokens(self) -> None:
        for token in ("0", "false", "no", "off", "disabled", " FALSE ", "Off"):
            with self.subTest(token=token), patch.dict(os.environ, {MODE: token}, clear=True):
                self.assertEqual(strict_claims._mode(), "disabled")

    def test_strict_tokens(self) -> None:
        for token in ("all", "strict", " STRICT ", "All"):
            with self.subTest(token=token), patch.dict(os.environ, {MODE: token}, clear=True):
                self.assertEqual(strict_claims._mode(), "all")

    def test_unknown_and_empty_tokens_fail_closed_to_modern(self) -> None:
        # A typo, an empty value, or an unexpected token must NOT disable fencing.
        for token in ("typo", "garbage", "", "2", "yes?", "none", "not-a-mode"):
            with self.subTest(token=token), patch.dict(os.environ, {MODE: token}, clear=True):
                self.assertEqual(strict_claims._mode(), "modern")


class AgentListParsingTests(unittest.TestCase):
    def test_required_agents_default(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(strict_claims._required_agents(), {"fleet-executor"})

    def test_required_agents_parses_and_trims(self) -> None:
        with patch.dict(os.environ, {REQUIRED: " fleet-executor , writer , , reviewer "}, clear=True):
            self.assertEqual(
                strict_claims._required_agents(),
                {"fleet-executor", "writer", "reviewer"},
            )

    def test_legacy_agents_default_empty(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(strict_claims._legacy_agents(), set())

    def test_legacy_agents_parses_and_trims(self) -> None:
        with patch.dict(os.environ, {LEGACY: " old-agent , , another "}, clear=True):
            self.assertEqual(strict_claims._legacy_agents(), {"old-agent", "another"})


class ClaimRequiredBoundaryTests(unittest.TestCase):
    def test_modern_mode_requires_only_default_agent(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertTrue(strict_claims._claim_required("fleet-executor"))
            self.assertFalse(strict_claims._claim_required("some-other-agent"))

    def test_all_mode_requires_every_non_legacy_agent(self) -> None:
        with patch.dict(os.environ, {MODE: "all"}, clear=True):
            for agent in ("fleet-executor", "writer", "unknown-agent"):
                with self.subTest(agent=agent):
                    self.assertTrue(strict_claims._claim_required(agent))

    def test_disabled_mode_requires_nothing(self) -> None:
        with patch.dict(os.environ, {MODE: "disabled"}, clear=True):
            for agent in ("fleet-executor", "any-agent"):
                with self.subTest(agent=agent):
                    self.assertFalse(strict_claims._claim_required(agent))

    def test_legacy_allowlist_is_the_only_bypass_even_in_all_mode(self) -> None:
        with patch.dict(os.environ, {MODE: "all", LEGACY: "legacy-a, legacy-b"}, clear=True):
            self.assertFalse(strict_claims._claim_required("legacy-a"))
            self.assertFalse(strict_claims._claim_required("legacy-b"))
            self.assertTrue(strict_claims._claim_required("fleet-executor"))

    def test_unknown_mode_does_not_widen_the_bypass(self) -> None:
        with patch.dict(os.environ, {MODE: "totally-wrong"}, clear=True):
            self.assertTrue(strict_claims._claim_required("fleet-executor"))
            self.assertFalse(strict_claims._claim_required("unlisted-agent"))


if __name__ == "__main__":
    unittest.main()
