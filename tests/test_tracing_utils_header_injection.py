"""Hermetic stdlib characterization of trace-header propagation.

Pure in-process helpers only: no DB, no network, no env mutation, no services.
The contextvar is reset after every test so state cannot leak between cases.
"""
from __future__ import annotations

import unittest

from assistx import tracing_utils
from assistx.tracing_utils import inject_trace_headers, set_trace_context


class _Headers:
    """Minimal duck-typed stand-in for a Starlette Headers mapping."""

    def __init__(self, values):
        self._values = values

    def get(self, key, default=None):
        return self._values.get(key, default)


class _Request:
    def __init__(self, headers):
        self.headers = _Headers(headers)


class InjectTraceHeadersTests(unittest.TestCase):
    def setUp(self):
        token = tracing_utils.trace_id_var.set("")
        self.addCleanup(tracing_utils.trace_id_var.reset, token)

    def test_empty_context_leaves_headers_untouched(self):
        headers = {"Accept": "application/json"}
        out = inject_trace_headers(headers)
        self.assertEqual(out, {"Accept": "application/json"})
        self.assertNotIn("X-Trace-ID", out)

    def test_none_headers_yields_empty_dict_when_context_empty(self):
        self.assertEqual(inject_trace_headers(None), {})

    def test_context_id_is_injected(self):
        tracing_utils.trace_id_var.set("trace-abc")
        out = inject_trace_headers({"Accept": "x"})
        self.assertEqual(out["X-Trace-ID"], "trace-abc")
        self.assertEqual(out["Accept"], "x")

    def test_caller_supplied_trace_header_is_not_overwritten(self):
        # Fail-closed against clobbering an explicit upstream trace id.
        tracing_utils.trace_id_var.set("derived-id")
        out = inject_trace_headers({"X-Trace-ID": "upstream-id"})
        self.assertEqual(out["X-Trace-ID"], "upstream-id")

    def test_input_mapping_is_not_mutated(self):
        tracing_utils.trace_id_var.set("trace-xyz")
        source = {"Accept": "x"}
        out = inject_trace_headers(source)
        self.assertEqual(source, {"Accept": "x"})
        self.assertIsNot(out, source)
        self.assertEqual(out["X-Trace-ID"], "trace-xyz")


class SetTraceContextTests(unittest.TestCase):
    def setUp(self):
        token = tracing_utils.trace_id_var.set("")
        self.addCleanup(tracing_utils.trace_id_var.reset, token)

    def test_trace_header_preferred(self):
        set_trace_context(_Request({"X-Trace-ID": "t1", "X-Correlation-ID": "c1"}))
        self.assertEqual(tracing_utils.trace_id_var.get(), "t1")

    def test_correlation_header_fallback(self):
        set_trace_context(_Request({"X-Correlation-ID": "c1"}))
        self.assertEqual(tracing_utils.trace_id_var.get(), "c1")

    def test_missing_headers_clear_context(self):
        tracing_utils.trace_id_var.set("stale")
        set_trace_context(_Request({}))
        self.assertEqual(tracing_utils.trace_id_var.get(), "")


if __name__ == "__main__":
    unittest.main(verbosity=2)
