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

## R007 next actions

1. Extend the differential recorder with approved anonymized historical allocation requests and adversarial numerical/identity boundaries. Keep the synthetic corpus pinned.
2. Compare R006 planner recommendations with R005 fail-closed capacity evidence. Recommendations must never override freshness, blocked-node, owner, resource or endpoint admission policy.
3. Introduce a typed allocation request/result contract and separate reusable library from CLI; preserve advisory-only output.
4. Connect Magnitude economics: expected reuse, reacquisition cost, ContextPacket reconstruction, evidence confidence, displacement and switching costs. Keep knowledge acquisition and execution migration as separate decision gates.
5. When SensorGraph MCP becomes available, read status, watermark, capacity and recent evidence first. Persist only a compact immutable observation with source commit, pinned blobs, fixture digest, run ID, environment and evidence hash, subject to owner/fence checks. No direct SQLite writes.
6. Evaluate Trace Viewer ingestion as the next independent migration target. Preserve SensorGraft, FleetGraph and qualified Strata kernels.
7. Measure real service RSS, startup and latency under matched, resource-admitted loads. Shadow compare before proposing any deployment. No live wiring or traffic change without separate approval.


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
