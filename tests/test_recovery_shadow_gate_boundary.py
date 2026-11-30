"""Hermetic stdlib boundary test for the recovery shadow-mode env gate.

The module is loaded directly from the source tree so the AssistX package
startup boundaries, services, database, network and credentials are untouched.
"""
from __future__ import annotations

import importlib.util
import os
import unittest
from pathlib import Path
from unittest.mock import patch

_SOURCE = (
    Path(__file__).resolve().parents[1] / "src" / "assistx" / "recovery_mode.py"
)
_ENV = "ASSISTX_RECOVERY_SHADOW_MODE"


def _load_recovery_mode():
    spec = importlib.util.spec_from_file_location(
        "_assistx_recovery_mode_under_test", _SOURCE
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RecoveryShadowGateBoundary(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.module = _load_recovery_mode()

    def _enabled(self, value=None, *, unset=False):
        with patch.dict(os.environ, {}, clear=True):
            if not unset:
                os.environ[_ENV] = value
            return self.module.recovery_shadow_enabled()

    def test_absent_variable_is_fail_closed(self):
        self.assertFalse(self._enabled(unset=True))

    def test_only_explicit_truthy_tokens_enable(self):
        for token in ("1", "TRUE", " true ", "yes", "ON"):
            with self.subTest(token=token):
                self.assertTrue(self._enabled(token))

    def test_unknown_or_ambiguous_values_fail_closed(self):
        for token in ("", "0", "false", "off", "no", "tru", "enable", "2"):
            with self.subTest(token=token):
                self.assertFalse(self._enabled(token))

    def test_gate_is_evaluated_at_call_time(self):
        with patch.dict(os.environ, {}, clear=True):
            os.environ[_ENV] = "false"
            self.assertFalse(self.module.recovery_shadow_enabled())
            os.environ[_ENV] = "yes"
            self.assertTrue(self.module.recovery_shadow_enabled())
            os.environ[_ENV] = "no"
            self.assertFalse(self.module.recovery_shadow_enabled())


if __name__ == "__main__":
    unittest.main()
