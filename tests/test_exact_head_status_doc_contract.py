"""Contract for the exact-head status record: it must never become an attestation.

Reads only docs/EXACT_HEAD_CI_STATUS_20261128.md. Asserts the recorded HEADs are
present and that NO_DATA / not-admitted language survives. No git, network, DB,
or security(traces) file access.
"""
from __future__ import annotations

import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
_DOC = _ROOT / "docs" / "EXACT_HEAD_CI_STATUS_20261128.md"


class ExactHeadStatusDocContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.text = _DOC.read_text(encoding="utf-8")

    def test_current_heads_recorded(self) -> None:
        for head in ("05f9f213", "eb0a0f9", "a6a1041", "cf94fdff1", "965640b"):
            with self.subTest(head=head):
                self.assertIn(head, self.text)

    def test_no_data_markers_preserved(self) -> None:
        self.assertGreaterEqual(self.text.count("NO_DATA"), 3)
        self.assertIn("no production admission", self.text.lower())

    def test_never_claims_ci_or_admission(self) -> None:
        lowered = self.text.lower()
        for forbidden in ("ci passed", "ci green", "ci successful",
                          "production admission granted", "attested green"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, lowered)


if __name__ == "__main__":
    unittest.main()
