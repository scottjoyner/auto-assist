#!/usr/bin/env python3
"""AssistX deployment-conformance doctor — versioned copy (2026-11-28).

Compares RUNNING state against DECLARED state across the fleet's control-plane
services and writes structured findings for the control room. Born from the
2026-08-24 incidents: stale images, missing rotated creds, loopback-only
binds, expired projections - each silent for hours.

Report: FLEET-STATE/doctor-report.json  (served at /api/doctor/report)
Exit code: 0 = healthy/warnings only, 1 = any FAIL finding.

Versioned reproducibility fix over the unversioned ~/bin runner:
  * Compose config-file existence check: a registered project whose config
    files are gone is a FAIL finding, never a silent 0/0 pass. This closes the
    wt-ab3bb64 blind spot (running(4), registered config, files missing on
    disk since 2026-11-24); the missing files are reported, not repaired.
  * `docker compose config --quiet` render check reports whether the declared
    config is actually reproducible from the registered files.
  * --compose-project / --skip-compose-check for scoped, offline-safe runs.
  * Project paths and the alert import root come from the environment (or
    this script's repo root), not hardcoded stale auto-assist / auto-assign
    checkouts. ~/bin is deliberately left untouched by this commit.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

FLEET_STATE = Path(os.getenv(
    "ASSISTX_FLEET_STATE_DIR",
    "/media/scott/SSD_4TB/hermes-home/FLEET-STATE",
))
OUT_PATH = FLEET_STATE / "doctor-report.json"

# Compose reproducibility: all provenance is env-derived (or repo-relative).
# No stale /home/scott/git/auto-assist or /home/scott/git/auto-assign paths.
COMPOSE_PROJECT_ENV = "ASSISTX_COMPOSE_PROJECT"
COMPOSE_DIR_ENV = "ASSISTX_COMPOSE_PROJECT_DIR"
SRC_DIR_ENV = "ASSISTX_SRC_DIR"

# Set from CLI in main(); module globals preserve findings()'s call signature.
SKIP_COMPOSE_CHECK = False
COMPOSE_PROJECT_FILTER = ""

# (container, required_env_checks{VAR: forbid_value_or_None})
CONTAINER_ENV_CHECKS = {
    "assistx-api": {
        "forbid": {"BASIC_AUTH_PASS": ["change-me"]},
        "require": ["AUTO_ROUTER_ADMIN_TOKEN", "ASSISTX_EXECUTOR_DEFAULT_MODEL_ALIASES",
                    "ASSISTX_EXECUTOR_MAX_OUTPUT_TOKENS"],
    },
    "assistx-hermes-adapter": {
        "forbid": {"ASSISTX_PASS": ["change-me", "gluhlaf8"]},
        "require": ["HERMES_SELFTASK_ENABLED", "ASSISTX_EXECUTOR_DEFAULT_MODEL_ALIASES"],
    },
    "auto-assign": {
        "forbid": {},
        "require": ["AUTO_ASSIGN_API_TOKEN", "AUTO_ROUTER_ADMIN_TOKEN"],
    },
}

ENDPOINT_PROBES = [
    ("assistx-api", "http://localhost:8000/health"),
    ("auto-router", "http://localhost:8088/health"),
    ("auto-assign", "http://localhost:8090/health"),
    ("lmstudio-x1", "http://localhost:1234/v1/models"),
    # sophia-voice REMOVED 2026-10-05. It has no systemd unit and no compose
    # entry anywhere, so nothing can start it; the probe had been failing
    # "connection refused" and dragging overall=unhealthy on every run, which
    # masked the real findings. Restore this row only if the service comes back.
]

FRESHNESS_CHECKS = [
    # 2026-10-20 operator-approved repair: the previous single entry pointed at
    # the legacy ~/neo4j-online-backups dir (no feeder since the pipeline moved
    # staging->/nas), mislabeled 'runtime projection approval'. Replaced with
    # the two real roots: the live-admission renewal evidence (refreshed every
    # 5 min by the keepalive) and the verified off-host backup destination.
    #
    # The fourth field is the PRODUCER of that root (a systemd user timer), or
    # None. It exists because a lane can be stale for a reason that is not a
    # fault: the operator's recovery hold disables the producer on purpose, and
    # then every freshness check reports the resulting age as if the backup had
    # failed. It had not - it was paused by order. A check that cannot tell
    # "the schedule is paused by the hold" from "the schedule stopped running"
    # turns a designed state into a daily red, and a daily red nobody can act
    # on is the same as no red at all.
    ("runtime projection approval",
     "/home/scott/.local/state/assistx/approvals", 36 * 3600, None),
    ("neo4j online backup", "/nas/neo4j-online-backups", 30 * 3600,
     "neo4j-online-backup.timer"),
]

HOLD_CONF = Path.home() / ".config/fleet/recovery-hold.conf"


def held_producers() -> tuple[set[str], str]:
    """(held timer names, hold reason) from the recovery hold file, if it is in force."""
    try:
        text = HOLD_CONF.read_text()
    except OSError:
        return set(), ""
    held, reason = set(), ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("HELD_TIMERS="):
            # The value is quoted in the file (HELD_TIMERS="a.timer b.timer"), so
            # the quotes have to come off before the names are split - otherwise
            # the first name keeps its leading quote and never matches.
            value = line.split("=", 1)[1].strip().strip('"').strip("'")
            held = {n for n in value.split() if n}
        elif line.startswith("HOLD_REASON="):
            reason = line.split("=", 1)[1].strip()
    return held, reason


HTTP_TIMEOUT = 6.0


def http_ok(url: str, timeout: float = None) -> tuple[bool, str]:
    if timeout is None:
        timeout = HTTP_TIMEOUT
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return True, f"HTTP {r.status}"
    except Exception as exc:
        return False, str(exc)[:120]


def compose_sources(project=None) -> tuple[str, Path, list[Path]]:
    """(project name, project dir, config files) from CLI/env/repo-relative sources.

    Nothing is hardcoded to a stale checkout: the operator supplies the project
    directory via ASSISTX_COMPOSE_PROJECT_DIR and the registered file list via
    COMPOSE_FILE (both colon-separated where applicable).
    """
    name = (project or os.getenv(COMPOSE_PROJECT_ENV, "")
            or os.getenv("COMPOSE_PROJECT_NAME", ""))
    configured_dir = os.getenv(COMPOSE_DIR_ENV, "")
    root = Path(configured_dir) if configured_dir else Path(__file__).resolve().parents[1]
    raw_files = [p for p in os.getenv("COMPOSE_FILE", "").split(os.pathsep) if p]
    if not raw_files:
        raw_files = ["docker-compose.yml"]
        if (root / "compose.override.yml").is_file():
            raw_files.append("compose.override.yml")
    files = [Path(p) if Path(p).is_absolute() else root / p for p in raw_files]
    if not name:
        name = root.name
    return name, root, files


def compose_findings(project=None, runner=None) -> list[dict]:
    """Report missing compose config files and a config-render reproducibility check.

    Missing registered files are a FAIL finding (the wt-ab3bb64 case), not a
    silent skip and not an auto-repair. ``runner`` is injectable so the check
    can be exercised without touching docker.
    """
    name, _root, files = compose_sources(project)
    out: list[dict] = []

    missing = [str(f) for f in files if not f.is_file()]
    if missing:
        out.append({
            "check": f"compose:{name}:config-files", "status": "fail",
            "detail": f"registered config file(s) missing on disk: {', '.join(missing)}",
        })
        return out  # nothing declared left to render reproducibly
    out.append({
        "check": f"compose:{name}:config-files", "status": "healthy",
        "detail": f"{len(files)} registered config file(s) present",
    })

    argv = ["docker", "compose", "-p", name]
    for f in files:
        argv += ["-f", str(f)]
    argv += ["config", "--quiet"]
    run = runner or subprocess.run
    try:
        run(argv, capture_output=True, text=True, timeout=15, check=True)
    except FileNotFoundError as exc:
        out.append({"check": f"compose:{name}:config-reproducible", "status": "warn",
                    "detail": f"docker CLI unavailable: {exc}"})
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()[:200]
        out.append({"check": f"compose:{name}:config-reproducible", "status": "fail",
                    "detail": f"docker compose config --quiet failed: {detail}"})
    except Exception as exc:
        out.append({"check": f"compose:{name}:config-reproducible", "status": "warn",
                    "detail": f"compose render check unavailable: {exc}"})
    else:
        out.append({"check": f"compose:{name}:config-reproducible", "status": "healthy",
                    "detail": "docker compose config --quiet rendered declared config"})
    return out


def findings() -> list[dict]:
    out: list[dict] = []

    # --- endpoint reachability (parallel) ---
    endpoint_results = {}

    def _probe(name, url):
        ok, detail = http_ok(url)
        endpoint_results[name] = (ok, detail)

    threads = [threading.Thread(target=_probe, args=(n, u), daemon=True) for n, u in ENDPOINT_PROBES]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    for name, url in ENDPOINT_PROBES:
        ok, detail = endpoint_results[name]
        out.append({
            "check": f"endpoint:{name}", "status": "healthy" if ok else "fail",
            "detail": detail,
        })

    # --- container env contracts ---
    for cname, cfg in CONTAINER_ENV_CHECKS.items():
        try:
            raw = subprocess.run(
                ["docker", "exec", cname, "env"], capture_output=True, text=True,
                timeout=10, check=True,
            ).stdout
        except Exception as exc:
            out.append({"check": f"env:{cname}", "status": "warn",
                        "detail": f"container unreachable: {exc}"})
            continue
        env = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
        for var, banned in cfg.get("forbid", {}).items():
            val = env.get(var)
            if var not in env:
                out.append({"check": f"env:{cname}.{var}", "status": "fail",
                            "detail": "missing from container env"})
            elif val in banned:
                out.append({"check": f"env:{cname}.{var}", "status": "fail",
                            "detail": f"value matches banned default ({val[:12]}...)"})
        for var in cfg.get("require", []):
            if not env.get(var, "").strip():
                out.append({"check": f"env:{cname}.{var}", "status": "fail",
                            "detail": "required value empty/missing"})

    # --- credential / evidence freshness ---
    held_timers, hold_reason = held_producers()
    for label, root, max_age_s, producer in FRESHNESS_CHECKS:
        p = Path(root)
        try:
            newest = max((f.stat().st_mtime for f in p.rglob("*") if f.is_file()), default=0)
        except OSError:
            continue
        age_h = (time.time() - newest) / 3600
        status = "healthy" if age_h <= max_age_s / 3600 else "warn"
        detail = f"newest artifact {age_h:.1f}h old (limit {max_age_s/3600:.0f}h)"
        if status == "warn" and producer and producer in held_timers:
            # The producer is held by the operator's recovery hold, so the age is
            # the order's consequence, not a failed backup. Report it as paused -
            # visible, but not counted as a fault. The hold's own lift procedure
            # names the gap-closer run that catches the lane up.
            status = "paused"
            detail = (f"PAUSED by the recovery hold ({hold_reason or 'hold active'}): "
                      f"producer {producer} is held, so the {age_h:.1f}h age is the "
                      f"order's consequence, not a failed backup. The hold's lift "
                      f"procedure runs the gap-closer for this lane first.")
        out.append({"check": f"freshness:{label}", "status": status, "detail": detail})

    # --- runtime projection served fresh by assistx ---
    ok, detail = http_ok("http://localhost:8000/api/router/context-projection")
    out.append({"check": "projection:context-projection", "status": "healthy" if ok else "fail",
                "detail": detail})

    # --- compose reproducibility (declared vs registered) ---
    if not SKIP_COMPOSE_CHECK:
        out.extend(compose_findings(COMPOSE_PROJECT_FILTER or None))

    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="AssistX deployment-conformance doctor")
    parser.add_argument("--version", action="version", version="assistx-doctor 1.2 (versioned reproducibility fix)")
    parser.add_argument("--json", action="store_true", help="Print report JSON to stdout")
    parser.add_argument("--filter", dest="flt", default="", help="Substring filter on check name")
    parser.add_argument("--quiet", action="store_true", help="Suppress human summary")
    parser.add_argument("--out", default=None, help="Override output path")
    parser.add_argument("--timeout", type=float, default=6.0, help="HTTP probe timeout seconds")
    parser.add_argument("--checks", default="", help="Comma-separated check-name substrings to include")
    parser.add_argument("--list-checks", action="store_true", help="Print check names and exit")
    parser.add_argument("--compose-project", default="",
                        help="Compose project to check (else $ASSISTX_COMPOSE_PROJECT / $COMPOSE_PROJECT_NAME)")
    parser.add_argument("--skip-compose-check", action="store_true",
                        help="Skip compose config-file and config --quiet checks")
    args = parser.parse_args(argv)

    global HTTP_TIMEOUT, SKIP_COMPOSE_CHECK, COMPOSE_PROJECT_FILTER
    HTTP_TIMEOUT = args.timeout
    SKIP_COMPOSE_CHECK = args.skip_compose_check
    COMPOSE_PROJECT_FILTER = args.compose_project

    FLEET_STATE.mkdir(parents=True, exist_ok=True)
    findings_list = findings()
    if args.list_checks:
        for c in sorted({f.get("check", "") for f in findings_list}):
            print(c)
        return 0
    if args.flt:
        findings_list = [f for f in findings_list if args.flt in f.get("check", "")]
    if args.checks:
        wanted = [c.strip() for c in args.checks.split(",") if c.strip()]
        findings_list = [f for f in findings_list if any(w in f.get("check", "") for w in wanted)]
    fails = sum(1 for f in findings_list if f["status"] == "fail")
    warns = sum(1 for f in findings_list if f["status"] == "warn")
    overall = "healthy" if fails == 0 else ("degraded" if warns else "unhealthy") \
        if False else ("unhealthy" if fails else ("degraded" if warns else "healthy"))
    report = {
        "generated_at_ms": int(time.time() * 1000),
        "overall": overall,
        "counts": {"fail": fails, "warn": warns, "total": len(findings_list)},
        "findings": findings_list,
    }
    out_path = Path(args.out) if args.out else OUT_PATH
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=1))
    if args.json:
        print(json.dumps(report, indent=1))
    elif not args.quiet:
        print(f"doctor: overall={overall} fail={fails} warn={warns} -> {out_path}")
    # Alert on failures via Pushcut. The import root is env-derived (or this
    # versioned repo's src/), never a hardcoded stale checkout path.
    if fails > 0:
        try:
            src_dir = Path(os.getenv(
                SRC_DIR_ENV,
                str(Path(__file__).resolve().parents[1] / "src"),
            ))
            sys.path.insert(0, str(src_dir))
            from assistx.alerts import pushcut_notify
            failed = [f for f in findings_list if f["status"] == "fail"]
            detail = "; ".join(f"{f['check']}: {f['detail'][:60]}" for f in failed[:3])
            pushcut_notify(
                f"AssistX Doctor: {fails} failure(s)",
                detail
            )
        except Exception:
            pass
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
