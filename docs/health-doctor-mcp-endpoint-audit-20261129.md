# Audit: graph/sensing MCP endpoint fail-closed coverage in AssistX health/doctor code (2026-11-29)

**Result: no such path exists in committed `origin/main` health/doctor code. No test was added.**

This documents a requested regression test that could not be written honestly: a test that a
missing/unreachable **graph/sensing MCP endpoint** is reported **fail-closed** rather than
silently healthy. Writing that test would require inventing a probe that the committed code does
not have, so this PR records the audit instead. No production code, health check, compose file,
schema or service was changed.

## Scope audited

Base: `origin/main` @ `9dd000c09` (`fix(doctor): version runner and add compose reproducibility
check (#602)`). Every health/doctor surface that emits a healthy/unhealthy verdict was inspected:

| Surface | File | What it actually probes | MCP endpoint? |
|---|---|---|---|
| Doctor runner | `scripts/assistx_doctor.py:76-84` (`ENDPOINT_PROBES`) | `assistx-api`, `auto-router`, `auto-assign`, `lmstudio-x1` HTTP health/model URLs | No |
| Doctor projection check | `scripts/assistx_doctor.py:305-306` | `http://localhost:8000/api/router/context-projection` (REST context projection) | No |
| Doctor report route | `src/assistx/doctor_routes.py:17-31` | Reads/serves `doctor-report.json` only; emits no probe of its own | No |
| Control room dependency gate | `src/assistx/control_room.py:510-519` (`collect_dependencies`) | Neo4j, Redis, auto-router, Tailscale, storage paths, executors, policy/auto-assign | No |
| Diagnostic probe allowlist | `src/assistx/diagnostic_probes.py:50-88` | `service_probe`, `network_probe`, inventory, heartbeat, capacity, recent failures, canary inference | No |
| Service `/health` | `src/assistx/api.py:1565-1567` | Runtime profile via `build_runtime_health()` | No |

Repository-wide search for `mcp` in `src/assistx/**/*.py` on `origin/main` yields exactly one hit,
in `src/assistx/evaluation_registry.py:44` (a prose description of Hermes MCP evaluation cases).
There is no MCP client, MCP endpoint constant, or MCP probe in any health/doctor module. There is
also no occurrence of `sensing` anywhere in `origin/main`.

## Nearest fail-closed paths (why they do not satisfy the request)

These paths already fail closed, but none is a graph/sensing **MCP endpoint** probe, so adding a
test for them would not be the requested test and would mislabel the subsystem:

- `src/assistx/control_room.py:153-169` — `_probe_neo4j()` returns `"unhealthy"` on any exception
  or unexpected `RETURN 1` result. This is the graph **state store** (Neo4j over Bolt), not an MCP
  endpoint. `tests/test_control_room.py:89-115`
  (`test_build_overview_fails_closed_on_required_dependency`) already pins the overview-level
  fail-closed behavior for a required Neo4j dependency failure.
- `scripts/assistx_doctor.py:305-306` — the `projection:context-projection` check emits `fail`
  when its injected `http_probe` returns `(False, ...)`. This is a REST endpoint on
  `assistx-api`, not an MCP endpoint. The offline doctor tests in `tests/test_assistx_doctor_p0c.py`
  already exercise `findings()` with an injected `http_probe`; they do not assert this particular
  verdict, but adding such an assertion would be a REST-probe test, not an MCP one.
- `scripts/assistx_doctor.py:243-249` — every `ENDPOINT_PROBES` row emits `fail` on a failed probe
  (mockable via the `http_probe` argument of `findings()`), but the rows are explicitly HTTP
  health/model URLs; none is an MCP transport.
- `src/assistx/diagnostic_probes.py:28-48` — a missing diagnostic target fails closed with
  `evidence_status: "target_node_missing"`, which is a node-identity fence, not endpoint probing.

## Where "SensorGraph MCP" actually lives

The only graph/sensing MCP concept in this repository is documentation on **unmerged** branches:
`docs/mcp-outbox-bridge-r22.md` on `agent/mcp-outbox-bridge-r22-20261126` (and copies on later R2x
branches). That document describes a private, external server at
`/home/scott/.sensorgraft-private/sensorgraph-coord-mcp/server.py` and states, verbatim:

- "**SPECIFICATION ONLY — NO PRODUCTION SUPPORT.** ... No MCP server is installed, registered,
  enabled or started here"
- "The MCP surface itself is off unless `SENSORGRAPH_COORD_SURFACE=read-only`"
- "No MCP install/enable and no graph write tool; the coordination surface defaults to `off`"

It is not part of `origin/main`, it changes no health/doctor code, and its own test skips the MCP
source cross-check when the private file is absent. There is therefore no committed, testable
graph/sensing MCP endpoint probe to cover.

## Reproducing this audit

```sh
cd /home/scott/git/auto-assist
git grep -n -i 'mcp' origin/main -- 'src/**/*.py'   # one prose hit, no probe
git grep -n -i 'sensing' origin/main                 # no hits
git show origin/main:scripts/assistx_doctor.py | sed -n '76,84p;305,306p'
git show origin/main:src/assistx/control_room.py | sed -n '153,169p;510,519p'
```

## Conclusion

The requested fail-closed MCP-endpoint test cannot be added without fabricating a code path.
Per the task instruction ("If no such path exists, document that explicitly in the PR instead of
inventing one"), this PR documents the gap. If a graph/sensing MCP health probe is later added to
the doctor or control room with an injectable probe argument, the regression test should assert
that a failed/missing probe yields `"fail"`/`"unhealthy"` (never `"healthy"`/`"ok"`) and that no
live MCP server call is made.
