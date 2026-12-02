# Read-only LFM3 agent controller canary
This is a local experimental controller, not a production admission or mobile
gateway integration. The model chooses one schema-constrained action; the
harness supplies arguments, only executes operator-pinned callbacks, and asks
for a separate final answer. Tool failure is visible even if the model omits it.
No raw model-generated command, URL, shell argument, or credential is executed.

## Run
Set LFM3_CANARY_CONTROLLER_URL, LFM3_CANARY_CONTROLLER_MODEL,
LFM3_CANARY_WORKER_URL, LFM3_CANARY_WORKER_MODEL, and optionally
LFM3_CANARY_WORKER_NODE to approved text-only inference endpoints.
Run from an authorized fleet node:
```sh
PYTHONPATH=src python3 -m unittest discover -s tests -p test_lfm3_agent_canary.py -v
PYTHONPATH=src python3 scripts/lfm3_agent_readonly_probe.py
```
The script performs four small sequential probes. Fleet status is tailnet
presence only, not service health or admission. No server is started.

## Promotion blockers
- Verify exact-head CI, structured routing reliability, and content leakage
  using a larger held-out corpus; current regex checks are not comprehensive.
- Verify endpoint capabilities and ownership, egress controls, identity,
  admission and capacity. Keep worker selection server-owned.
- Replace fixed canary callbacks with the existing AssistX authorized tool
  broker and task receipts; do not expose executor credentials to iOS.
- Add per-request budgets, cancellation, trace lineage, redaction and
  idempotency before multi-step or write-capable operation.
- Preserve separate final content, tool state and serving model provenance
  in the mobile gateway. Do not store or stream raw deliberation.
- Verify Markdown/math, model discovery, gateway auth, and physical-device
  RoomPlan acceptance independently. Do not change production for this canary.

## Second slice
Both controller and worker return strict JSON answers. Incomplete, unexpected
model identity, malformed, oversized and explicit reasoning-channel responses
are rejected. Trace includes a per-run ID, elapsed tool time and coarse failure
category, not the raw exception. These are ephemeral receipts, not durable
AssistX task records. Mobile text completion projection now strips separate
provider reasoning and tool fields; this is not a complete inline-text filter.

## Third slice: standard agent response v1

The isolated standard-agent loop selects one action at a time from the
remaining approved tool catalog. It permits at most three tool calls by
default, does not repeat a tool, bounds evidence bytes, and checks a soft
elapsed budget between calls. Transport timeouts remain separate; this is
not a hard cancellation guarantee.

Response contract:
- schema_version: agent-response.v1
- request_id: unique run identifier
- status: completed, partial, or blocked (execution disposition, not truth)
- answer: final user-facing text only
- stop_reason: coarse termination category or null
- activity: host-generated step, action, status, duration_ms, error
- verification: status, scope, reason; defaults to not_checked
- metrics: duration_ms, model_calls, tool_calls

Independent verification is an operator-provided callback, not a model tool
claim. The first supported verifier recognizes a narrow inclusive integer-sum
grammar, computes its result with integer arithmetic, compares a typed
delegated integer, and replaces the synthesized arithmetic with a trusted
rendering. An unavailable, mismatching, or skipped requested delegation is
disclosed as partial. Unsupported questions remain not_checked, even when
execution completed. HTTP health is not fleet admission or model identity.

Run the standard canary with the same pinned endpoint variables as above:
```sh
PYTHONPATH=src python3 -m pytest -q tests/test_lfm3_standard_agent.py tests/test_lfm3_agent_canary.py tests/test_mobile_agent_routes.py tests/test_mobile_runtime_catalog.py
PYTHONPATH=src python3 scripts/lfm3_standard_agent_probe.py
```

The envelope is not yet emitted by the production gateway or decoded by the
iOS app. Receipts are ephemeral; dynamic worker admission, authenticated
broker integration, cancellation, durable traces, general verification and
physical device acceptance remain promotion blockers.

## Fourth slice: authenticated standard-agent gateway

Candidate mobile endpoints:
- GET /api/v1/agent/standard/capabilities
- POST /api/v1/agent/standard/responses (JSON query only)

Registration without an injected trusted runner cannot execute, even if the
feature flag is enabled. With a runner, execution additionally requires the
existing Tailnet identity boundary, the separate
KIPNERTER_STANDARD_AGENT_ALLOWED_LOGINS allowlist, and
KIPNERTER_STANDARD_AGENT_CANARY=1. The legacy Basic fallback does not authorize
these routes. Existing Hermes Agent Auto and model routes remain unchanged by
this slice. No caller-controlled endpoints, tools, history or budgets are accepted.
The process-local lock prevents overlapping standard requests within the same
router registration; it does not coordinate other processes or inference clients.
The response validator rejects extra fields, inconsistent receipt counts,
unsupported action/status values, and known reasoning leakage patterns. It is
not a guarantee against all inline leakage or false factual statements.

Client JSON schemas: docs/contracts/standard-agent-request.v1.schema.json
and docs/contracts/agent-response.v1.schema.json. The API is currently
non-streaming, single-turn and read-only. Capability availability describes
configuration, not a live admission or endpoint-health guarantee.

The isolated probe uses FastAPI TestClient (no production listener), synthetic
trusted-header identity, and the same operator-pinned live inference endpoints
as earlier canaries. Live results: greeting HTTP 200 / 1730 ms; fleet presence
plus HTTP health HTTP 200 / 5049 ms; health plus independently verified
delegated inclusive sum HTTP 200 / 4317 ms (5050, both tools completed).
Unauthenticated requests, client tool overrides, and disabled execution were
rejected. This is not physical-device or production-proxy authentication proof.

Run with the prior canary endpoint environment:
```sh
PYTHONPATH=src python3 -m pytest -q tests/test_mobile_standard_agent.py tests/test_lfm3_standard_agent.py tests/test_lfm3_agent_canary.py tests/test_mobile_agent_routes.py tests/test_mobile_runtime_catalog.py
PYTHONPATH=src python3 scripts/lfm3_mobile_standard_probe.py
```

Production still requires a trusted runner installer using current runtime
admission, authorized broker and deployment policy, proxy/auth verification,
and iOS integration. Do not enable via flags alone or bypass admission.

## Fifth slice: fleet operational evidence

The bounded operational-report canary adds a full tailnet presence inventory
(including self and offline records), configured inference HTTP health and a
signed aggregate location receipt-summary adapter. Operational intent is a
narrow keyword policy, not general natural-language understanding. Required
checks restrict the available read-only tool catalog; premature final choices
cannot skip required tools that remain available. Reports are rendered directly
from evidence instead of model-generated factual claims.

The receipt adapter follows the existing Kipnerter API source contract:
POST /v1/location-events/receipt-summary with a signed fixed probe body.
The operator may supply LFM3_CANARY_RECEIPT_BASE_URL and
LFM3_CANARY_RECEIPT_SECRET_FILE; the adapter requires HTTPS, refuses redirects,
and only returns aggregate counts. No actual signed production request was
performed in this slice because the canary receipt configuration is unverified.
Per-device local queues, individual acknowledgement times and sensor telemetry
are not provided by this aggregate API and remain unknown.

Live isolated results: fleet status completed in 2255 ms, two tools and two
controller calls, 10 online and 8 offline tailnet records (not unique physical
devices), two configured inference endpoints HTTP healthy. Expanded sync report
partial in 3401 ms, three tools, receipt source unavailable. Focused regression
suite 85 passed. Production gateway tailnet HTTP probes returned 502 during
this review. No service restart or mobile deployment performed.

Run scripts/lfm3_fleet_evidence_probe.py with the prior pinned canary environment.

## Sixth slice: mobile client contract and expanded gateway proof

The isolated HTTP probe now exercises fleet presence and endpoint health,
a correctly partial sync/acknowledgement report, greeting and independently
verified delegation through the same versioned response route. All five
returned HTTP 200 with expected dispositions (four completed, one partial);
85 focused backend regressions passed. Measured agent durations: greeting
1803 ms, fleet report 1981 ms, expanded sync report 3404 ms, fleet plus
inference health 2070 ms, verified delegation 4508 ms. No production
listener or real proxy identity was used.

Native client candidate is in kipnerter-ios branch
agent/standard-agent-client-20261201, commit
8736912e727b5aa8a12bc6a615b136a07cd89b5a. It implements explicit HTTPS
capability and response requests, no direct-model fallback, and typed receipt
decoding. Swift tests and Xcode source registration are present but native
compilation and UI integration are not verified. X1-370 lacks Swift; MacBook
Air SSH authentication was unavailable during this review.

Production recovery observation: assistx-api stopped with exit code 255
around the host reboot, no restart policy and no Compose custody labels;
the container references an older canary image. Local HTTP refused and
tailnet HTTP returned 502. Dependencies were running. Preserve the stopped
container until deployment identity and approved configuration are reconciled.

## Seventh slice: admission-aware runner boundary

The new lfm3_admitted_runner module accepts server-owned exact node, runtime,
loaded-model and artifact pins. It resolves those pins against the current
internally generated v2 runtime projection and node routing policy. Local
quota, positive approved capacity, explicit agent permission and explicit
structured_output and thinking_control capabilities are required. These two
capability labels are proposed qualification requirements, not a claim that
the current projection already contains them.

Each completion requires an injected trusted broker. The broker contract
requires exact target identity, a slot receipt, terminal completion and no
reasoning channel. Admission is checked before and after each call. The
runner cannot mint a slot receipt, grant admission, call arbitrary URLs or
fall back to cloud. Receipt fields are trusted only from the actual authorized
broker adapter; the current unit tests use synthetic broker receipts and do
not prove physical slot enforcement. Do not wire this to a plain HTTP client.

The mobile registration supports a readiness callback. An unavailable or
revoked admission fails closed. The default production api_router
registration still installs no standard runner. A production installer must
supply the admitted runner and its ready method only after broker acceptance.

Auto-Router source inspection found that its OpenAI-compatible provider
copies request.raw_body and replaces model, so structured parameters have a
potential forwarding path in that checkout. This does not prove the running
image preserves them or enforces exact runtime instance plus authoritative
slot fencing. The existing signed slot bridge is explicitly non-admitting
and supports a fixed benign probe only; do not reuse its synthetic grant
for production traffic.

Run the read-only edge mapping check:
```sh
python3 scripts/standard-agent-edge-preflight.py
```
Current x1-370 :8443 observation: health and whoami exact; both standard-agent
paths missing; no whole AssistX loopback root or Funnel on that authority.
Mapping preflight HOLD. This script never modifies Serve and does not prove
backend health, authorization, admission or physical-device acceptance.

Focused regression result: 113 passed, including synthetic admission,
revocation, broker-contract, gateway readiness and edge topology tests.
Production API remained stopped at the start of this review. No restart,
route publication, admission grant, broker installation or deployment was
performed. The native candidate remains a separate local iOS branch.

## Eighth slice: durable host-side inference fence

The host-local FencedBroker candidate uses the existing FencedSlotLedger
rather than a second independent slot counter. It requires a pre-existing
owner grant and injected authorization and exclusive upstream callbacks.
Each call creates a private, fsync-backed, exclusive per-runtime in-flight
marker before acquiring a 25-second fenced lease. It checks the lease and
admission at acceptance and terminal result, then releases the lease and
removes the marker. An ambiguous upstream outcome, crash, identity mismatch
or revocation after dispatch leaves the marker in place. A new broker
instance refuses reuse even if the SQLite lease expires. Clearing the marker
requires independent evidence of upstream quiescence and operator recovery;
there is no automatic clear or recovery command.

The broker table selects by exact server-owned runtime identity. The runner
can additionally use the broker readiness callback. This readiness check
detects unresolved markers, but does not by itself prove the live owner grant
or an available slot; acquire still performs the authoritative check.
The candidate serializes per runtime even if a grant permits multiple slots.
The injected upstream must independently prove exclusive mediation and
terminal execution; a timeout parameter is not a hard cancellation guarantee.
The marker is a local fence for cooperating callers, not a proof that direct
or remote inference paths are excluded. The broker must not be installed
until those prerequisites and host custody are independently verified.

Validation: 154 focused tests passed, including existing SQLite slot CAS
tests and a two-runtime integration using real temporary SQLite ledgers with
synthetic grants, synthetic projection and simulated terminal inference.
No production grants, actual GPU slot receipts or remote owner credentials
were used. Both existing model health endpoints responded during the review.

Recovery observation: AssistX API remains exited 255. Existing container image
was created Nov 14 and has no OCI source or revision labels; restart policy
is no. Loopback API was unavailable and HTTPS health/whoami returned 502.
The separate existing tailnet port 8000 listener has not been attributed.
The independent runtime-approval owner public verification key is absent at
the documented root-owned trust path. Do not generate a substitute owner
key or apply an unsigned grant. No production state changed.

## Ninth slice: committed operational knowledge

Added an explicit knowledge_search tool for a narrow request grammar:
"Search [fleet|sensorgraph|nas] knowledge for <topic>". The optional domain
words are aliases for the same reviewed corpus, not independent corpus filters.
The operator pins a full Git commit and bounded approved line ranges; queries
cannot select files, revisions, commands or new sources. Reads use committed
blobs only, never dirty worktree content. The renderer quotes excerpts with
exact revision/path/line provenance and marks them as historical, not live
telemetry or instructions. No matching passage is not a claim of global absence.
The tool is absent from ordinary model-selected catalogs without explicit
intent; the direct renderer keeps retrieved excerpts out of subsequent model
synthesis. Authorization and review of source passages remain operator duties.

The canary uses six approved passages in two local knowledge documents at
e3cb5645f3941bc1c1f6fdab0763a839e7069219. Live isolated RX480 proof:
Joyner cache 938 ms, recorded xwing preflight 700 ms, no-match 734 ms;
20–22 ms retrieval, one controller call per request. These are direct
operator canaries, not production broker execution. The AssistX brain
context endpoint creates graph records, so it is not reused for read-only
search. Neither live SensorGraph nor broad NAS payload search is implemented.
The v1 action enumeration is expanded in lockstep with the unshipped native
candidate; an older strict client would reject this new action.
Focused backend suite: 161 passed. No production changes or storage writes
outside the isolated development worktrees. AssistX API remains stopped.

## Tenth slice: local storage inventory

Added a fixed-path storage_inventory tool for the system SSD, local 4 TB SSD
and NAS share on x1-370. It uses exact mount-table targets, checks filesystem
type and mount identity before and after a bounded df probe, and rejects
inconsistent capacity or parent-filesystem fallback. An autofs placeholder
alone is not NAS evidence. No file traversal, write probe, mount repair,
cleanup or arbitrary caller-supplied path is allowed. The subprocess timeout
is not a guarantee against uninterruptible kernel I/O. Pressure labels
(85% high, 95% critical) are reporting heuristics, not admission policy.

The narrow explicit storage intent and compound fleet report use the
existing bounded evidence renderer. Four requested checks are allowed when
storage and sync are both requested. A fleet-wide storage report remains
partial because only the configured local host is measured. The NAS capacity
observation does not verify RAID health, data integrity or write access.

Live isolated HTTP proof on Dec 1 EST: NAS check HTTP 200 completed, 934 ms,
17 ms tool; fleet plus storage HTTP 200 partial, 3562 ms, three tools;
fleet plus storage and sync HTTP 200 partial, 5281 ms, four tools, receipt
source unavailable. System SSD 59%, 4 TB SSD 95%, NAS CIFS 70%.
All 173 focused backend tests passed. No production listener, real proxy
authentication or physical slot enforcement was used. The v1 action enum
is expanded in lockstep with the unshipped native candidate.

## Eleventh slice: fixed-roster Linux compute observations

Added compute_inventory, a read-only bounded collector for memory, swap,
logical CPUs, one-minute load average and kernel-exposed GPU VRAM/busy
counters. The operator canary supplies seven fixed Linux nodes; at most
three probes run concurrently, SSH uses existing verified host keys and
batch mode, and each subprocess has a five-second timeout. The remote
program reads fixed proc/sys paths, not user-supplied commands, files or
process arguments. Node identity and metric ranges are validated; unavailable
GPU metrics remain unknown. MacBook, Beelink and other devices are outside
this compute roster. The collector is not a sustained throughput benchmark,
model placement inventory, slot availability proof or admission authority.
Combined reports exceeding four tools stop with explicit partial disposition.

Live operator canaries on Dec 1 EST: compute request 2341 ms (1324 ms tool);
fleet presence, inference health and compute 7189 ms (3053 ms compute tool).
Both correctly partial: six of seven configured nodes measured, Destroyer
unavailable. R9700 and RX480 idle at sample time; X-Wing reported 100% GPU busy
and 2.8 GiB available RAM. Integrated GPU dedicated VRAM fields are not total
shared memory. 187 focused backend regressions passed. No live production
broker or proxy used; no inference dispatch beyond existing controller probe,
no workload allocation changes. AssistX API remains stopped. Client action
enum updated in lockstep with the unshipped iOS candidate.
