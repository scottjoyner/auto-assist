from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_production_compose_passes_explicit_tailnet_mobile_allowlist() -> None:
    compose = (ROOT / "docker-compose.yml").read_text()
    assert "KIPNERTER_TAILNET_ALLOWED_LOGINS=${KIPNERTER_TAILNET_ALLOWED_LOGINS:-}" in compose


def test_deployed_asgi_module_registers_mobile_routes_once() -> None:
    """The Tailnet edge cannot forward a route absent from api_router:app."""
    module = ast.parse((ROOT / "src/assistx/api_router.py").read_text())
    calls = [node for node in module.body if isinstance(node, ast.Expr)
             and isinstance(node.value, ast.Call)]
    registers = [node for node in calls if isinstance(node.value.func, ast.Name)
                 and node.value.func.id == "register_mobile_agent_routes"]
    mounts = [node for node in calls if isinstance(node.value.func, ast.Attribute)
              and node.value.func.attr == "include_router"
              and any(isinstance(arg, ast.Name) and arg.id == "_mobile_router"
                      for arg in node.value.args)]
    assert len(registers) == 1 and len(mounts) == 1


def test_gateway_shell_scripts_parse() -> None:
    scripts = [
        ROOT / "scripts" / "configure-kipnerter-tailnet-serve.sh",
        ROOT / "scripts" / "deploy-kipnerter-tailnet-gateway.sh",
        ROOT / "scripts" / "verify-kipnerter-tailnet-gateway.sh",
    ]
    subprocess.run(["bash", "-n", *map(str, scripts)], check=True)


def test_gateway_env_overlay_is_fail_closed() -> None:
    text = (ROOT / ".env.kipnerter-gateway.example").read_text(encoding="utf-8")
    assert "ASSISTX_API_BIND=127.0.0.1" in text
    assert "TRUSTED_AUTH_HEADER=Tailscale-User-Login" in text
    assert "KIPNERTER_AGENT_ALLOW_MODEL_OVERRIDE=0" in text
    assert "KIPNERTER_TAILNET_ALLOWED_LOGINS=" in text


def test_deploy_helper_requires_exact_source_and_caddy_fence() -> None:
    text = (ROOT / "scripts" / "deploy-kipnerter-tailnet-gateway.sh").read_text(
        encoding="utf-8"
    )
    assert "KIPNERTER_GATEWAY_SOURCE_SHA" in text
    assert "does not match required backend SHA" in text
    assert "working tree is dirty" in text
    assert "KIPNERTER_LEGACY_CADDY_FENCE_CONFIRMED" in text
    assert "legacy x1-370 Caddy Tailscale-header fence is not confirmed" in text
    assert "scottjoyner/Sophia#13" in text
    assert 'KIPNERTER_GATEWAY_SERVE_PORT:-8443' in text


def _mobile_paths_from(text: str) -> list[str]:
    match = re.search(r"MOBILE_PATHS=\((.*?)\n\s*\)", text, re.DOTALL)
    assert match, "MOBILE_PATHS is no longer declared; the mobile surface lost its source of truth"
    return [line.strip() for line in match.group(1).strip().splitlines() if line.strip()]


def test_serve_helper_exposes_only_mobile_surface_and_preserves_other_roots() -> None:
    text = (ROOT / "scripts" / "configure-kipnerter-tailnet-serve.sh").read_text(
        encoding="utf-8"
    )
    assert 'KIPNERTER_GATEWAY_SERVE_PORT:-8443' in text
    assert '--https="${SERVE_PORT}"' in text
    paths = _mobile_paths_from(text)
    assert "/health" in paths
    assert "/api/v1/runtime/catalog" in paths
    assert "/api/v1/agent/chat/completions" in paths
    # Per-model selection is only reachable if the edge publishes it. This route
    # was served by FastAPI and tested while the phone could not reach it.
    assert "/api/v1/model/chat/completions" in paths
    assert 'serve --https=443 --set-path' not in text
    assert "Existing unrelated Serve roots and Funnel mappings were not reset or replaced" in text
    assert "Serve path ${path} is already owned by another target" in text
    assert "tailscale serve reset" not in text


def test_every_mobile_path_is_probed_and_mounted_from_the_same_list() -> None:
    """The edge must publish exactly what the verifier checks.

    These were two independent hardcoded lists. A route added to one and not the
    other failed silently: FastAPI served it, tests passed, and the phone could not
    reach it. Asserting they agree is what makes adding a route safe next time.
    """
    configure = (ROOT / "scripts" / "configure-kipnerter-tailnet-serve.sh").read_text(
        encoding="utf-8"
    )
    verify = (ROOT / "scripts" / "verify-kipnerter-tailnet-gateway.sh").read_text(
        encoding="utf-8"
    )
    declared = _mobile_paths_from(configure)
    probed_block = re.search(r"(/health \\\n(?:.*\\\n)*?\s*/api/v1/[^;]+); do", verify)
    assert probed_block, "verifier no longer enumerates the mobile paths"
    probed = [
        token
        for token in probed_block.group(1).replace("\\", "").split()
        if token.startswith("/")
    ]
    assert declared == probed, f"mounted {declared} but probed {probed}"
    # Each mounted path must be proxied to the same path on the backend.
    assert '"--set-path=${path}"' in configure
    assert '"http://127.0.0.1:${API_PORT}${path}"' in configure
    assert '"--set-path=${path}"' not in verify


def test_verifier_proves_scope_identity_and_hermes_marker() -> None:
    text = (ROOT / "scripts" / "verify-kipnerter-tailnet-gateway.sh").read_text(
        encoding="utf-8"
    )
    assert 'KIPNERTER_GATEWAY_SERVE_PORT:-8443' in text
    assert 'gateway_url="https://${dns_name}:${SERVE_PORT}"' in text
    assert "/api/v1/auth/whoami" in text
    assert "/api/v1/runtime/catalog" in text
    assert 'value.get("schema_version") != "2"' in text
    assert "agent_auto_available" in text
    assert "/api/v1/agent/chat/completions" in text
    assert "/api/degraded/status" in text
    assert "X-Kipnerter-Agent-Executor" in text
    assert "whoami provider is not tailscale" in text
    assert "serve_scope=mobile-paths-only" in text
    assert "unrelated root mount" in text


def test_standard_agent_routes_and_mixed_listener_rejection(tmp_path):
    import os
    import subprocess
    script = ROOT / "scripts" / "configure-kipnerter-tailnet-serve.sh"
    paths = _mobile_paths_from(script.read_text())
    assert "/api/v1/agent/standard/capabilities" in paths
    assert "/api/v1/agent/standard/responses" in paths
    for name, body in {
        "ss": "printf '%s\\n' 'LISTEN 0 128 127.0.0.1:8000 0.0.0.0:*' 'LISTEN 0 128 100.64.1.2:8000 0.0.0.0:*'",
        "tailscale": "exit 99",
        "curl": "exit 99",
        "sudo": "exit 99",
    }.items():
        f = tmp_path / name
        f.write_text("#!/bin/sh\n" + body + "\n")
        f.chmod(0o700)
    result = subprocess.run(["bash", str(script)], env={**os.environ,
        "PATH":str(tmp_path)+":"+os.environ["PATH"],
        "TRUSTED_AUTH_HEADER":"Tailscale-User-Login","ASSISTX_API_PORT":"8000"},
        capture_output=True,text=True)
    assert result.returncode == 1
    assert "unexpected non-loopback AssistX listener" in result.stderr
