# AssistX Rust migration — full agent handoff (2026-12-21)

## Authority and scope
Continue R006 native allocation engineering in an isolated research workspace. Preserve original data and existing service state. Commit and push relevant research changes, verify remote contents, never merge or deploy without separate qualification. No production admission authority. Keep the knowledge repository current.

## Canonical state
Repository https://github.com/scottjoyner/auto-assist
Branch research/rust-migration-r001-capacity-20261221
Qualified evidence head 48e82fbdea32735c8b2f5ed4f121ec4426d9c9d9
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
Guard is research-only. Its duplicate-observation cleanup is quadratic and its lines() input reader checks size after allocation; fix both before hostile-input qualification. Strict online AND service_ok and normal control mode are intentional candidate policy choices, not yet approved production semantics. Missing timestamps and identity fail closed. No live shadow validation, independent clean rebuild, fuzzing, upstream rust-anything execution or production integration. Do not claim production latency gains.

## R006 next actions
1. Pin allocation_engine.py, kv_cache.py and tests from the canonical Python commit. Record exact full outputs, including ties, cache tiers, operator controls, rejected placements, confidence, session affinity, and opportunity costs.
2. Implement native allocation in a separate binary/crate; preserve advisory-only semantics and original parity before introducing guard policy changes.
3. Qualify with deterministic replay, malformed and adversarial controls, resource bounds, and paired benchmark. Fix R005 complexity and input framing first.
4. Integrate verified computational knowledge reuse, acquisition and displacement economics only as a separately qualified R007 policy.
5. Extend migration to trace-viewer ingestion, fleet-topology, launcher, watchdog, resilience and power services; preserve existing native SensorGraft/FleetGraph and Strata.
6. Publish source, tests, lockfiles, exact commit IDs, checksums, limitations, and NAS archive receipts. Update knowledge repo with durable pointers.
