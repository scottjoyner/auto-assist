"""Fail-closed contract for provider output-integrity reason codes.

Why this exists
---------------
``assistx.llm.output_integrity`` is the single decision point for whether a
provider's HTTP 200 answer earns *healthy-success credit*. Its reason codes are
an append-only, closed register: ``OK`` is the only usable outcome and every
defect reason must fail closed. A future edit can break that invariant without
breaking any existing ``classify_text`` example (for example by adding a reason
code but not registering it, or by widening ``is_usable``), so this test asserts
the invariant itself rather than another list of sample strings.

Scope: stdlib only. The target module is loaded by exact file path, so this
test does not import the ``assistx`` package, ``pytest`` or ``conftest.py``, and
performs no I/O beyond reading that one source file. Run it from this scratch
copy (or any checkout with the same src/tests layout) with::

    python -m unittest -v tests/test_output_integrity_fail_closed_contract.py
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_TARGET = _ROOT / "src" / "assistx" / "llm" / "output_integrity.py"


def _load_target():
    spec = importlib.util.spec_from_file_location("output_integrity_under_test", _TARGET)
    if spec is None or spec.loader is None:
        raise AssertionError(f"cannot load {_TARGET}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_INTEGRITY = _load_target()


class OutputIntegrityFailClosedContract(unittest.TestCase):
    def test_reason_register_is_closed_and_immutable(self):
        register = _INTEGRITY.DEFECT_REASONS
        self.assertIsInstance(register, frozenset)
        self.assertEqual(_INTEGRITY.OK, "ok")
        self.assertNotIn(_INTEGRITY.OK, register)
        for name in (
            "EMPTY_CONTENT",
            "WHITESPACE_ONLY",
            "NON_TEXT_CONTENT",
            "UNDECODABLE_TEXT",
            "MOJIBAKE_TEXT",
            "PLACEHOLDER_RUN",
        ):
            self.assertIn(getattr(_INTEGRITY, name), register, name)

    def test_every_registered_defect_reason_is_unusable(self):
        for reason in sorted(_INTEGRITY.DEFECT_REASONS):
            with self.subTest(reason=reason):
                self.assertFalse(_INTEGRITY.is_usable(reason))

    def test_unregistered_reasons_fail_closed(self):
        # A typo, a future code that was never registered, or a non-string must
        # never be treated as usable success.
        for reason in ("", "OK", "ok ", "unknown", 0, None):
            with self.subTest(reason=reason):
                self.assertFalse(_INTEGRITY.is_usable(reason))

    def test_classify_text_never_returns_an_unregistered_code(self):
        replacement = chr(0xFFFD)
        mojibake = "caf\u00e9".encode("utf-8").decode("latin-1")
        samples = (
            None,
            {},
            [],
            0,
            "",
            "   \n\t ",
            "a real answer",
            "????",
            replacement,
            "answer " + replacement,
            mojibake,
            "caf\u00e9 \u2014 ok",
            "\u00c3\u00a9",
        )
        allowed = frozenset({_INTEGRITY.OK}) | _INTEGRITY.DEFECT_REASONS
        for value in samples:
            with self.subTest(value=repr(value)):
                reason = _INTEGRITY.classify_text(value)
                self.assertIn(reason, allowed)
                self.assertEqual(_INTEGRITY.is_usable(reason), reason == _INTEGRITY.OK)


if __name__ == "__main__":
    unittest.main()
