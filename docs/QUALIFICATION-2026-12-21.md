# Qualification receipt — 2026-12-21

**Environment:** Fleet Commander host, existing isolated worktree `wt-assistx-persistent-strata-relay-20261207`; Python 3.12 existing `esp-tools` environment; Rust 1.91.1 and cached Magnitude libraries. All native index and database artifacts created under disposable `/tmp` locations.

## Python

Command:

```sh
timeout 120 env PYTHONDONTWRITEBYTECODE=1 PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 \
  PYTHONPATH=src:/home/scott/.venvs/esp-tools/lib/python3.12/site-packages:/home/scott/.local/lib/python3.12/site-packages \
  /usr/bin/python3.12 -B -m pytest -q -p no:cacheprovider \
  tests/test_core_numeric_answer.py tests/test_core_witnessed_terminal.py \
  tests/test_core_graph_delivery.py tests/test_core_native_transport.py \
  tests/test_core_service_composition.py tests/test_fleet_resource_slot_ledger.py \
  tests/test_stale_claim_retry.py tests/test_stale_claim_retry_neo4j.py \
  tests/test_inference_attempt_recovery.py
```

Result: **182 passed, 8 skipped, 0 failed**, 40.81 seconds. One unrelated Starlette pending deprecation warning (`python_multipart`). Skips must not be counted as passes.

## Native Rust receiver and historical qualification

Rust compiler: `rustc 1.91.1`. Compiled `scripts/verify_historical_numeric_receipt.rs` against the existing cached `magnitude-strata-knowledge`, `serde_json`, and `sha2` libraries under `/home/scott/worktrees/task1454-magnitude-producer-20261213/inference/target/debug/deps`. Binary placed in disposable `/tmp`, then removed.

Qualification command executed `scripts/qualify_historical_numeric_index.py` against `/nas/research-data/eapr-157-routed-live.HH0Cxb`; exit 0, 101.66 seconds. Repeated all historical-only index, DAG, portable closure, incremental delta, cached delta, multi-checkpoint reconciliation, durable registry and ancestry proof scenarios. No new model calls, no writes to original archive and no production admission.

Key recorded outputs:
- 10 numerical historical receipts; 32 cold native backend dispatches; unchanged cache dispatches 0; sparse change 8 dispatches / six reused.
- Recursive DAG 14 queries; full 56 dispatches; unchanged 0; changed values 20 dispatches / nine reused; provenance-only 12 dispatches / eleven reused.
- Four portable subgraph transfer cases and five delta transfer cases; exact reconstruction.
- Checkpoint-cache scenarios: 0 dispatches for unchanged checkpoints; full recomputation parity.
- Checkpoint reconciliation: disjoint, overlap, three-base, stale provenance, conflicting versions; order independent; 3 conflicting logical IDs retained in parent branches.
- Registry: 5 versions; four roots and one merge; 11 reused / 12 native dispatches; three conflicting versions preserved; idempotent merge; one winner / one stale concurrent writer rejected.
- Ancestry proof: four ancestry versions at head sequence five; 3,450-byte proof; signed-head verification and public-key-only receiver; 11 negative controls rejected; payload availability not verified.
- The Phase 157 source archive SHA256SUMS was replayed at 52/52 during previous read-only qualification; do not reingest or rewrite it.

## Git and NAS state at handoff

Base commit: `d8dc1cc8c3992425c4bd73347b127e6c6ca3075d`. Existing branch `review/persistent-strata-relay-20261207`, remote `origin` at `https://github.com/scottjoyner/auto-assist.git`. Before packaging, local candidate had 14 tracked modified files and eight untracked relevant files including this report and `historical_registry_ancestry.py` (confirm exact file list via the adjacent manifest).

NAS mount: `//192.168.1.202/fileserver` mounted at `/nas`; read-only `df` 81 TiB total, 58 TiB used, 23 TiB available (72%). Root free was 201 GiB, just above the operator's 200 GiB reserve. This handoff does not use local SSD reserve for large archive copies.

All experiment outputs remain historical/offline qualification. The production owner-attestation service, cross-host SSH trust, authenticated live Strata model execution, native SensorGraph evidence integration and production publication remain HOLD/unverified.
