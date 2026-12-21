# AssistX Rust capacity and allocation research

Status: R004 capacity forecast parity qualified; R005 advisory safety guard has 15/15 native controls; R006 allocation planner has 265/265 differential parity, 5/5 native unit tests and 5/5 malformed-input controls. NOT DEPLOYED.

This standalone research executable reads one forecast input JSON object per line
and returns one result per line. It has no network, scheduler, process-control,
database or production-service integration. The Python oracle is pinned to
Git blob 46d2cd1aae2bf5cfdf23a0584280a8c27e3eb5d2 at commit
8db21b197c0f1da20953fa11d008d97068865aee.

## Reproduce

From the repository root in an isolated, resource-admitted build environment:

    python3 scripts/record_capacity_rust_baseline.py --output /tmp/capacity-r001.jsonl
    cargo build --offline --locked --release --manifest-path research/rust-capacity/Cargo.toml
    python3 research/rust-capacity/replay.py research/rust-capacity/target/release/assistx-capacity-research /tmp/capacity-r001.jsonl

The recorded fixture digest is
7b46071f144491154b90da2bbd05729afa59dc6c364fdfeef29a59fa9ceaf8ef.
All 264 cases must match, the two native output streams must be byte-identical,
and all four malformed-input controls must reject. The committed Cargo.lock pins the dependencies used during qualification.

## Scope and limitations

The candidate is deliberately advisory-only: force_kill and executable are
false. This port preserves legacy forecast semantics within the tested input
domain; it is not an admission authority. Known legacy behavior includes counting
operator-blocked/maintenance capacity, duplicate throughput observations and
nonpositive throughput/target inputs. Those require a separate, independently
qualified policy change. JSON coercion outside the recorded input domain,
floating-point accumulation and rounding at adversarial boundaries, stale
observations, and numerical overflow need dedicated differential controls.
The 1 MiB input line and 10,000-row collection limits intentionally reject
oversize requests rather than emulate unbounded Python input.

## Evidence

R001 fixture independently regenerated in the isolated environment on
2026-12-21: 264/264 deterministic and advisory-only, exact original SHA-256.
Fleet observation: available RAM 44,717,372 KiB; swap free 36 KiB;
I/O full avg300 1.27. Rust toolchains were located under
/home/scott/.rustup/toolchains, but not on the inspected shell PATH.
The initial x1-370 compilation hold remained in force. On X-Wing, an isolated
secondary-disk workspace used Rust 1.96.0, one offline build job and cached
serde_json 1.0.149. The release build completed in 4.67 s; locked replay passed
264/264 with four negative controls and no advisory violations. Six paired timed
trials yielded median 18.778 ms Python vs 3.2835 ms Rust (5.72x) for synthetic
264-case JSONL process execution, including startup and IPC. These results do
not measure production service latency or establish safe admission authority.
See evidence/r004.json for measurements. No service changes or deployment.
rust-anything itself has not yet been installed or executed.


## R006 — Native allocation planner

The R006 executable is an isolated Rust JSONL planner at
`research/rust-capacity/src/bin/allocation_research.rs`. It ports the pinned
`build_allocation_plan` behavior, including priority, quality, throughput,
confidence, current load, displacement, verified task reliability, KV-cache
locality, ContextPacket savings, session affinity, rejected placements,
alternatives and opportunity cost. It does not dispatch, reserve capacity,
or control workers.

Pinned Python inputs:

- Commit: `8db21b197c0f1da20953fa11d008d97068865aee`
- `allocation_engine.py` Git blob: `8c3113c44f65349b333767c195bf517c04d072bd`
- `kv_cache.py` Git blob: `232b7e2b76243169cf174db1d70c562eb2cd7f90`

The R006 baseline contains 265 deterministic synthetic cases. On X-Wing,
Rust/Cargo 1.96.0 and locked `serde_json 1.0.149` were used. A clean,
single-job release build completed in 10.766 seconds. Formatting and Clippy
passed, five Rust unit tests passed, and replay yielded 265/265 exact JSON
matches, deterministic output, five rejected malformed/oversized inputs and
zero advisory violations.

Eight paired fresh-process trials measured median 64.519 ms for Python versus
21.172 ms for Rust, a 3.05x process-level ratio in this synthetic JSONL
workload. This includes process startup, parsing, allocation and serialization.
It excludes service, network, database and model inference costs, and is not a
production latency benchmark. See `evidence/r006.json` for full samples,
hashes, host resource snapshot and limitations.

### Reproduce R006

From repository root:

    python3 scripts/record_allocation_r006.py --repo-root . --output /tmp/allocation-r006.jsonl
    rustfmt --edition 2024 --check research/rust-capacity/src/bin/allocation_research.rs
    cargo clippy --locked --manifest-path research/rust-capacity/Cargo.toml --bin allocation_research -- -D warnings
    cargo test --locked --manifest-path research/rust-capacity/Cargo.toml --bin allocation_research
    cargo build --locked --release --manifest-path research/rust-capacity/Cargo.toml --bin allocation_research -j 1
    python3 research/rust-capacity/replay_allocation_r006.py research/rust-capacity/target/release/allocation_research /tmp/allocation-r006.jsonl

The recorder fails closed when either pinned Python Git blob changes. The replay
checks exact output parity, deterministic replay, advisory-only results and
bounded malformed-input rejection. Benchmark runner:
`research/rust-capacity/benchmark_allocation_r006.py`.

## Promotion boundary

The Python planner remains the active implementation. R006 is not a production
replacement or admission authority. Before considering integration, qualify
approved historical workload fixtures, real read-only shadow comparisons,
freshness and identity constraints, the R005 capacity guard boundary, resource
accounting, rollback and independent operator approval. Do not route live
requests to this binary.


## R007 — typed input-contract hardening

A separate adversarial probe exercised 23 additional JSON shapes. The R006
candidate produced eight differences on values outside the typed fleet wire
domain: non-string node identifiers, non-string capability values,
non-array/non-string loaded-model identifiers, and non-string KV-cache
affinity identities. The fleet NodeRegistryEntry schema declares node IDs and
hosts as strings and capabilities as `list[str]`. R007 makes these assumptions
explicit at the native JSONL boundary and fails closed rather than attempting
ambiguous coercions.

R007 adds seven native unit tests total (the five R006 planner tests plus two
typed-boundary tests) and extends replay to 14 malformed/contract controls.
Results: 265/265 exact output parity on the original pinned typed synthetic
corpus, deterministic replay, 14/14 invalid/oversized inputs rejected, zero
advisory violations. Formatting and Clippy passed; clean locked release build
completed in 9.83 seconds.

Eight paired fresh-process trials measured median Python 64.195 ms versus
Rust 20.840 ms, a 3.08x ratio for the same 265-case synthetic workload. This
is not a production service benchmark. See `evidence/r007.json` for source
pins, schema provenance, full timing samples, binary/source hashes and
limitations.

Reproduce the R007 boundary controls after the R006 baseline recorder:

    python3 research/rust-capacity/replay_allocation_r007.py research/rust-capacity/target/release/allocation_research /tmp/allocation-r006.jsonl

The Python implementation remains active. These checks do not grant admission
authority and do not imply live AssistX integration.
