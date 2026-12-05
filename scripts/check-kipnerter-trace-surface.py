#!/usr/bin/env python3
"""Opt-in trace surface validation. No network requests or mutations."""
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

TRACE_PATHS = ("/api/v1/traces", "/api/v1/traces/timeline",
               "/api/v1/model/inference-receipt")


def _logins(value):
    items = [x.strip().lower() for x in value.split(",") if x.strip()]
    if not items or len(items) > 64 or any(
            not re.fullmatch(r"[^\s,]{1,254}", item) for item in items):
        raise ValueError("explicit bounded login list required")
    return set(items)


def validate_preflight(env, source_sha):
    if env.get("KIPNERTER_GATEWAY_TRACE_SURFACE", "0") != "1":
        raise ValueError("trace surface not explicitly enabled")
    if not re.fullmatch(r"[0-9a-f]{40}", source_sha or "") or env.get("KIPNERTER_GATEWAY_SOURCE_SHA") != source_sha:
        raise ValueError("trace surface source pin mismatch")
    if (env.get("ASSISTX_API_BIND") != "127.0.0.1"
            or env.get("TRUSTED_AUTH_HEADER") != "Tailscale-User-Login"
            or env.get("KIPNERTER_LEGACY_CADDY_FENCE_CONFIRMED") != "1"):
        raise ValueError("trace ingress fence unavailable")
    allowed = _logins(env.get("KIPNERTER_TAILNET_ALLOWED_LOGINS", ""))
    operators = _logins(env.get("KIPNERTER_TRACE_OPERATOR_LOGINS", ""))
    if not operators <= allowed:
        raise ValueError("trace operators must be a subset of mobile users")
    if env.get("KIPNERTER_MOBILE_GRAPH_RECEIPTS", "0") != "1":
        raise ValueError("graph receipts must be explicitly enabled")
    path = Path(env.get("KIPNERTER_GATEWAY_NEGATIVE_WITNESS_FILE", ""))
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 16384:
        raise ValueError("independent trace witness unavailable")
    with path.open(encoding="utf-8") as stream:
        proof = json.load(stream)
    if (not isinstance(proof, dict) or proof.get("schema") != "assistx-ingress-negative-v1"
            or proof.get("source_sha") != source_sha
            or not isinstance(proof.get("independent_reviewer"), str)
            or not proof["independent_reviewer"].strip()):
        raise ValueError("trace witness identity mismatch")
    for key in ("spoofed_identity_header_denied", "legacy_caddy_header_stripping_verified",
                "loopback_nonproxy_denied", "mobile_path_scope_checked", "operator_approval",
                "trace_nonoperator_denied", "receipt_cross_account_denied",
                "trace_direct_tailnet_denied", "trace_funnel_disabled"):
        if proof.get(key) is not True:
            raise ValueError("trace witness missing required negative: " + key)


def validate_serve(value, api_port, serve_port, *, require_all):
    if not isinstance(value, dict) or not isinstance(value.get("Web"), dict):
        raise ValueError("invalid Serve status")
    if not str(api_port).isdigit() or str(serve_port) != "8443":
        raise ValueError("invalid trace Serve ports")
    matches = [(host, entry) for host, entry in value["Web"].items()
               if isinstance(host, str) and host.endswith(":" + str(serve_port))]
    if len(matches) != 1 or not isinstance(matches[0][1], dict):
        raise ValueError("unique trace Serve listener required")
    host, entry = matches[0]
    funnel = value.get("AllowFunnel", {})
    if not isinstance(funnel, dict) or funnel.get(host, False) is not False:
        raise ValueError("Funnel must be disabled on the trace listener")
    handlers = entry.get("Handlers")
    if not isinstance(handlers, dict):
        raise ValueError("Serve handlers unavailable")
    for path, handler in handlers.items():
        if not isinstance(path, str) or not isinstance(handler, dict):
            raise ValueError("invalid Serve handler")
        proxy = handler.get("Proxy", "")
        if not isinstance(proxy, str):
            raise ValueError("invalid Serve proxy")
        if path in TRACE_PATHS:
            expected = "http://127.0.0.1:" + str(api_port) + path
            if proxy != expected:
                raise ValueError("trace path owned by another target")
        elif any(p.startswith(path.rstrip("/") + "/") for p in TRACE_PATHS):
            # Unrelated root services are allowed, but not a broad API mount.
            if proxy:
                parts = urlsplit(proxy)
                if parts.port == int(api_port):
                    raise ValueError("broad AssistX Serve mount covers trace API")
        elif any(path.startswith(p + "/") for p in TRACE_PATHS):
            raise ValueError("unexpected descendant of trace surface")
    if require_all and not all(path in handlers for path in TRACE_PATHS):
        raise ValueError("required trace Serve handler absent")


def main():
    try:
        mode = sys.argv[1]
        if mode == "preflight":
            validate_preflight(os.environ, sys.argv[2])
        elif mode in ("inspect", "verify"):
            validate_serve(json.load(sys.stdin), sys.argv[2], sys.argv[3],
                           require_all=mode == "verify")
        elif mode == "paths":
            print("\n".join(TRACE_PATHS))
        else:
            raise ValueError("unknown trace validation mode")
    except (ValueError, OSError, IndexError, TypeError) as exc:
        print("trace gateway HOLD: " + str(exc), file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
