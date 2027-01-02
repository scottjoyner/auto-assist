# DHWR SDK offline evidence review
Research-only standalone Rust client. This is not a scheduler integration, lease, live registration, economic settlement, or execution admission.
The implementation calls SensorGraft's native review_bounded API, rather than reimplementing graph derivation or verification.

## Pinned dependency
SensorGraft candidate dcd730b7ad8b8500942ab3c3920272a9199955a7; Git tree e3a715620cfb7defa445da589d5b4ab85f3c6e60. Stage an independently obtained checkout of that commit in a sibling directory named sensorgraft, adjacent to this client directory. The manifest pins all 138 Rust build-scope files; verify it before building. The manifest is a retained trust input, not a signature or provenance proof.
Use Rust 1.99.0, cached dependencies, and:
    python3 verify_dependency.py
    cargo build --release --locked --offline
Invoke the resulting executable with four arguments: GRAPH EVIDENCE PINS EXPECTED_TIP. The caller must retain pins and composite tip independently; deriving them from unverified input defeats the intended trust boundary. Success emits one canonical JSON observation. Refusal returns nonzero and no stdout receipt. Observed revision is local snapshot context, not distributed freshness.
The qualification script expects a scratch root containing review (built executable), graphs (23 prior snapshots), vectors (seven synthetic vector directories named by generation count, two historical directories historical-0 and historical-1), and results. It compares complete receipt bytes against the independently retained vector expectations, checks snapshots are unchanged, and exercises isolated negative controls. It never points at production data.
