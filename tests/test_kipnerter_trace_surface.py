import importlib.util
import json
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("trace_surface", ROOT / "scripts/check-kipnerter-trace-surface.py")
surface = importlib.util.module_from_spec(spec)
spec.loader.exec_module(surface)
SHA = "a" * 40


def fixture(tmp_path):
    path = tmp_path / "witness.json"
    proof = {"schema":"assistx-ingress-negative-v1","source_sha":SHA,"independent_reviewer":"synthetic"}
    for key in ("spoofed_identity_header_denied","legacy_caddy_header_stripping_verified",
                "loopback_nonproxy_denied","mobile_path_scope_checked","operator_approval",
                "trace_nonoperator_denied","receipt_cross_account_denied",
                "trace_direct_tailnet_denied","trace_funnel_disabled"):
        proof[key] = True
    path.write_text(json.dumps(proof))
    env = {"KIPNERTER_GATEWAY_TRACE_SURFACE":"1","KIPNERTER_GATEWAY_SOURCE_SHA":SHA,
           "ASSISTX_API_BIND":"127.0.0.1","TRUSTED_AUTH_HEADER":"Tailscale-User-Login",
           "KIPNERTER_LEGACY_CADDY_FENCE_CONFIRMED":"1",
           "KIPNERTER_TAILNET_ALLOWED_LOGINS":"owner@example.invalid,chat@example.invalid",
           "KIPNERTER_TRACE_OPERATOR_LOGINS":"Owner@example.invalid",
           "KIPNERTER_MOBILE_GRAPH_RECEIPTS":"1",
           "KIPNERTER_GATEWAY_NEGATIVE_WITNESS_FILE":str(path)}
    return env, proof, path


def test_trace_preflight_explicit_scope(tmp_path):
    env,_,_ = fixture(tmp_path)
    surface.validate_preflight(env,SHA)
    for key,bad in (("KIPNERTER_GATEWAY_TRACE_SURFACE","0"),
                    ("KIPNERTER_TRACE_OPERATOR_LOGINS","outside@example.invalid"),
                    ("KIPNERTER_TRACE_OPERATOR_LOGINS",""),
                    ("ASSISTX_API_BIND","0.0.0.0"),
                    ("KIPNERTER_MOBILE_GRAPH_RECEIPTS","0")):
        with pytest.raises(ValueError):
            surface.validate_preflight({**env,key:bad},SHA)


def test_trace_witness_needs_exact_source_and_all_negatives(tmp_path):
    env,proof,path = fixture(tmp_path)
    for key in ("trace_nonoperator_denied","receipt_cross_account_denied","trace_direct_tailnet_denied","trace_funnel_disabled"):
        path.write_text(json.dumps({**proof,key:False}))
        with pytest.raises(ValueError):
            surface.validate_preflight(env,SHA)
    path.write_text(json.dumps({**proof,"source_sha":"b"*40}))
    with pytest.raises(ValueError):
        surface.validate_preflight(env,SHA)


def serve():
    host = "example.ts.net:8443"
    handlers = {"/":{"Proxy":"http://127.0.0.1:9000"}}
    handlers.update({p:{"Proxy":"http://127.0.0.1:8000"+p} for p in surface.TRACE_PATHS})
    return host,handlers,{"Web":{host:{"Handlers":handlers}}}


def test_exact_trace_mounts_preserve_unrelated_root():
    host,handlers,value=serve()
    surface.validate_serve(value,"8000","8443",require_all=True)
    del handlers[surface.TRACE_PATHS[-1]]
    surface.validate_serve(value,"8000","8443",require_all=False)
    with pytest.raises(ValueError):
        surface.validate_serve(value,"8000","8443",require_all=True)


def test_refuse_funnel_broad_mount_conflict_and_descendant():
    host,handlers,value=serve()
    value["AllowFunnel"]={host:True}
    with pytest.raises(ValueError):
        surface.validate_serve(value,"8000","8443",require_all=False)
    del value["AllowFunnel"]
    handlers["/api/v1"]={"Proxy":"http://127.0.0.1:8000/api/v1"}
    with pytest.raises(ValueError):
        surface.validate_serve(value,"8000","8443",require_all=False)
    del handlers["/api/v1"]
    handlers["/api/v1/traces/unsafe"]={"Proxy":"http://127.0.0.1:9000"}
    with pytest.raises(ValueError):
        surface.validate_serve(value,"8000","8443",require_all=False)
    del handlers["/api/v1/traces/unsafe"]
    handlers["/api/v1/traces"]={"Proxy":"http://127.0.0.1:9000"}
    with pytest.raises(ValueError):
        surface.validate_serve(value,"8000","8443",require_all=False)


def test_scripts_and_compose_reference_trace_gate():
    configure=(ROOT/"scripts/configure-kipnerter-tailnet-serve.sh").read_text()
    verify=(ROOT/"scripts/verify-kipnerter-tailnet-gateway.sh").read_text()
    deploy=(ROOT/"scripts/deploy-kipnerter-tailnet-gateway.sh").read_text()
    compose=(ROOT/"docker-compose.yml").read_text()
    assert 'check-kipnerter-trace-surface.py" preflight' in configure
    assert 'check-kipnerter-trace-surface.py" inspect' in configure
    assert 'check-kipnerter-trace-surface.py" verify' in verify
    assert 'check-kipnerter-trace-surface.py" preflight' in deploy
    assert "KIPNERTER_TRACE_OPERATOR_LOGINS=" in compose
    assert "KIPNERTER_MOBILE_GRAPH_RECEIPTS=${KIPNERTER_MOBILE_GRAPH_RECEIPTS:-0}" in compose
