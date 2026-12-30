"""Hermetic offline tests for ``build_transcript`` in
``src/scripts/summarize_from_segments.py``.

``build_transcript`` is the pure transcript-assembly helper: it filters and
sorts SEGMENT items, optionally interleaves UTTERANCE items tagged LOW_CONF,
strips/skips empty text and joins the result with newlines. The nominated
targets from earlier rounds (``_coerce_json_dict`` in R55, the acceptance and
``run_acceptance`` dispatchers in R49/R52) are already covered, so this slice
pins a different, genuinely uncovered pure helper.

No Neo4j, HTTP, artifact dir, disk or network is touched: every fixture is an
in-memory dict. The module is loaded by exact file path with the stdlib only
and the suite conftest is bypassed for the narrow run.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "src" / "scripts" / "summarize_from_segments.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("summarize_from_segments_r56", _MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def build_transcript():
    return _load_module().build_transcript


def test_utterances_excluded_by_default(build_transcript):
    segs = [{"type": "SEGMENT", "start": 0.0, "end": 1.0, "text": "seg one"}]
    utts = [{"type": "UTTERANCE", "start": 2.0, "end": 3.0, "text": "utt two"}]
    assert build_transcript(segs, utts) == "seg one"
    assert build_transcript(segs, utts, include_utterances=False) == "seg one"


def test_sorts_by_start_then_end_not_insertion_order(build_transcript):
    segs = [
        {"type": "SEGMENT", "start": 5.0, "end": 6.0, "text": "late"},
        {"type": "SEGMENT", "start": 1.0, "end": 9.0, "text": "start1_end9"},
        {"type": "SEGMENT", "start": 1.0, "end": 2.0, "text": "start1_end2"},
    ]
    # ascending (start, end): the smaller end wins a start tie; insertion order
    # is ignored.
    assert build_transcript(segs, []) == "start1_end2\nstart1_end9\nlate"


def test_skips_empty_text_and_strips_surrounding_whitespace(build_transcript):
    segs = [
        {"type": "SEGMENT", "start": 0, "end": 1, "text": "  padded  "},
        {"type": "SEGMENT", "start": 1, "end": 2, "text": ""},
        {"type": "SEGMENT", "start": 2, "end": 3, "text": "   "},
        {"type": "SEGMENT", "start": 3, "end": 4, "text": None},
        {"type": "SEGMENT", "start": 4, "end": 5, "text": "kept"},
    ]
    assert build_transcript(segs, []) == "padded\nkept"


def test_included_utterances_are_low_conf_and_interleaved(build_transcript):
    segs = [
        {"type": "SEGMENT", "start": 0, "end": 1, "text": "seg A"},
        {"type": "SEGMENT", "start": 3, "end": 4, "text": "seg C"},
    ]
    utts = [{"type": "UTTERANCE", "start": 2, "end": 2.5, "text": "utt B"}]
    assert build_transcript(segs, utts, include_utterances=True) == (
        "seg A\n[LOW_CONF] utt B\nseg C"
    )


def test_missing_start_end_default_to_zero_and_sort_first(build_transcript):
    segs = [
        {"type": "SEGMENT", "start": 1, "end": 2, "text": "later"},
        {"type": "SEGMENT", "text": "no times"},
    ]
    assert build_transcript(segs, []) == "no times\nlater"


def test_input_lists_are_not_mutated(build_transcript):
    segs = [
        {"type": "SEGMENT", "start": 1, "end": 2, "text": "b"},
        {"type": "SEGMENT", "start": 0, "end": 1, "text": "a"},
    ]
    utts = [{"type": "UTTERANCE", "start": 3, "end": 4, "text": "u"}]
    segs_before = [dict(s) for s in segs]
    utts_before = [dict(u) for u in utts]
    build_transcript(segs, utts, include_utterances=True)
    assert segs == segs_before
    assert utts == utts_before
