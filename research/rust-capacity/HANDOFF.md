# AssistX Rust migration — full agent handoff (2026-12-21)

## Authority and scope
Continue R006 native allocation engineering in an isolated research workspace. Preserve original data and existing service state. Commit and push relevant research changes, verify remote contents, never merge or deploy without separate qualification. No production admission authority. Keep the knowledge repository current.

## Canonical state
Repository https://github.com/scottjoyner/auto-assist
Branch research/rust-migration-r001-capacity-20261221
Pre-R006 branch head 62dcd79420661f3f29d0d8720170ab2427200ee8; R006 adds an isolated native allocator and reproducible qualification evidence.
Python oracle pin 8db21b197c0f1da20953fa11d008d97068865aee
Oracle blob 46d2cd1aae2bf5cfdf23a0584280a8c27e3eb5d2
X-Wing workspace /media/scott/data/assistx-r004.NBIBNAa4
Rust 1.96.0 at /home/scott/.rustup/toolchains/1.96.0-x86_64-unknown-linux-gnu/bin
Cargo offline, locked, single job; serde_json 1.0.149.

## Evidence
R001: 264 deterministic Python fixtures; SHA256 7b46071f144491154b90da2bbd05729afa59dc6c364fdfeef29a59fa9ceaf8ef.
R004: 264/264 native parity, 4/4 malformed controls, deterministic replay, no advisory violations. Release build 4.67 s. Median 18.778 ms Python vs 3.2835 ms Rust, 5.72x synthetic process-level speedup (six paired timed trials). Binary SHA256 db9d58c3cdac5099216a5fc00e67d5da087d8d397a82d6afec61c6e17021fab6.
R005: 15/15 Rust unit controls, release smoke PASS, binary SHA256 2bfa58fad587d4c568c75cbaf46d3ba36a4e0b67e723a7574cb9b34ae9b33aba.
Cargo.lock SHA256 a669a30a7385588c34a59989b74a23579a69dd823021150528151b70336bd668.
See research/rust-capacity/evidence/r004.json and r005.json.

## Reproduction
From a checkout of the research branch:
    python3 scripts/record_capacity_rust_baseline.py --output /tmp/capacity-r001.jsonl
    cargo build --offline --locked --release --manifest-path research/rust-capacity/Cargo.toml -j 1
    python3 research/rust-capacity/replay.py research/rust-capacity/target/release/assistx-capacity-research /tmp/capacity-r001.jsonl
    cargo test --offline --locked --manifest-path research/rust-capacity/Cargo.toml --bin capacity_guard -j 1

## Resource gates
x1-370 swap critically constrained; do not compile there until admission passes. X-Wing previously admitted with >=6 GiB available RAM, >=1 GiB swap free, low I/O pressure and adequate secondary storage. Recheck before each build; use single job, nice 15, ionice idle, bounded timeout and virtual memory limit 2621440 KiB. Do not launch competing inference. SSH config permission error was bypassed with -F /dev/null and StrictHostKeyChecking=yes; never disable host-key verification.

## Outstanding risks
The R005 capacity guard remains research-only. R006A removed its quadratic duplicate scans and bounded line input before allocation. R005 policy choices (strict online AND service_ok, normal control mode and freshness) are candidate semantics, not approved production policy. R006's 265 parity cases and five negative controls are synthetic, not a security audit or fuzz campaign. No live shadow validation or production integration has occurred. The upstream rust-anything CLI has not yet been executed. Do not claim production latency gains.

## R007 — typed allocation boundary qualified

A 23-case exploratory probe of unusual JSON types found eight differences
outside the typed fleet input domain. The canonical NodeRegistryEntry contract
declares string node IDs, optional string host names and list-of-string
capabilities. The native research CLI now rejects non-string identity fields,
non-string capability arrays, malformed loaded-model lists, non-string
value-matrix identities and non-string cache affinity identities before
scoring.

- R006 typed-domain parity retained: 265/265 exact.
- Native Rust unit tests: 7/7.
- Negative/contract controls: 14/14 rejected.
- Determinism: PASS; advisory violations: 0.
- Rustfmt and Clippy with warnings denied: PASS.
- Fresh locked release build on X-Wing: 9.83 seconds.
- Eight paired synthetic trials: median Python 64.195 ms; Rust 20.840 ms; 3.08x process-level ratio.
- Rust source SHA-256: a2215618ab8bad00612b29e791a70bdc80b4451a9159574bc11d1cd8d3f9963a.
- Release binary SHA-256: 8f3380c99c46b779a52fd3aba826573dc9384db8617509a46940631b41a1878d.

This remains an isolated advisory-only executable. No AssistX service was wired
to it, and no production resource admission or dispatch authority was added.
See evidence/r007.json and replay_allocation_r007.py.

## R008 next actions

1. Reconnect official SensorGraph MCP and read status, watermark, utilization and capacity before writing any observation. No direct database writes.
2. Join immutable, read-only SensorGraph evidence envelopes to R006/R007 allocation requests with explicit owner/fence and freshness proofs.
3. Compare recommendation-only allocations with R005 guard evidence and approved historical AssistX workloads. Preserve a separate hard gate for actual admission.
4. Incorporate Magnitude's acquisition/reacquisition and switching-cost estimates as explainable features; keep knowledge acquisition distinct from execution migration.
5. Begin Trace Viewer ingestion as the next bounded service migration; retain SensorGraft, FleetGraph and Strata's qualified native kernels.
6. Benchmark RSS, startup and latency under controlled live-read-only shadow load on an admitted host. Maintain rollback and explicit production approval.

## R006 continuation snapshot

- Candidate: `research/rust-capacity/src/bin/allocation_research.rs`.
- Python pins: allocation `8c3113c44f65349b333767c195bf517c04d072bd`; KV cache `232b7e2b76243169cf174db1d70c562eb2cd7f90`; source commit `8db21b197c0f1da20953fa11d008d97068865aee`.
- Fixture: 265 cases; SHA-256 `b2d24be1869783bce5df81fb34eed2e11ffcf8ef1df38449e8a309ce3771ddff`.
- Release binary SHA-256: `aa143ebd9be988ab0c2cdb609c8fd4877279ab6e12124fb23ead35c429a54f48`.
- Rust source SHA-256: `bbe6ac3d45b724cd7146d828873c8fb9755173370df3be98d39c5d2d94c794b7`.
- Results: 265/265 parity; 5/5 Rust unit tests; 5/5 negative controls; rustfmt and Clippy clean; clean single-job release build 10.766 s.
- Benchmark: 8 paired trials; median Python 64.519 ms, Rust 21.172 ms, 3.05x synthetic process-level ratio. No inference/network/database I/O.
- Isolated X-Wing workspace: `/media/scott/data/assistx-r006`; no existing service restarted or modified.
- SensorGraph coordinator tools were not exposed in this ChatGPT session. No SensorGraph query or graph write was performed.

## R007 continuation snapshot

- Native source: `research/rust-capacity/src/bin/allocation_research.rs`.
- Source SHA-256: `a2215618ab8bad00612b29e791a70bdc80b4451a9159574bc11d1cd8d3f9963a`.
- Source Git blob: `538ec1e9a8c904d23be1904651006e319adb757a`.
- Release binary SHA-256: `8f3380c99c46b779a52fd3aba826573dc9384db8617509a46940631b41a1878d`.
- Baseline fixture remains 265 cases, SHA-256 `b2d24be1869783bce5df81fb34eed2e11ffcf8ef1df38449e8a309ce3771ddff`.
- Results: 265/265 parity, 7/7 unit tests, 14/14 negative controls; rustfmt and Clippy pass.
- Synthetic benchmark: median Python 64.195 ms, Rust 20.840 ms, ratio 3.08x.
- Isolated X-Wing workspace: `/media/scott/data/assistx-r007`; no production modifications.
- SensorGraph MCP not available in-session; no graph query/write claimed.



## R006A — hardened capacity guard requalification (2026-12-21)

The hardening source at commit `62dcd79420661f3f29d0d8720170ab2427200ee8` was re-fetched by exact commit and its Git blob verified as `947f8b8ae042f5d50c34e3efc79e7b95aed25948`. It was copied to the isolated X-Wing research workspace and qualified using Rust/Cargo 1.96.0, offline, locked, single-job.

- Unit tests: **17/17 PASS**.
- Release build: PASS, 2.25 seconds.
- 1,048,577-byte line: rejected before unbounded allocation.
- Original capacity corpus: 264/264 exact replay, deterministic; 4/4 negative controls; zero advisory violations.
- Cargo.lock SHA-256: `a669a30a7385588c34a59989b74a23579a69dd823021150528151b70336bd668`.
- Release binary SHA-256: `6e8c8f4fb95639e92db1b90ef7a80712f51ad81e3f3470ff1b81c3f08281a363`.
- Post-build X-Wing: MemAvailable 6,808,236 KiB; SwapFree 27,884,428 KiB.
- Evidence: `research/rust-capacity/evidence/r006a.json`, commit `3e78594c3a06c97fcd8da5a36e8ecd2ceeb63851`.

This verifies the R006A hardening source. It does not authorize live AssistX admission or production deployment. Preserve the existing R006/R007 allocation-research work described above; do not restart or overwrite it. The next priority is to reconcile the advanced allocation work with the SensorGraft/Magnitude checkpoint and pin its actual upstream source revision before extending the bridge.


## R006/R007 independent rerun and NAS custody (2026-12-21)

Both existing allocation workspaces were re-opened on X-Wing and requalified without changing their source:

**R006 allocation planner**
- 5/5 native unit tests.
- rustfmt check PASS; Clippy with warnings denied PASS.
- 265/265 exact deterministic fixture parity.
- 5/5 malformed/oversized controls rejected; zero advisory violations.
- Source SHA-256: `bbe6ac3d45b724cd7146d828873c8fb9755173370df3be98d39c5d2d94c794b7`.
- Release binary SHA-256: `aa143ebd9be988ab0c2cdb609c8fd4877279ab6e12124fb23ead35c429a54f48`.
- Fixture SHA-256: `b2d24be1869783bce5df81fb34eed2e11ffcf8ef1df38449e8a309ce3771ddff`.

**R007 typed allocation boundary**
- 7/7 native unit tests.
- rustfmt check PASS; Clippy with warnings denied PASS.
- 265/265 exact deterministic fixture parity.
- 14/14 malformed/typed-boundary controls rejected; zero advisory violations.
- Source SHA-256: `a2215618ab8bad00612b29e791a70bdc80b4451a9159574bc11d1cd8d3f9963a`.
- Release binary SHA-256: `8f3380c99c46b779a52fd3aba826573dc9384db8617509a46940631b41a1878d`.
- Fixture SHA-256: `b2d24be1869783bce5df81fb34eed2e11ffcf8ef1df38449e8a309ce3771ddff`.

Exact source, pinned Python oracle modules, fixture corpus, replay/benchmark harnesses, Cargo manifests/locks and release binaries were copied to the NAS session archive under `allocation-r006/` and `allocation-r007/`. Re-run receipts are in `research/rust-capacity/evidence/r006-rerun.json` and `r007-rerun.json`.

This is synthetic offline qualification. The planner remains advisory-only and is not wired to AssistX, SensorGraft or live admission. No production integration/deployment occurred.

## Current SensorGraph resume coordinates

The SensorGraft session graph is at generation 3, namespace SessionContinuity, journal revision 26. The next action is to pin/recover the authoritative Magnitude source repository and exact active IncrementalSession/ReceiptJournal identity. The old Magnitude worktree's .git indirection targets a missing common Git directory. Do not guess the source commit or claim computational restoration.


## Magnitude source lineage recovery (2026-12-21) — generation 6

The AssistX continuation now uses SensorGraft checkpoint `cp-assistx-rust-g6-20261221` (journal revision 62, 24 nodes / 29 edges). The exact SensorGraft pointer and NAS checksum are listed in the generation-6 handoff bundle.

A local Magnitude Git recovery checkout was found at `/tmp/magnitude-lineage-recovery.ewIESJ`. The previously reported commit `9b6e6ba10e9ada81ad72d5ccf8c3c02d910ca576` is present on local branch `recovery/strata-checkpoint-placement-20261219`, parent `f0067225e63687d8aa92b145a51b23fd85e3cfd1`, and is an ancestor of local HEAD `1731f1a8cdc6e04715e334e9731135e08f49a0a9`. Exact committed files (Cargo.toml, pinned.rs, sensorgraph.rs, journal.rs, incremental.rs, lib.rs) are archived with SHA-256 and Git blob IDs in the related NAS session package under `magnitude-source-snapshots/checkpoint-placement-9b6e6ba/`.

The local recovery checkout remains dirty (3 tracked modifications and 129 untracked entries); it was not modified. Fork remote `scottjoyner/magnitude` requires credentials unavailable to shell; the commit is unsigned/no verifiable signature. Treat local Git lineage as verified, but not external fork publisher authenticity. The upstream `magnitudedev/magnitude` main head was observed as `65c107f9e6cb654609a33ac0c66f9c7900084870`.

A4 remains open: no active Magnitude ReceiptJournal was found in inspected home/worktree/receipt/NAS scopes and no dedicated receipt-service process/unit was observed. The source provides `ReceiptJournal::open_read_only(path)`; only use it after exact existing path confirmation. Never call writable `open()` or create a journal during discovery. Do not treat historical fixtures or the Python strata-receipt-ledger as a live Magnitude session.


## SensorGraft generation 7 and cross-host Magnitude ReceiptJournal discovery (2026-12-21)

The current AssistX SensorGraph session checkpoint is `cp-assistx-rust-g7-20261221`, journal revision 70 (27 nodes / 33 edges). The project/session checkpoint is preserved independently from Magnitude's detailed computational receipt state.

Magnitude source lineage is locally recovered at commit `9b6e6ba10e9ada81ad72d5ccf8c3c02d910ca576` on `recovery/strata-checkpoint-placement-20261219`, parent `f0067225e63687d8aa92b145a51b23fd85e3cfd1`, ancestor of local HEAD `1731f1a8cdc6e04715e334e9731135e08f49a0a9`. The exact committed source tree is archived with per-file hashes under `magnitude-source-snapshots/checkpoint-placement-9b6e6ba/`. Fork publication/authenticity remains unverified (credentials required; unsigned/no verifiable signature). The dirty source-recovery worktree was preserved unchanged.

A4 cross-host checks covered x1-370, X-Wing, OptiPlex, Deathstar, Beelink, Joyner and ThinkPad. X-Wing has a separate 8050S inference server, but no ReceiptJournal descriptor was observed; other checked nodes had no matching receipt service/process or journal filename in scoped searches. The live source-bound Magnitude SessionId/PlanId/generation/SourcePins/ReceiptJournal head remain NOT CAPTURED. Evidence is NAS `evidence/cross-host-magnitude-session-discovery.json`, SHA-256 `27ce21121b26f593c308806da5504a687ffa529790fd3bb8d940fe6fdb487936`.

Continue A4 by inspecting X-Wing 8050S installation/service configuration and owner-approved target-host configuration for an exact pre-existing journal path. Use only `ReceiptJournal::open_read_only` after path/file confirmation. Never create/open a writable journal during discovery, or confuse the running inference server/model cache with the computational session. If all authorized sources are exhausted, record NO LIVE SESSION FOUND. Do not redeploy or alter the 8050S service.


## SensorGraft generation 8 — X-Wing runtime contract and ReceiptJournal boundary (2026-12-21)

Current AssistX checkpoint is `cp-assistx-rust-g8-20261221`, SensorGraft journal revision 78 (30 nodes / 37 edges). State SHA-256 `447e5dee38ea6629649b61ded2ef3ec4fda84e5683983d6b9877fe21a2bd8ef4`; DB SHA-256 `3fb1cd40a40b439f683be08b7fd1bc79990f7a598084e50eb92a027fa3570b0c`.

A3 Magnitude source lineage remains locally recovered at commit `9b6e6ba10e9ada81ad72d5ccf8c3c02d910ca576`, branch `recovery/strata-checkpoint-placement-20261219`, parent `f0067225e63687d8aa92b145a51b23fd85e3cfd1`, ancestor of local HEAD `1731f1a8cdc6e04715e334e9731135e08f49a0a9`. Exact committed tree remains archived under magnitude-source-snapshots/checkpoint-placement-9b6e6ba/. Fork auth and commit signature remain unverified.

A4 X-Wing-specific result: active 8050S Magnitude inference service has model/cache/device options but no native ReceiptJournal configuration. Active Qwen4 Strata API has slot_save_path and session_save_reclaim disabled. The Python strata_control .runs journal is operator action history; magnitude_receipt.py is an offline graph projection of client-observed receipts. Neither is the native Rust source-bound IncrementalSession ReceiptJournal. No native .sgj/.journal/session-state candidate was found in checked X-Wing runtime roots. Evidence is NAS evidence/xwing-runtime-receipt-contract.json (SHA-256 `927eb3d6c9da6768fb30148bb8d65fc0c7c7b206cc476e3e3bcc1b9c5596af5c`).

A4 remains blocked: MacBook Air and Raspberry Pi SSH authentication denied, therefore not inspected. Other prior checked fleet nodes had negative bounded searches. Next obtain authorized access for those uninspected hosts and inspect remaining designated host/service configs. Use native ReceiptJournal::open_read_only only after confirming the exact existing file path, type and ownership. If no native journal exists after the complete authorized inventory, record NO LIVE NATIVE SESSION FOUND and plan a new separately authorized session. Do not substitute model context save files, Python .runs, client projections or fixtures. No X-Wing services/configurations were changed.


## SensorGraft generation 9 — native receipt runtime and per-task path semantics

Current AssistX checkpoint: `cp-assistx-rust-g9-20261221`; SensorGraft revision 86 (33 nodes / 41 edges). State SHA-256 `865a2a90491fbd27ff2da39b4d8dbd3a7100e2f59828741742484c297e3ce3c0`; DB SHA-256 `f9e73550c9ac253eaae9c15ec8190d1a364ff47857095263ce8b66cccc5188b0`.

Native source code clarifies that `magnitude-strata-task-compute` takes explicit REQUEST.json, NEW_JOURNAL and NEW_SNAPSHOT paths; it refuses pre-existing outputs and produces a per-task journal/snapshot. `magnitude-strata-receipt-service` takes an explicit existing SNAPSHOT and serves read-only on loopback 127.0.0.1:19181 by default. Neither binary defines a default global session path.

A seven-host read-only runtime inventory (x1-370, X-Wing, OptiPlex, Deathstar, Beelink, Joyner, ThinkPad) found no native producer/exporter process or systemd unit and no listener on 19181–19183. MacBook Air and Raspberry Pi remain uninspected due SSH authentication denial. Receipt: NAS evidence/native-receipt-runtime-fleet-inventory.json, SHA-256 `374b72fe8b5df05f10a8ffcaae019851a1b2d8f1682afd18324f610d93d6a10a`.

A4 must now recover the actual owner-orchestrator invocation/config that supplied per-task paths, or gain authorized access to the remaining hosts. Do not confuse per-task fixture journals with a persistent shared IncrementalSession. No journal created/opened; no service changes.


## SensorGraft generation 10 — corrected AssistX/Magnitude integration boundary

Current checkpoint: `cp-assistx-rust-g10-20261221`; SensorGraft revision 94 (36 nodes / 45 edges). State SHA-256 `699d68fd8a60aded9007a6e724ec135adcbe48bbf7a815959f51a62dbe13b2cd`; DB SHA-256 `61699ba34cd47234167e6934938495fcff06f2c3ca7f02b1f6e78199a1736c6f`.

A review of the recovered Magnitude source and AssistX phase123–126 work corrects the prior assumption that an existing chat orchestrator merely had a missing journal path:
- Magnitude's `magnitude-strata-task-compute` is a one-shot CPU-only bounded `assistx.strata-task.v1` graph-arithmetic producer, explicitly **not a general chat/inference completion hook**. It expects the trusted AssistX claim worker to authenticate/reserve task, claim, agent, owner and lease before invocation.
- No production invocation of this task producer exists outside its own package/docs/tests in the recovered Magnitude commit.
- AssistX `ReceiptSupervisor` phases123–126 are historical immutable snapshot readers, with fenced child, bounded pagination and stale-witness handling. Their docs explicitly exclude active writer recovery, persistent daemon and production routing.
- No production call sites for `ReceiptSupervisor(...)` or `RecoveryPromotion(...)` exist in the reviewed AssistX worktree commit `4b0389ea855bd7d45248b627053d7db53487a88f`.
- Historical AssistX ingestion is opt-in; it does not re-execute Magnitude plans and independent replay remains false.

The Phase122 offline native journal is documented at 404,628 bytes and SHA-256 `c2b285a4578d5d4ea7e4b3e1c1c69e91dcae6c9a22f803fce7ae23d65e23bb4a`. No exact match was found among 83 candidate .journal files in selected local scopes; remaining NAS backup roots were not completely scanned. Do not label it a live session.

Next design choice: (A) authenticated per-task claim-worker integration for bounded graph arithmetic, or (B) a separate long-lived interactive session writer with stable SessionId/PlanId/SourcePins and generation checkpointing. Keep historical receipt ingestion independent. No production code or services were changed.
