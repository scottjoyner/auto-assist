# AssistX Doctor — versioned operator guide (2026-11-28)

**Artifact documented:** `scripts/assistx_doctor.py` (versioned copy, 2026-11-28),
version string `assistx-doctor 1.2 (versioned reproducibility fix)`.
**Hermetic tests:** `tests/test_assistx_doctor.py`.
**Branch / base:** `agent/doctor-operator-doc-20261128`, based on
`4400e559eea20c07067ba3f544faf3547b115555`. The doctor source was introduced in
`2b69d16833a5c3fd21945fc877230152e2c38eea`; its hermetic tests in
`a9ef51739c27cdb1e7964bffedae488faf4b8a57` and `4400e559eea20c07067ba3f544faf3547b115555`.
**Status:** docs-only/static-check slice. Under `FLEET_LAUNCH_HOLD` (see
`BRIEF-19.md`), nothing in this guide was executed against live services, no test
was run, and no push was made.

---

## 1. Purpose

The AssistX deployment-conformance doctor compares **RUNNING** state against
**DECLARED** state across the fleet's control-plane services and writes
structured findings for the control room. It was born from the 2026-08-24
incidents — stale images, missing rotated credentials, loopback-only binds,
expired projections — each of which stayed silent for hours.

This versioned copy adds a reproducibility fix over the older, unversioned
`~/bin` runner:

- A compose **config-file existence** check: a registered project whose config
  files are gone is a `fail` finding, never a silent `0/0` pass. This closes the
  `wt-ab3bb64` blind spot (see §5).
- A `docker compose config --quiet` **render/reproducibility** check: whether the
  declared config can actually be rendered from the registered files.
- `--compose-project` / `--skip-compose-check` for scoped, offline-safe runs.
- All project and alert-import paths are **env-derived (or repo-relative)** —
  there are no hardcoded stale `auto-assist` / `auto-assign` checkout paths.

The doctor is **diagnostic only**. It writes a report; it does not repair the
conditions it finds.

## 2. Report output

- Default report path: `$ASSISTX_FLEET_STATE_DIR/doctor-report.json` (the state
  directory is created with `mkdir(parents=True, exist_ok=True)`).
- The report is served at `/api/doctor/report` by the control-plane consumer
  (`src/assistx/doctor_routes.py`).
- `--out PATH` overrides the report path (its parent directory is also created).
- `--json` additionally prints the full report to stdout; otherwise a one-line
  summary is printed unless `--quiet` is set.
- Report shape: `generated_at_ms`, `overall`, `counts {fail, warn, total}`, and
  `findings[]` where each finding is `{check, status, detail}`.

## 3. Exact invocation

Run from the root of this worktree (the script resolves its default project dir
and import root relative to `__file__`):

```bash
cd /media/scott/SSD_4TB/agent-review-20261128/worktrees/doctor-operator-doc-20261128

# Full run (all checks, including compose reproducibility):
python3 scripts/assistx_doctor.py

# Scoped to one compose project name (overrides $ASSISTX_COMPOSE_PROJECT /
# $COMPOSE_PROJECT_NAME for the name only; the directory still comes from
# $ASSISTX_COMPOSE_PROJECT_DIR or the repo root — set both for an off-repo dir):
python3 scripts/assistx_doctor.py \
  --compose-project wt-ab3bb64 \
  --json \
  --out /media/scott/SSD_4TB/agent-review-20261128/doctor-wt-ab3bb64-check.json

# Offline-safe run: skip the compose config-file and config --quiet checks.
# All non-compose checks (endpoints, container env, freshness, projection)
# still run and are unchanged by this flag:
python3 scripts/assistx_doctor.py --skip-compose-check
```

Other accepted options: `--version`, `--json`, `--filter SUBSTRING`, `--quiet`,
`--out PATH`, `--timeout SECONDS` (HTTP probe timeout, default `6.0`),
`--checks SUBSTRINGS` (comma-separated check-name substrings), `--list-checks`.

**Filtering caution:** `--list-checks` still calls `findings()` first (HTTP probes
and `docker exec` env checks), and `--checks` / `--filter` are applied *after*
collection. They are not service-free shortcuts; treat any doctor invocation as
a live check until the guard clears.

## 4. Environment variables

| Variable | Meaning | Default when unset |
|---|---|---|
| `ASSISTX_COMPOSE_PROJECT` | Compose project name used in `compose:<project>:*` check names and as `docker compose -p <name>`. Overridden by `--compose-project`; falls back to `COMPOSE_PROJECT_NAME`, then the project dir's basename. | `COMPOSE_PROJECT_NAME`, else `ASSISTX_COMPOSE_PROJECT_DIR` basename, else repo root name |
| `ASSISTX_COMPOSE_PROJECT_DIR` | Root directory for resolving registered compose config files. Absolute `COMPOSE_FILE` entries are used as-is; relative entries are joined to this root. | This script's repo root (`Path(__file__).resolve().parents[1]`) |
| `COMPOSE_FILE` | Colon-separated (`os.pathsep`) list of registered compose config files to check and pass as repeated `-f` arguments. | `docker-compose.yml`, plus `compose.override.yml` if present in the root |
| `ASSISTX_SRC_DIR` | Import root prepended to `sys.path` for `from assistx.alerts import pushcut_notify` (failure alerting). | This script's repo `src/` directory |
| `ASSISTX_FLEET_STATE_DIR` | Directory holding `doctor-report.json`. | `/media/scott/SSD_4TB/hermes-home/FLEET-STATE` |

`COMPOSE_PROJECT_NAME` is also honored as a secondary name fallback (standard
Compose convention). No value is pinned to `/home/scott/git/auto-assist` or
`/home/scott/git/auto-assign` — those paths appear only in explanatory comments,
never as functional defaults.

## 5. Compose findings and the `wt-ab3bb64` case

### `compose:<project>:config-files`

- **`healthy`** — every registered config file is present on disk; detail:
  `N registered config file(s) present`.
- **`fail`** — one or more registered files are missing; detail lists every
  missing path: `registered config file(s) missing on disk: <paths>`. On a fail
  the function returns immediately, so **no `config-reproducible` finding is
  emitted** for that project.
- If `--skip-compose-check` is set, neither compose finding is emitted.

### `compose:<project>:config-reproducible`

Emitted only when all registered files exist. The doctor runs, with a 15-second
timeout:

```bash
docker compose -p <project> -f <file1> -f <file2> ... config --quiet
```

- **`healthy`** — `docker compose config --quiet` rendered the declared config
  from the registered files.
- **`fail`** — the render command returned non-zero (`CalledProcessError`);
  detail carries the first 200 chars of stderr/stdout. This means the declared
  config is **not reproducible** from the registered files even though the files
  exist.
- **`warn`** — the check could not be performed: `docker` CLI not found
  (`FileNotFoundError`) or another exception. A missing CLI is a warning, not a
  pass and not a fail.

### `wt-ab3bb64` — REPORTED, not repaired

This is the motivating blind spot. Project `wt-ab3bb64` (worktree
`auto-assist-wt-ab3bb64`) was **running(4)** with a **registered** compose
configuration, but its config files had been **missing on disk since
2026-11-24**. The older runner could report a silent `0/0` pass because it never
checked file existence.

The versioned doctor handles this as a **reported finding, never a repair**:

```text
check:  compose:wt-ab3bb64:config-files
status: fail
detail: registered config file(s) missing on disk: <registered paths>
```

It does **not** recreate, restore, copy, or write any config file; it does **not**
run the docker render step for that project; and it does **not** touch the live
`~/bin` runner. Its only side effect is the report (plus a best-effort failure
alert — §6). The hermetic tests assert this explicitly: all file-write operations
are tripwired and the injected runner must never be called when files are
missing. Correcting the missing files is a separate operator action, not something
the doctor performs.

## 6. Exit codes and alerting

- **`0`** — no `fail` findings (state is `healthy`, or `degraded` when there are
  only warnings).
- **`1`** — at least one `fail` finding (`overall: unhealthy`). A missing-files
  finding therefore yields exit `1`.
- **`--list-checks`** returns `0` after printing the sorted check names (it still
  ran the underlying checks first — see §3).

`overall` is `unhealthy` if any fail, else `degraded` if any warn, else
`healthy`. `paused` freshness findings (a producer held by the recovery hold)
are visible but are not failures.

On `fails > 0`, the doctor makes a **best-effort** Pushcut alert via
`assistx.alerts.pushcut_notify`, importing from `$ASSISTX_SRC_DIR` (or repo
`src/`). Any exception in that path is swallowed — alerting never changes the
exit code.

Because `--skip-compose-check` removes only the two compose findings, it can
change the exit code when a compose failure was the sole failure; it does not
mask any non-compose failure.

## 7. Scope and operator gate

- The live runner **`~/bin/assistx-doctor.py` (e.g.
  `/home/scott/bin/assistx-doctor.py`) is untouched** by this worktree and by
  this guide. No file under `~/bin`, no service, and no other worktree was
  modified.
- This versioned doctor is a **candidate**. Applying it over the live runner —
  copying/linking `scripts/assistx_doctor.py` into `~/bin`, enabling it in a
  schedule, or otherwise productionizing it — is an explicit **operator gate**:
  it requires operator review and approval, and must not be done under
  `FLEET_LAUNCH_HOLD` or as a side effect of this docs slice. There is no
  production enablement here.
- No push, merge, reset, force, gate change, compose action, service restart, or
  deployment was performed.

## 8. Hermetic verification — AFTER the guard clears

The checks below are provided for the operator to run **once
`FLEET_LAUNCH_HOLD` clears**. **This slice did not run any of them; no test was
executed.** They are hermetic: the tests inject their own environment, patch
filesystem/subprocess/HTTP calls, tripwire `~/bin` and live-service access, and
load the doctor directly from its file. They do not spawn processes, perform
network I/O, or read `~/bin`.

```bash
# AFTER FLEET_LAUNCH_HOLD clears — not run by this docs slice.
cd /media/scott/SSD_4TB/agent-review-20261128/worktrees/doctor-operator-doc-20261128
git rev-parse HEAD                      # record this doc commit's sha
python3 -m py_compile scripts/assistx_doctor.py tests/test_assistx_doctor.py
python3 -m unittest tests/test_assistx_doctor.py -v
# Expect: all hermetic cases pass, including the wt-ab3bb64
# "missing files -> compose:wt-ab3bb64:config-files FAIL, never repaired" case.
```

Applying the versioned copy to the live runner remains a separate operator gate
even after these checks pass (§7).

**2026-11-28 pointer:** Dated AssistX PR/CI status transcription (evidence-only, NOT a live check; current CI NO_DATA): `docs/ASSISTX_PR_STATUS_20261128.md`.
