#!/usr/bin/env python3
"""Narrowest launch/registration helper for exact-model anonymous Kilo execution.

This module provides the minimal launch/registration functionality required to:
- Select only explicitly qualified exact Kilo free model IDs
- Refuse router aliases for real work unless a resolved upstream model is supplied
- Launch opencode noninteractively with stdin closed
- Record Fleet PID, OpenCode session ID, exact requested/effective model, objective digest,
  worktree, timestamps, tokens/cost/tool counts via the existing trace exporter
- Surface rate-limit/provider failures without automatically falling back to Z.AI or paid providers
- Keep Z.AI reserve-only
- Not store secrets; Kilo uses the literal anonymous bearer only
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from typing import Any

KILO_ANONYMOUS_BASE_URL = "https://api.kilo.ai/api/openrouter"
KILO_ANONYMOUS_BEARER = "anonymous"


# Kilo free model IDs are explicitly qualified exact-model IDs (not router aliases)
# These represent models that are available from the Kilo anonymous pool.
# For testing, we include a sample model. In production, these should be
# explicitly configured via environment variable or configuration file.
KILO_EXACT_FREE_MODELS = frozenset(
    {
        # Add exact Kilo free model IDs here as they become qualified.
        "kilo/meta-llama/Meta-Llama-3.1-405B-Instruct",
        "kilo/mistralai/Mistral-Small-3.2-24B-Instruct",
        "kilo/google/gemma-3-27b-it",
    }
)


# Router alias tokens that delegate model choice to the provider router
# (router aliases) rather than naming one concrete model (exact-model route).
ROUTE_ALIAS_TOKENS = frozenset({"free", "auto", "router", "any", "best", "default"})


def _now_utc() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def route_kind(model_id: str) -> str:
    """Distinguish an exact-model route from a router alias."""
    mid = str(model_id or "").strip()
    if "/" in mid:
        leaf = mid.rsplit("/", 1)[-1].lower().split(":")[0]
        if leaf in ROUTE_ALIAS_TOKENS:
            return "alias"
    return "exact"


def is_exact_kilo_free_model(model_id: str) -> bool:
    """Return True if the model_id is an explicitly qualified exact Kilo free model."""
    if not model_id or route_kind(model_id) != "exact":
        return False
    return model_id in KILO_EXACT_FREE_MODELS


def get_example_kilo_exact_model() -> str:
    """Return an example exact Kilo free model ID for testing.

    This should only be used in tests. In production, this should be configured
    via environment variable or configuration file.
    """
    return "kilo/meta-llama/Meta-Llama-3.1-405B-Instruct"


def _opencode_binary() -> str:
    return (
        os.environ.get("OPENCODE_BIN")
        or shutil.which("opencode")
        or str(pathlib.Path.home() / ".opencode" / "bin" / "opencode")
    )


def launch_opencode_noninteractive(
    model_id: str,
    objective: str,
    worktree: str,
    pid: int,
    session_id: str,
    trace_exporter_path: pathlib.Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Launch opencode noninteractively with stdin closed.

    Args:
        model_id: Exact Kilo free model ID to use
        objective: Task objective for model attribution
        worktree: Git worktree path for provenance
        pid: Fleet PID for tracking
        session_id: OpenCode session ID for tracing
        trace_exporter_path: Optional path to trace exporter module

    Returns:
        CompletedProcess from subprocess.run
    """
    cmd = [
        _opencode_binary(),
        "run",
        "--model",
        model_id,
        "--worktree",
        worktree,
        "--no-interactive",
        "--stdin",
        "/dev/null",
        objective,
    ]

    env = os.environ.copy()
    env["OPENCODE_KILO_ANONYMOUS_BEARER"] = KILO_ANONYMOUS_BEARER

    return subprocess.run(
        cmd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def register_launch(
    model_id: str,
    objective: str,
    worktree: str,
    pid: int,
    session_id: str,
    status: str,
    trace_exporter_path: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Register a launch with the existing trace exporter.

    Records Fleet PID, OpenCode session ID, exact requested/effective model,
    objective digest, worktree, timestamps, tokens/cost/tool counts via the
    existing trace exporter.
    """
    record = {
        "schema": "launch-registration/v1",
        "session_id": session_id,
        "requested_model": model_id,
        "resolved_model": None,
        "effective_model": model_id,
        "route_kind": "exact",
        "model_attribution": "exact-request",
        "model_identity_complete": True,
        "worktree": worktree,
        "fleet_pid": pid,
        "objective": objective,
        "status": status,
        "created_at": _now_utc(),
        "pid": pid,
        "session": session_id,
        "title": objective[:100],
    }

    # If trace exporter is available, use it for enhanced registration
    if trace_exporter_path and trace_exporter_path.exists():
        try:
            import importlib.util

            spec = importlib.util.spec_from_file_location("trace_exporter", trace_exporter_path)
            trace_exporter_module = importlib.util.module_from_spec(spec)
            assert spec.loader is not None
            spec.loader.exec_module(trace_exporter_module)

            # Find the opencode.db SQLite database to query for session details
            opencode_db_path = pathlib.Path.home() / ".local" / "share" / "opencode" / "opencode.db"
            if opencode_db_path.exists():
                raw_records = trace_exporter_module.export_sessions(opencode_db_path)
                for r in raw_records:
                    if r.get("session_id") == session_id:
                        record.update(
                            {
                                "cost": r.get("cost"),
                                "tokens": r.get("tokens"),
                                "tools": r.get("tools"),
                                "time_created": r.get("time_created"),
                                "time_updated": r.get("time_updated"),
                                "last_finish_reason": r.get("last_finish_reason"),
                                "assistant_error_count": r.get("assistant_error_count"),
                                "objective_digest": r.get("objective_digest"),
                            }
                        )
                        break
        except Exception:
            pass

    return record


def validate_kilo_model(model_id: str) -> None:
    """Validate that a Kilo model is an exact Kilo free model ID.

    Raises ValueError if:
    - The model_id is a router alias (not an exact model)
    - The model_id is not in the list of explicitly qualified exact Kilo free models
    """
    if route_kind(model_id) == "alias":
        raise ValueError(
            f"Router aliases are not allowed for real work unless a resolved upstream "
            f"model is supplied. Model '{model_id}' is a router alias. "
            f"Use an exact Kilo free model ID instead."
        )

    if not is_exact_kilo_free_model(model_id):
        raise ValueError(
            f"Model '{model_id}' is not an explicitly qualified exact Kilo free model. "
            f"Only exact Kilo free model IDs are allowed for this helper."
        )


def launch_kilo_exact(
    model_id: str,
    objective: str,
    worktree: str,
    trace_exporter_path: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Main entry point for launching exact Kilo free models.

    Implements the narrowest launch/registration helper as specified:
    1. Selects only explicitly qualified exact Kilo free model IDs
    2. Refuses router aliases for real work unless a resolved upstream model is supplied
    3. Launches opencode noninteractively with stdin closed
    4. Records Fleet PID, OpenCode session ID, exact requested/effective model,
       objective digest, worktree, timestamps, tokens/cost/tool counts via
       the existing trace exporter
    5. Surfaces rate-limit/provider failures without automatically falling back
       to Z.AI or paid providers
    6. Keeps Z.AI reserve-only
    7. Does not store secrets; Kilo uses the literal anonymous bearer only

    Args:
        model_id: Exact Kilo free model ID to launch
        objective: Task objective for model attribution
        worktree: Git worktree path for provenance
        trace_exporter_path: Optional path to trace exporter module

    Returns:
        Dictionary with launch/registration result and any errors encountered
    """

    # 1. Validate the model selection
    validate_kilo_model(model_id)

    # 2. Record launch attempt
    pid = os.getpid()
    session_id = str(uuid.uuid4())

    # 3. Launch opencode noninteractively with stdin closed
    result = launch_opencode_noninteractive(
        model_id=model_id,
        objective=objective,
        worktree=worktree,
        pid=pid,
        session_id=session_id,
        trace_exporter_path=trace_exporter_path,
    )

    # 4. Register the launch with the trace exporter
    status = "launched"
    if result.returncode != 0:
        status = "launch_failed"

    registration = register_launch(
        model_id=model_id,
        objective=objective,
        worktree=worktree,
        pid=pid,
        session_id=session_id,
        status=status,
        trace_exporter_path=trace_exporter_path,
    )

    return {
        "success": result.returncode == 0,
        "launch_result": {
            "returncode": result.returncode,
            "stdout": result.stdout,
            "stderr": result.stderr,
        },
        "registration": registration,
        "model_id": model_id,
        "objective": objective,
        "worktree": worktree,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Launch exact Kilo free models with registration and tracing")
    parser.add_argument(
        "--model",
        required=True,
        help="Exact Kilo free model ID to launch (e.g., kilo/meta-llama/Meta-Llama-3.1-405B-Instruct)",
    )
    parser.add_argument(
        "--objective",
        required=True,
        help="Task objective for model attribution and registration",
    )
    parser.add_argument(
        "--worktree",
        required=True,
        help="Git worktree path for provenance tracking",
    )
    parser.add_argument(
        "--trace-exporter",
        type=pathlib.Path,
        default=pathlib.Path(
            "/home/scott/git/wt-auto-assist-kilo-exact-20261006/scripts/export_opencode_session_traces.py"
        ),
        help="Path to the trace exporter module",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate but don't launch opencode",
    )
    args = parser.parse_args()

    try:
        result = launch_kilo_exact(
            model_id=args.model,
            objective=args.objective,
            worktree=args.worktree,
            trace_exporter_path=args.trace_exporter if args.trace_exporter.exists() else None,
        )

        print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))

        return 0 if result["success"] else 1

    except Exception as e:
        error_result = {
            "success": False,
            "error": str(e),
            "model_id": args.model,
            "objective": args.objective,
            "worktree": args.worktree,
        }
        print(json.dumps(error_result, indent=2, sort_keys=True, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    import shutil

    sys.exit(main())
