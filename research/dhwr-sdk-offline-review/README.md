# DHWR SDK offline evidence review
Research-only standalone Rust client. This is not a scheduler integration, lease, live registration, economic settlement, or execution admission.
The implementation calls SensorGraft's native review_bounded API, rather than reimplementing graph derivation or verification.

## Pinned dependency
SensorGraft candidate 2fd866b267d5f0692b8219c50209ea1a97b3e347; Git tree 1a8fe57f1cd8be0f36362b43939ee349abe62f48. Stage an independently obtained checkout of that commit in a sibling directory named sensorgraft, adjacent to this client directory. The manifest pins all 145 Rust build-scope and MFCK fixture/oracle files; verify it before building. The manifest is a retained trust input, not a signature or provenance proof.
Use Rust 1.99.0, cached dependencies, and:
    python3 verify_dependency.py
    cargo build --release --locked --offline --bins
Invoke dhwr-sdk-offline-review with four arguments: GRAPH EVIDENCE PINS EXPECTED_TIP. The caller must retain pins and composite tip independently; deriving them from unverified input defeats the intended trust boundary. Success emits one canonical JSON observation. Refusal returns nonzero and no stdout receipt. Observed revision is local snapshot context, not distributed freshness.
The qualification script expects a scratch root containing review (built executable), graphs (23 prior snapshots), vectors (seven synthetic vector directories named by generation count, two historical directories historical-0 and historical-1), and results. It compares complete receipt bytes against the independently retained vector expectations, checks snapshots are unchanged, and exercises isolated negative controls. It never points at production data.

## Joint DHWR/MFCK review
Invoke dhwr-mfck-joint-review with GRAPH EVIDENCE DHWR_PINS PAIR_PINS.
The independently retained pairing file contains composite_tip, portfolio_receipt, portfolio_context and pair.
The joint consumer calls the native DHWR/MFCK review against one loaded snapshot; it does not implement an economic optimizer or authorize dispatch.
Run qualify_joint.py against a fresh scratch root with the staged sensorgraft source, prior graphs and vectors, results, joint-graphs, pairs and the joint executable named joint. It builds disposable combined fixtures from the previously persisted DHWR graph and independently retained MFCK projection. The Python oracle derives expected pairing and receipt bytes independently of Rust. This is fixture-only joint observation, not live atomic multi-producer publication.
