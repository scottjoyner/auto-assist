import importlib.util
from pathlib import Path

spec=importlib.util.spec_from_file_location("edge",Path(__file__).resolve().parents[1]/"scripts/standard-agent-edge-preflight.py")
edge=importlib.util.module_from_spec(spec)
spec.loader.exec_module(edge)
AUTH="host.test:8443"

def document():
    return {"Web":{AUTH:{"Handlers":{p:{"Proxy":"http://127.0.0.1:8000"+p} for p in edge.PATHS}}}}

def test_exact_paths():
    d=document()
    d["Web"][AUTH]["Handlers"]["/"]={"Proxy":"http://127.0.0.1:8081"}
    assert edge.inspect_edge(d,AUTH)["edge_mapping_ready"]

def test_missing_on_correct_port_not_satisfied_elsewhere():
    d=document()
    d["Web"]["host.test:443"] = d["Web"].pop(AUTH)
    assert not edge.inspect_edge(d,AUTH)["edge_mapping_ready"]

def test_conflict():
    d=document()
    d["Web"][AUTH]["Handlers"][edge.PATHS[-1]]={"Proxy":"http://127.0.0.1:8081"}
    r=edge.inspect_edge(d,AUTH)
    assert r["paths"][edge.PATHS[-1]]=="conflict"
    assert not r["edge_mapping_ready"]

def test_root_and_funnel_deny():
    d=document()
    d["Web"][AUTH]["Handlers"]["/"]={"Proxy":"http://127.0.0.1:8000"}
    assert not edge.inspect_edge(d,AUTH)["root_safe"]
    d=document()
    d["AllowFunnel"]={AUTH:True}
    assert not edge.inspect_edge(d,AUTH)["funnel_safe"]
