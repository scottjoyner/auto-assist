"""Hermetic stdlib coverage for the fleet worker's fail-closed capability boundary.

A reachable LM Studio listener that advertises zero (or malformed) models must
not be advertised as an ``llm``/``lmstudio`` node. Transport and ``which``
probes are patched out: no network, subprocess, or service is used.
"""
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from assistx import fleet_node_agent as agent


class CapabilityFailClosedTest(unittest.TestCase):
    def _caps(self, status, body):
        def fake_http(method, url, **kwargs):
            self.assertEqual("GET", method)
            self.assertTrue(url.endswith("/v1/models"))
            return status, body

        with patch.object(agent, "_http", fake_http), \
                patch.object(agent.subprocess, "run",
                             return_value=SimpleNamespace(returncode=0)), \
                patch.dict(os.environ, {"FLEET_CAPABILITIES": ""}, clear=False):
            return agent._detect_capabilities("http://local:1234")

    def test_zero_models_is_not_inference_capable(self):
        caps, models = self._caps(200, {"data": []})
        self.assertEqual([], models)
        self.assertNotIn("llm", caps)
        self.assertNotIn("lmstudio", caps)

    def test_malformed_or_failed_discovery_is_not_inference_capable(self):
        cases = [
            (200, {"data": "llm"}),
            (200, {"data": [{"id": ""}]}),
            (200, {"data": [{"id": 7}]}),
            (200, {"detail": "no data"}),
            (500, {}),
            (0, {}),
        ]
        for status, body in cases:
            with self.subTest(status=status, body=body):
                caps, models = self._caps(status, body)
                self.assertEqual([], models)
                self.assertNotIn("llm", caps)
                self.assertNotIn("lmstudio", caps)

    def test_real_model_id_grants_llm_capability(self):
        caps, models = self._caps(200, {"data": [{"id": "model-a"}, {"id": "  "}]})
        self.assertEqual(["model-a"], models)
        self.assertIn("llm", caps)
        self.assertIn("lmstudio", caps)


if __name__ == "__main__":
    unittest.main()
