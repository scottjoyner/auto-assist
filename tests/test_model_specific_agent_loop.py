import unittest
from assistx.model_specific_agent_loop import Binding, Decision, ReportedUsage, run_loop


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


    def test_publication_revoked(self):
        result, events, calls, _ = self.run_case([Decision(text="private answer")],
                                               authorize=lambda _, op: op != "deliver")
        self.assertEqual(result.status, "denied")
        self.assertEqual(result.text, "")
        self.assertEqual(len(calls), 1)
        self.assertNotIn("private", str(events))

    def test_provider_usage_zero_and_unknown(self):
        result, events, _, _ = self.run_case([Decision(text="answer", usage=ReportedUsage(0, 2, 2))])
        row = next(e for e in events if e["stage"] == "inference_completed")
        self.assertEqual(row["prompt_tokens"], 0)
        self.assertEqual(row["total_tokens"], 2)
        self.assertEqual(row["usage_source"], "provider_reported")
        _, events, _, _ = self.run_case([Decision(text="answer", usage=ReportedUsage(True, 2, 3))])
        self.assertNotIn("total_tokens", next(e for e in events if e["stage"] == "inference_completed"))

    def test_ambiguous_effect_does_not_retry(self):
        events, calls = [], []
        def invoke(*_):
            calls.append(1)
            raise TimeoutError("private detail")
        result = run_loop(Binding("model","qwen"), "prompt", "run", authorize=lambda *_: True,
                          invoke=invoke, read_tool=invoke, emit=events.append)
        self.assertEqual(result.status,"unconfirmed")
        self.assertEqual(calls,[1])
        self.assertEqual(events[-1]["stage"],"inference_unconfirmed")
        self.assertNotIn("private",str(events))

    def test_revocation_after_durable_start_prevents_effect(self):
        events = []
        def authorize(_,operation):
            return not events
        def forbidden(*_):
            self.fail("must not invoke")
        result = run_loop(Binding("model","qwen"), "prompt","run", authorize=authorize,
                          invoke=forbidden,read_tool=forbidden,emit=events.append)
        self.assertEqual(result.status,"denied")
