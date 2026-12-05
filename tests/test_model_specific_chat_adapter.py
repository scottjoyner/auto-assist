import json
import unittest
from assistx.model_specific_agent_loop import Binding, Decision, run_loop
from assistx.model_specific_chat_adapter import ChatAdapter, InvalidCompletion, decode_decision


def response(value, model="exact-provider", finish="stop"):
    return {"model": model, "choices": [{"finish_reason": finish,
        "message": {"role": "assistant", "content": json.dumps(value)}}]}


class ChatAdapterTests(unittest.TestCase):
    def test_two_rounds(self):
        binding = Binding("admitted-handle", "lfm3")
        calls, events = [], []
        answers = iter([response({"tool": "trace.read", "query": "request 1"}),
                        response({"answer": "done"})])
        def transport(target, body):
            self.assertEqual(target, binding)
            calls.append(body)
            return next(answers)
        adapter = ChatAdapter(binding, "exact-provider", transport, 4096, lambda *_: 100)
        result = run_loop(binding, "find status", "run1", authorize=lambda *_: True,
                          invoke=adapter, read_tool=lambda *_: "verified evidence", emit=events.append)
        self.assertEqual(result.text, "done")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["max_tokens"], 1024)
        self.assertIn("verified evidence", calls[1]["messages"][1]["content"])
        self.assertNotIn("verified evidence", str(events))

    def test_wrong_model(self):
        with self.assertRaises(InvalidCompletion):
            decode_decision(response({"answer":"ok"}, model="other"), "exact-provider")

    def test_truncation(self):
        with self.assertRaises(InvalidCompletion):
            decode_decision(response({"answer":"ok"}, finish="length"), "exact-provider")

    def test_duplicate_keys(self):
        value = response({"answer":"ok"})
        value["choices"][0]["message"]["content"] = '{"answer":"first","answer":"second"}'
        with self.assertRaises(InvalidCompletion):
            decode_decision(value, "exact-provider")

    def test_mixed_answer_tool(self):
        with self.assertRaises(InvalidCompletion):
            decode_decision(response({"answer":"ok","tool":"trace.read","query":"x"}), "exact-provider")

    def test_native_tool_rejected(self):
        value = response({"answer":"ok"})
        value["choices"][0]["message"]["tool_calls"] = [{"id":"x"}]
        with self.assertRaises(InvalidCompletion):
            decode_decision(value, "exact-provider")

    def test_context_gate(self):
        binding = Binding("handle", "qwen")
        def forbidden(*_):
            self.fail("transport must not run")
        adapter = ChatAdapter(binding, "exact-provider", forbidden, 100, lambda *_: 101)
        with self.assertRaises(ValueError):
            adapter(binding, "instruction", "request", (), 100)

    def test_binding_gate(self):
        binding = Binding("handle", "qwen")
        def forbidden(*_):
            self.fail("transport must not run")
        adapter = ChatAdapter(binding, "exact-provider", forbidden, 100, lambda *_: 10)
        with self.assertRaises(ValueError):
            adapter(Binding("different", "qwen"), "instruction", "request", (), 100)
