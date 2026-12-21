# R002/R003: AssistX capacity migration candidate

Status: R004 QUALIFIED on 264 pinned synthetic cases; NOT DEPLOYED.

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
