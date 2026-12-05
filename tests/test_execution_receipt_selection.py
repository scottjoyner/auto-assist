import json
import pytest
from assistx import execution_receipt_selection as selection
from assistx import mobile_agent_routes as mobile
from test_mobile_trace_projection import client, OPERATOR
from test_execution_receipt_accounting import ACCOUNT, CID, REQUEST, mobile as mobile_fixture, specialist as specialist_fixture


def rows():
    m = mobile_fixture()[2]
    s = specialist_fixture()[2]
    mobile_rows = [
        {"lane":"mobile","selected_id":REQUEST,"event_correlation_id":REQUEST,
         "model_handle_mobile":m["requested_model_handle"],"source":"kipnerter_mobile",**m["events"][0]},
        {"lane":"mobile","selected_id":REQUEST,"event_correlation_id":REQUEST,
         "model_handle_mobile":m["requested_model_handle"],"source":"kipnerter_mobile",**m["events"][1],
         **m["usage"],"usage_source":"provider_reported",
         "attribution":json.dumps(m["execution_attribution"]),"attribution_present":True}]
    specialist_rows = []
    for event in s["events"]:
        loop = event["agent_loop"]
        evidence = loop.get("completion_evidence")
        specialist_rows.append({
            "lane":"specialist","selected_id":CID,"event_correlation_id":CID,
            "source":"model_specific_agent_loop","event_type":event["event_type"],"ts_ms":event["ts_ms"],
            "agent_profile":loop["profile"],"agent_round":loop["round"],"model_handle":loop["model_handle"],
            **loop.get("usage",{}),"usage_source":loop.get("usage_source"),
            "completion_json":json.dumps(evidence,sort_keys=True,ensure_ascii=True,separators=(",",":")) if evidence else None,
            "completion_present":evidence is not None,"router_request_id":evidence["router_request_id"] if evidence else None})
    return mobile_rows + specialist_rows


def test_graph_rows_reconcile_two_sources_and_withhold_missing_or_bad_receipts():
    data = rows()
    result = selection.reconcile_rows(ACCOUNT,[REQUEST],[CID],data)
    assert result["total_tokens"] == 10 and result["counted_executions"] == 1
    assert result["duplicate_attributed_observations"] == 1
    with pytest.raises(ValueError):
        selection.reconcile_rows(ACCOUNT,[REQUEST],[CID],data[:2])
    with pytest.raises(ValueError):
        selection.reconcile_rows(ACCOUNT,[REQUEST],[CID],[*data[:-1],{**data[-1],"completion_json":"malformed"}])
    with pytest.raises(ValueError):
        selection.reconcile_rows(ACCOUNT,[REQUEST],[CID],[*data,data[-1]])
    with pytest.raises(ValueError):
        selection.reconcile_rows(ACCOUNT,[REQUEST],[CID],[*data[:-1],{**data[-1],"event_correlation_id":"foreign"}])


def test_selection_bound_and_identity_validation():
    assert selection.parse_selection(REQUEST,CID) == ((REQUEST,),(CID,))
    for m,s in [("",""),(REQUEST+","+REQUEST,""),("other",CID),("",CID+","),("",",".join([CID]*65))]:
        with pytest.raises(ValueError):
            selection.parse_selection(m,s)


def test_operator_route_requires_both_switches_and_proxy_and_no_foreign_account(monkeypatch):
    c=client(monkeypatch)
    calls=[]
    def read(account,m,s):
        calls.append((account,m,s))
        return {"scope":"selected_receipt_batch","total_tokens":10}
    monkeypatch.setattr(selection,"read_selected",read)
    url="/api/v1/traces/execution-accounting"
    params={"mobile_ids":REQUEST,"specialist_ids":CID}
    monkeypatch.delenv("KIPNERTER_EXECUTION_ACCOUNTING_ENABLED",raising=False)
    assert c.get(url,params=params,headers=OPERATOR).status_code==404
    monkeypatch.setenv("KIPNERTER_EXECUTION_ACCOUNTING_ENABLED","1")
    monkeypatch.setenv("KIPNERTER_MOBILE_GRAPH_RECEIPTS","0")
    assert c.get(url,params=params,headers=OPERATOR).status_code==404
    monkeypatch.setenv("KIPNERTER_MOBILE_GRAPH_RECEIPTS","1")
    assert c.get(url,params=params,headers={"Tailscale-User-Login":"chat@example.com"}).status_code==403
    assert c.get(url,params={**params,"account_id":ACCOUNT},headers=OPERATOR).status_code==422
    assert not calls
    result=c.get(url,params=params,headers=OPERATOR)
    assert result.status_code==200 and result.headers["cache-control"]=="private, no-store"
    assert calls==[(mobile._account_id("operator@example.com"),(REQUEST,),(CID,))]
    monkeypatch.setenv("KIPNERTER_EVIDENCE_PROXY_PEERS","127.0.0.2")
    assert c.get(url,params=params,headers={**OPERATOR,"X-Forwarded-For":"127.0.0.2"}).status_code==403
    assert len(calls)==1


def test_operator_route_rechecks_authorization_and_redacts_graph_failures(monkeypatch):
    c=client(monkeypatch)
    monkeypatch.setenv("KIPNERTER_EXECUTION_ACCOUNTING_ENABLED","1")
    monkeypatch.setenv("KIPNERTER_MOBILE_GRAPH_RECEIPTS","1")
    url="/api/v1/traces/execution-accounting"
    def fail(*_):
        raise RuntimeError("private graph error")
    monkeypatch.setattr(selection,"read_selected",fail)
    result=c.get(url,params={"mobile_ids":REQUEST},headers=OPERATOR)
    assert result.status_code==503 and "private graph" not in result.text
    assert result.headers["cache-control"]=="private, no-store"
    def revoked(*_):
        monkeypatch.delenv("KIPNERTER_TRACE_OPERATOR_LOGINS")
        return {"total_tokens":10}
    monkeypatch.setattr(selection,"read_selected",revoked)
    result=c.get(url,params={"mobile_ids":REQUEST},headers=OPERATOR)
    assert result.status_code==403 and "total_tokens" not in result.text
