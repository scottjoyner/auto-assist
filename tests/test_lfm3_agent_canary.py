import pytest
from assistx.lfm3_agent_canary import AgentError, parse_json
import unittest
from assistx.lfm3_agent_canary import AgentError, Tool, ToolUnavailable, run_agent

def scripted(*outputs):
    responses = iter(outputs)
    return lambda *_: next(responses)

class CanaryTests(unittest.TestCase):
    def test_final(self):
        r = run_agent("Hi", scripted('{"action":"final"}','{"answer":"Hello!"}'), {})
        self.assertEqual(r["answer"], "Hello!")
    def test_tool(self):
        r = run_agent("fleet?", scripted('{"action":"fleet_status"}','{"answer":"One node online."}'),
                      {"fleet_status": Tool("status", lambda _: {"online":1})})
        self.assertEqual(r["trace"]["tool_status"], "ok")
    def test_delegation_original_query(self):
        called = []
        def delegate(args):
            called.append(args)
            return {"answer":"result"}
        run_agent("original", scripted('{"action":"delegate"}','{"answer":"result"}'),
                  {"delegate":Tool("delegate", delegate)})
        self.assertEqual(called, [{"task":"original"}])
    def test_unknown_tool(self):
        with self.assertRaises(AgentError):
            run_agent("Hi", scripted('{"action":"shell"}'), {})
    def test_extra_args(self):
        with self.assertRaises(AgentError):
            run_agent("Hi", scripted('{"action":"final","args":{"url":"bad"}}'), {})
    def test_duplicate_keys(self):
        with self.assertRaises(AgentError):
            run_agent("Hi", scripted('{"action":"final","action":"shell"}'), {})
    def test_malformed_route(self):
        with self.assertRaises(AgentError):
            run_agent("Hi", scripted("not JSON"), {})
    def test_reasoning_leak(self):
        with self.assertRaises(AgentError):
            run_agent("Hi", scripted('{"action":"final"}','{"answer":"<think>hidden</think>"}'), {})
    def test_plain_reasoning_leak(self):
        with self.assertRaises(AgentError):
            run_agent("Hi", scripted('{"action":"final"}','{"answer":"The user just said hello."}'), {})
    def test_tool_failure(self):
        def fail(_): raise RuntimeError("secret")
        r=run_agent("status", scripted('{"action":"fleet_status"}','{"answer":"Unavailable."}'),
                    {"fleet_status":Tool("status",fail)})
        self.assertEqual(r["trace"]["tool_status"],"unavailable")
        self.assertIn("unverified local answer", r["answer"])
    def test_safe_failure_receipt(self):
        def fail(_): raise ToolUnavailable("incomplete")
        r=run_agent("status", scripted('{"action":"fleet_status"}','{"answer":"Unavailable."}'),
                    {"fleet_status":Tool("status",fail)})
        self.assertEqual(r["trace"]["tool_error"], "incomplete")
        self.assertGreaterEqual(r["trace"]["tool_ms"], 0)
        self.assertEqual(len(r["trace"]["request_id"]), 32)
    def test_no_raw_error_receipt(self):
        def fail(_): raise RuntimeError("private endpoint")
        r=run_agent("status", scripted('{"action":"fleet_status"}','{"answer":"Unavailable."}'),
                    {"fleet_status":Tool("status",fail)})
        self.assertEqual(r["trace"]["tool_error"], "tool_error")
        self.assertNotIn("private endpoint", str(r))
    def test_final_extra_field(self):
        with self.assertRaises(AgentError):
            run_agent("Hi", scripted('{"action":"final"}','{"answer":"hi","reasoning":"hidden"}'), {})
    def test_non_string_args(self):
        with self.assertRaises(AgentError):
            run_agent("Hi", scripted('{"action":"delegate","args":{"task":12}}'), {"delegate":Tool("delegate",lambda _: {})})

if __name__ == "__main__": unittest.main()


def test_parse_json_explicit_max_length_is_bounded():
    assert parse_json('{"ok":true}', max_length=32) == {"ok": True}
    with pytest.raises(AgentError): parse_json('{"ok":true}', max_length=4)
    with pytest.raises(AgentError): parse_json('{"ok":true}', max_length=131073)
    with pytest.raises(AgentError): parse_json('{"ok":true}', max_length=True)
