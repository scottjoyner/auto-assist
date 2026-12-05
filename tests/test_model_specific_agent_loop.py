import unittest
from assistx.model_specific_agent_loop import Binding, Decision, run_loop


class AgentLoopTests(unittest.TestCase):
    def run_case(self, decisions, profile="lfm3", authorize=lambda *_: True):
        events, calls, tools = [], [], []
        answers = iter(decisions)
        def invoke(binding, instruction, request, observations, max_output):
            calls.append((binding, observations, max_output))
            return next(answers)
        def read(binding, name, query):
            tools.append(name)
            return "private evidence"
        result = run_loop(Binding("exact-handle", profile), "private prompt", "req-1",
                          authorize=authorize, invoke=invoke, read_tool=read, emit=events.append)
        return result, events, calls, tools

    def test_evidence_and_receipt(self):
        result, events, calls, tools = self.run_case([
            Decision(tool="trace.read", query="private query"), Decision(text="answer")])
        self.assertEqual(result.status, "completed")
        self.assertEqual(tools, ["trace.read"])
        self.assertEqual(calls[1][1], (("trace.read", "private evidence"),))
        self.assertEqual(calls[0][2], 1024)
        self.assertNotIn("private", str(events))
        self.assertEqual(events[-1]["stage"], "completed")

    def test_profile_budget(self):
        result, _, calls, tools = self.run_case([
            Decision(tool="trace.read", query="a"), Decision(tool="trace.read", query="b")])
        self.assertEqual(result.status, "budget_exhausted")
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(tools), 1)

    def test_qwen_budget(self):
        result, _, calls, _ = self.run_case([Decision(text="answer")], profile="qwen")
        self.assertEqual(result.status, "completed")
        self.assertEqual(calls[0][2], 8192)

    def test_unauthorized_tool(self):
        result, _, _, tools = self.run_case([Decision(tool="shell.exec", query="x")])
        self.assertEqual(result.status, "tool_rejected")
        self.assertEqual(tools, [])

    def test_revocation(self):
        result, _, calls, tools = self.run_case([Decision(tool="trace.read", query="x")],
                                               authorize=lambda _, op: op == "inference")
        self.assertEqual(result.status, "denied")
        self.assertEqual(len(calls), 1)
        self.assertEqual(tools, [])

    def test_no_inference_without_authority(self):
        result, _, calls, _ = self.run_case([], authorize=lambda *_: 1)
        self.assertEqual(result.status, "denied")
        self.assertEqual(calls, [])

    def test_duplicate_tool(self):
        decision = Decision(tool="trace.read", query="x")
        result, _, _, tools = self.run_case([decision, decision], profile="inkling")
        self.assertEqual(result.status, "repeated_tool")
        self.assertEqual(len(tools), 1)

    def test_emit_failure_prevents_invocation(self):
        def fail(event):
            raise IOError("journal unavailable")
        def invoke(*args):
            self.fail("must not invoke")
        with self.assertRaises(IOError):
            run_loop(Binding("model", "lfm3"), "request", "id",
                     authorize=lambda *_: True, invoke=invoke, read_tool=invoke, emit=fail)
