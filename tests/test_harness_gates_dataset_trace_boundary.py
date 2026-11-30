"""Hermetic stdlib tests for the trace-first dataset gate fail-closed boundary.

``dataset_trace_gate`` is a pure helper: no I/O, no clock, no network. These
tests pin its fail-closed contract at the boundary so a future change cannot
silently open fine-tune promotion to missing, malformed, or falsy provenance.
No pytest fixtures or third-party imports are required.
"""

import unittest

from assistx.harness_gates import dataset_trace_gate

REQUIRED = ("ref", "source_session_ids", "redacted", "deduplicated", "held_out_split")


def good():
    return {
        "ref": "auto-finetune/datasets/train.jsonl",
        "source_session_ids": ["sess-1", "sess-2"],
        "redacted": True,
        "deduplicated": True,
        "held_out_split": True,
    }


class DatasetTraceGateBoundary(unittest.TestCase):
    def test_absent_or_non_mapping_is_rejected(self):
        for bad in (None, "", "jsonl", 0, 1, [], ["sess"], (), True):
            with self.subTest(bad=bad):
                ok, reasons = dataset_trace_gate(bad)
                self.assertIs(ok, False)
                self.assertEqual(reasons, ["no dataset provenance recorded"])

    def test_empty_mapping_is_rejected(self):
        ok, reasons = dataset_trace_gate({})
        self.assertIs(ok, False)
        self.assertEqual(reasons, ["no dataset provenance recorded"])

    def test_each_missing_key_is_named(self):
        for key in REQUIRED:
            with self.subTest(missing=key):
                data = good()
                del data[key]
                ok, reasons = dataset_trace_gate(data)
                self.assertIs(ok, False)
                self.assertTrue(any(reasons), "a missing key must always produce a reason")
                self.assertFalse(any("provenance recorded" in r for r in reasons))

    def test_all_missing_keys_are_reported_together(self):
        ok, reasons = dataset_trace_gate({"ref": "d.jsonl"})
        self.assertIs(ok, False)
        joined = " | ".join(reasons)
        for token in ("source session ids", "redacted", "deduplicated", "held-out"):
            self.assertIn(token, joined)

    def test_complete_truthy_provenance_is_accepted(self):
        ok, reasons = dataset_trace_gate(good())
        self.assertIs(ok, True)
        self.assertEqual(reasons, [])

    def test_extra_keys_are_ignored(self):
        data = good()
        data["operator_note"] = "reviewed"
        ok, reasons = dataset_trace_gate(data)
        self.assertIs(ok, True)
        self.assertEqual(reasons, [])

    def test_falsy_values_fail_closed(self):
        falsy = {
            "ref": "",
            "source_session_ids": [],
            "redacted": False,
            "deduplicated": False,
            "held_out_split": False,
        }
        ok, reasons = dataset_trace_gate(falsy)
        self.assertIs(ok, False)
        self.assertEqual(len(reasons), 5)
        self.assertEqual(reasons, [
            "dataset ref missing",
            "not extracted from real sessions (no source session ids)",
            "secrets not redacted",
            "trajectories not deduplicated",
            "no disjoint held-out split",
        ])


if __name__ == "__main__":
    unittest.main()
