import json
import unittest
from assistx.lfm3_agent_canary import Tool, ToolUnavailable
from assistx.lfm3_fleet_evidence import fleet_presence, receipt_summary, fetch_receipts, operational_requirements, render_fleet_report
from assistx.lfm3_standard_agent import run_standard_agent
from assistx.mobile_standard_agent import StandardAgentResponse

class EvidenceTests(unittest.TestCase):
    def test_presence_includes_self_offline_and_unknown(self):
        data={"Self":{"HostName":"self","Online":True,"TailscaleIPs":["private"]},
              "Peer":{"a":{"HostName":"offline","Online":False},"b":{"HostName":"unknown"}}}
        r=fleet_presence(data)
        self.assertEqual(r["online_nodes"],["self"])
        self.assertEqual({x["presence"] for x in r["nodes"]},{"online","offline","unknown"})
        self.assertNotIn("private",str(r))
    def test_receipt_minimization(self):
        r=receipt_summary({"schema_version":1,"stored_event_count":10,"projection_pending_count":2,"projection_enabled":True,"store_id":"private","latitude":42})
        self.assertEqual(r["stored_event_count"],10)
        self.assertNotIn("private",str(r))
        self.assertEqual(r["device_local_queues"],"unavailable")
    def test_reject_bad_count(self):
        with self.assertRaises(ToolUnavailable):
            receipt_summary({"schema_version":1,"stored_event_count":True,"projection_pending_count":2,"projection_enabled":True})
    def test_https_required(self):
        with self.assertRaises(ToolUnavailable):
            fetch_receipts("http://localhost",b"secret")
    def test_signed_request(self):
        import hashlib,hmac
        class Response:
            def __enter__(self):return self
            def __exit__(self,*_):pass
            def read(self,n):return b'{"schema_version":1,"stored_event_count":12,"projection_pending_count":3,"projection_enabled":true}'
        class Opener:
            def open(self,req,timeout):
                self.req=req
                return Response()
        o=Opener()
        r=fetch_receipts("https://example.test",b"secret",opener=o)
        h={k.lower():v for k,v in o.req.header_items()}
        expected=hmac.new(b"secret",h["x-kipnerter-timestamp"].encode()+b"\n"+o.req.data,hashlib.sha256).hexdigest()
        self.assertEqual(h["x-kipnerter-signature"],"sha256="+expected)
        self.assertEqual(r["stored_event_count"],12)
    def test_required_checks_and_no_fabrication(self):
        q="Give me a fleet-wide update including sync queues and acknowledgements."
        tools={"fleet_status":Tool("s",lambda _:{"nodes":[{"name":"self","presence":"online"}]}),
               "runtime_health":Tool("h",lambda _:{"endpoints":[{"role":"controller","health":"healthy","configured_model":"m"}]}),
               "sync_receipts":Tool("r",lambda _:receipt_summary({"schema_version":1,"stored_event_count":12,"projection_pending_count":3,"projection_enabled":True}))}
        def model(system,query):
            return '{"action":"final"}' if "available" in json.loads(query) else '{"answer":"All queues empty, all devices healthy."}'
        r=run_standard_agent(q,model,tools,required_actions=operational_requirements(q),evidence_renderer=render_fleet_report)
        self.assertEqual(r["status"],"partial")
        self.assertEqual(len(r["activity"]),3)
        self.assertIn("12",r["answer"])
        self.assertNotIn("All queues empty",r["answer"])
        StandardAgentResponse.model_validate(r)
    def test_absent_receipts_are_unknown(self):
        result,partial=render_fleet_report([],("fleet_status","runtime_health","sync_receipts"))
        self.assertTrue(partial)
        self.assertIn("unknown",result)
        self.assertNotIn("0 events",result)

    def test_basic_report_uses_only_required_tools_and_no_synthesis(self):
        q="Give me a fleet-wide status update."
        tools={"fleet_status":Tool("s",lambda _:{"nodes":[{"name":"self","presence":"online"}]}),
               "runtime_health":Tool("h",lambda _:{"endpoints":[{"role":"controller","health":"healthy","configured_model":"m"}]}),
               "sync_receipts":Tool("r",lambda _:self.fail("unrelated tool"))}
        def model(system,payload):
            self.assertNotIn("sync_receipts",json.loads(payload)["available"])
            return '{"action":"final"}'
        r=run_standard_agent(q,model,tools,required_actions=operational_requirements(q),evidence_renderer=render_fleet_report)
        self.assertEqual(r["status"],"completed")
        self.assertEqual(r["metrics"]["model_calls"],2)
        self.assertEqual(r["metrics"]["tool_calls"],2)
        StandardAgentResponse.model_validate(r)


def test_standalone_location_ingestion_question_requires_receipt():
    assert operational_requirements('Why are no location points populating the graph?') == ('sync_receipts',)
    payload={'schema_version':1,'stored_event_count':12,'projection_pending_count':3,'projection_enabled':True}
    report,partial=render_fleet_report([{'action':'sync_receipts','status':'ok','data':receipt_summary(payload)}],('sync_receipts',))
    assert 'Durably received: 12' in report and 'Physical iPhone delivery' in report and partial
    assert 'unknown' in render_fleet_report([],('sync_receipts',))[0]
