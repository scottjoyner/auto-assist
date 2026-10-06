from __future__ import annotations

import argparse
import json
import logging
import sys

from assistx.logging_utils import setup_logging
from free_router.projection import emit_projection


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="assistx-free-router",
        description="OmniRoute/9router free-capacity probe — read-only adapter.",
    )
    parser.add_argument(
        "--endpoint",
        default="https://api.kilo.ai/api",
        help="Base URL of the router-compatible endpoint (default: %(default)s)",
    )
    parser.add_argument(
        "--bearer",
        default="anonymous",
        help="Bearer token for endpoint auth (default: %(default)s)",
    )
    parser.add_argument(
        "--output",
        choices=["json", "text"],
        default="json",
        help="Output format (default: %(default)s)",
    )
    parser.add_argument(
        "--pretty",
        action="store_true",
        help="Pretty-print JSON output",
    )
    parser.add_argument(
        "--fail-closed",
        action="store_true",
        default=True,
        help="Exit non-zero when endpoint is unreachable or identity is unknown (default: True)",
    )
    args = parser.parse_args(argv)

    setup_logging()
    try:
        projection = emit_projection(
            endpoint_url=args.endpoint,
            bearer_token=args.bearer,
        )
    except Exception as exc:
        logging.getLogger(__name__).error("free_router_probe_failed error=%s", exc)
        if args.fail_closed:
            return 2
        projection = None

    if projection is None:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2

    indent = 2 if args.pretty else None
    payload = json.loads(projection.model_dump_json())
    if args.output == "text":
        _print_text(payload)
    else:
        print(json.dumps(payload, indent=indent, default=str))

    if projection.endpoint.probe_status.value != "reachable":
        return 1
    return 0


def _print_text(payload: dict) -> None:
    ep = payload["endpoint"]
    print(f"Endpoint   : {ep['endpoint_url']}")
    print(f"Kind       : {ep['kind']}")
    print(f"Status     : {ep['probe_status']}")
    if ep.get("error"):
        print(f"Error      : {ep['error']}")
    print(f"Latency    : {ep.get('latency_ms', 'n/a')} ms")
    print(f"Qualified  : {ep.get('free_models_qualified', 0)} free models")
    print()
    print("Qualified free models:")
    for m in payload.get("qualified_free_models", []):
        caps = m.get("capabilities", {})
        tools = "tools" if caps.get("tool_calling") else "no-tools"
        print(f"  {m['model_id']:50s}  {m['provider']:15s}  {tools}")
    print()
    print("Reserve / payment-required policies:")
    for p in payload.get("provider_policies", []):
        if p["policy"] != "allowed":
            print(f"  [{p['policy'].upper()}] {p['provider_id']}: {p['reason']}")


if __name__ == "__main__":
    sys.exit(main())
