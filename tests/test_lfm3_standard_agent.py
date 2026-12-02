import unittest
from assistx.lfm3_agent_canary import Tool, ToolUnavailable, AgentError
from assistx.lfm3_standard_agent import run_standard_agent, Limits

def scripted(*outputs):
    it=iter(outputs)
    return lambda *_: next(it)

class StandardTests(unittest.TestCase):
    def setUp(self):
        self.tools={"fleet_status":Tool("status", lambda _: {"online":1}),
                    "runtime_health":Tool("health", lambda _: {"healthy":2})}
    def test_direct(self):
        r=run_standard_agent("hi",scripted('{"action":"final"}','{"answer":"Hello!"}'),self.tools)
        self.assertEqual((r["status"],r["answer"],r["metrics"]["model_calls"]),("completed","Hello!",2))
        self.assertEqual(r["activity"],[])
    def test_two_tools(self):
        r=run_standard_agent("both",scripted('{"action":"fleet_status"}','{"action":"runtime_health"}','{"answer":"done"}'),self.tools)
        self.assertEqual([x["action"] for x in r["activity"]],["fleet_status","runtime_health"])
        self.assertEqual(r["status"],"completed")
    def test_repeat_rejected(self):
        r=run_standard_agent("both",scripted('{"action":"fleet_status"}','{"action":"fleet_status"}','{"answer":"done"}'),self.tools)
        self.assertEqual(r["status"],"partial")
        self.assertEqual(len(r["activity"]),1)
        self.assertEqual(r["stop_reason"],"controller_invalid_route")
    def test_budget(self):
        r=run_standard_agent("both",scripted('{"action":"fleet_status"}','{"answer":"one"}'),self.tools,limits=Limits(max_tools=1))
        self.assertEqual(r["stop_reason"],"tool_budget")
        self.assertEqual(r["status"],"partial")
    def test_unknown(self):
        r=run_standard_agent("hi",scripted('{"action":"shell"}','{"answer":"hi"}'),self.tools)
        self.assertEqual(r["status"],"partial")
        self.assertEqual(r["activity"],[])
    def test_failure(self):
        def fail(_): raise ToolUnavailable("timeout")
        r=run_standard_agent("status",scripted('{"action":"fleet_status"}','{"answer":"unknown"}'),{"fleet_status":Tool("s",fail)})
        self.assertEqual(r["status"],"partial")
        self.assertEqual(r["activity"][0]["error"],"timeout")
    def test_final_rejected(self):
        r=run_standard_agent("hi",scripted('{"action":"final"}','{"answer":"<think>secret</think>"}'),self.tools)
        self.assertEqual(r["status"],"blocked")
        self.assertNotIn("secret",str(r))
    def test_evidence_budget(self):
        r=run_standard_agent("status",scripted('{"action":"fleet_status"}','{"answer":"unknown"}'),
          {"fleet_status":Tool("s",lambda _:{"x":"x"*2000})},limits=Limits(max_evidence_bytes=256))
        self.assertEqual(r["activity"][0]["error"],"invalid_response")
    def test_original_query(self):
        seen=[]
        def worker(args): seen.append(args);return {"answer":"ok"}
        r=run_standard_agent("original",scripted('{"action":"delegate"}','{"answer":"ok"}'),{"delegate":Tool("d",worker)})
        self.assertEqual(seen,[{"task":"original"}])
        self.assertEqual(r["status"],"completed")
    def test_no_model_receipt_forgery(self):
        r=run_standard_agent("hi",scripted('{"action":"final","activity":[]}','{"answer":"hi"}'),self.tools)
        self.assertEqual(r["status"],"partial")
    def test_reject_unsupported_tools(self):
        with self.assertRaises(AgentError):
            run_standard_agent("hi",scripted(),{"shell":Tool("x",lambda _: {})})
    def test_invalid_limits(self):
        with self.assertRaises(ValueError): Limits(max_tools=100)


class VerificationTests(unittest.TestCase):
    def test_wrong_worker_result_corrected(self):
        from assistx.lfm3_agent_verification import verify_integer_range
        query="Check inference endpoint health and delegate this calculation to the other worker: sum integers 1 to 100."
        tools={
            "runtime_health":Tool("health",lambda _:{"endpoints":[{"role":"controller","health":"healthy"},{"role":"worker","health":"healthy"}]}),
            "delegate":Tool("delegate",lambda _:{"integer_result":4950}),
        }
        r=run_standard_agent(query,scripted('{"action":"runtime_health"}','{"action":"delegate"}','{"answer":"4950"}'),tools,verifier=verify_integer_range)
        self.assertEqual(r["status"],"partial")
        self.assertEqual(r["verification"]["status"],"corrected")
        self.assertEqual(r["verification"]["reason"],"delegate_mismatch")
        self.assertIn("5,050",r["answer"])
        self.assertNotIn("4950",r["answer"])
        self.assertEqual(r["activity"][1]["status"],"ok")

    def test_verified_result_uses_trusted_rendering(self):
        from assistx.lfm3_agent_verification import verify_integer_range
        q="Delegate this calculation to the other worker: sum integers 1 to 100."
        r=run_standard_agent(q,scripted('{"action":"delegate"}','{"answer":"4950"}'),{"delegate":Tool("d",lambda _:{"integer_result":5050})},verifier=verify_integer_range)
        self.assertEqual(r["verification"]["status"],"verified")
        self.assertIn("5,050",r["answer"])
        self.assertNotIn("4950",r["answer"])

    def test_missing_required_delegation_is_partial(self):
        from assistx.lfm3_agent_verification import verify_integer_range
        r=run_standard_agent("Delegate this calculation to the other worker: sum integers 1 to 100.",scripted('{"action":"final"}','{"answer":"5050"}'),{"delegate":Tool("d",lambda _: {})},verifier=verify_integer_range)
        self.assertEqual(r["status"],"partial")
        self.assertEqual(r["verification"]["reason"],"delegate_unverified")

    def test_unsupported_task_never_claims_verification(self):
        from assistx.lfm3_agent_verification import verify_integer_range
        r=run_standard_agent("What is gravity?",scripted('{"answer":"Attraction."}'),{},verifier=verify_integer_range)
        self.assertEqual(r["verification"]["status"],"not_checked")

    def test_verifier_exception_blocks_answer(self):
        def fail(*_): raise RuntimeError("private")
        r=run_standard_agent("hi",scripted('{"answer":"unsafe"}'),{},verifier=fail)
        self.assertEqual(r["status"],"blocked")
        self.assertNotIn("unsafe",r["answer"])
        self.assertEqual(r["verification"]["status"],"failed")


    def test_typed_integer_contract(self):
        from assistx.lfm3_agent_verification import parse_integer_result
        self.assertEqual(parse_integer_result('{"integer_result":5050}'),5050)
        for raw in ('{"integer_result":"5050"}','{"integer_result":true}',
                    '{"integer_result":5050,"extra":1}','{"integer_result":5050.0}',
                    '{"integer_result":5,"integer_result":5050}'):
            with self.assertRaises(ToolUnavailable):
                parse_integer_result(raw)


if __name__=="__main__":unittest.main()
