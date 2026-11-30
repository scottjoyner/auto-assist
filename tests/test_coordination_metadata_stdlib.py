"""Stdlib-only fail-closed checks for provenance metadata builders.

These tests avoid pytest fixtures and external services so the fail-closed
metadata boundary can be verified in isolation. Runtime behavior is unchanged.
"""
from __future__ import annotations

import unittest

from assistx import coordination_metadata as cm


class JsonDictFailClosedTests(unittest.TestCase):
    def test_non_dict_inputs_become_empty_dict(self):
        for value in (None, 0, 1.5, True, [], ["a"], (), object()):
            self.assertEqual(cm._json_dict(value), {})

    def test_malformed_or_nondict_json_string_becomes_empty_dict(self):
        for text in ("", "   ", "{not json", "[1, 2]", '"text"', "42", "null"):
            self.assertEqual(cm._json_dict(text), {})

    def test_dict_input_is_copied_not_aliased(self):
        original = {"a": 1}
        out = cm._json_dict(original)
        self.assertEqual(out, {"a": 1})
        out["b"] = 2
        self.assertNotIn("b", original)

    def test_dict_json_string_is_parsed(self):
        self.assertEqual(cm._json_dict('{"a": 1}'), {"a": 1})


class MetadataBuilderFailClosedTests(unittest.TestCase):
    def test_event_metadata_with_malformed_structured_fields(self):
        meta = cm.build_event_request_metadata({
            "event_id": "evt-1",
            "subject": "{broken json",
            "privacy": "not-a-dict",
        })
        self.assertEqual(meta["event_id"], "evt-1")
        self.assertEqual(meta["subject_kind"], "unknown")
        self.assertEqual(meta["subject_id"], "evt-1")
        self.assertFalse(meta["pii"])
        self.assertEqual(meta["privacy_class"], "unknown")

    def test_task_metadata_with_malformed_metadata_string(self):
        meta = cm.build_task_candidate_metadata({
            "task_id": "task-1",
            "metadata": "[not a dict]",
        })
        self.assertEqual(meta["request"]["task_id"], "task-1")
        self.assertEqual(meta["task"]["task_id"], "task-1")
        self.assertEqual(meta["context"]["contract"], "assistx.task_candidate_metadata.v1")
        self.assertEqual(meta["context"]["source"], "assistx")
        self.assertEqual(meta["task"]["metadata"], {})

    def test_event_metadata_preserves_existing_sections(self):
        meta = cm.build_event_metadata(
            {"event_id": "evt-2"}, {"context": {"pinned": "yes"}}
        )
        self.assertEqual(meta["context"]["pinned"], "yes")
        self.assertEqual(meta["context"]["contract"], "assistx.event_metadata.v1")
        self.assertEqual(meta["request"]["event_id"], "evt-2")


if __name__ == "__main__":
    unittest.main()
