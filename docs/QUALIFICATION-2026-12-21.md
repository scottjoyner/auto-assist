# Qualification receipt — 2026-12-21

Environment: Fleet Commander host, existing isolated worktree; Python 3.12 existing esp-tools environment; Rust 1.91.1 and cached Magnitude libraries. Native artifacts were written only into temporary /tmp locations.

## Python test suite

Exact result: **182 passed, 8 skipped, 0 failed**, 40.81 seconds. One Starlette PendingDeprecationWarning about python_multipart. Skips must not be counted as passes.

Covered:
- tests/test_core_numeric_answer.py
- tests/test_core_witnessed_terminal.py
- tests/test_core_graph_delivery.py
- tests/test_core_native_transport.py
- tests/test_core_service_composition.py
- tests/test_fleet_resource_slot_ledger.py
- tests/test_stale_claim_retry.py
- tests/test_stale_claim_retry_neo4j.py
- tests/test_inference_attempt_recovery.py

Python syntax compilation passed for core_numeric_answer.py, historical_numeric_subgraph.py, historical_numeric_registry.py, qualify_historical_numeric_index.py and historical_registry_ancestry.py.

## Rust/native historical qualification

Rust compiler: 1.91.1. Compiled scripts/verify_historical_numeric_receipt.rs against the existing cached magnitude-strata-knowledge, serde_json and sha2 libraries. Receiver binary was placed in disposable /tmp and removed after use.

Full qualification: **exit 0**, 101.66 seconds, using /nas/research-data/eapr-157-routed-live.HH0Cxb.
- 10 historical numerical receipts; cold index 32 backend dispatches; unchanged cache 0; sparse change 8 dispatches / six reused.
- Recursive graph: 14 queries, full 56 dispatches, unchanged 0, sparse change 20 dispatches / nine reused, provenance-only 12 dispatches / eleven reused.
- Portable subgraphs: four transfer cases; exact closure and independent process recomputation.
- Incremental deltas: exact packet reconstruction.
- Cached deltas: zero dispatches on unchanged branches; full-recompute parity.
- Multi-checkpoint reconciliation: disjoint, overlap, three-base, stale provenance and conflicting-version cases; order-independent. Three conflict versions preserved.
- Durable registry: five versions, four roots plus one merge; 11/14 reused, 12 dispatches; three conflicting versions preserved; idempotent merge; restart parity; one concurrent winner, stale writer rejected.
- Ancestry: four ancestry versions at head sequence five; 3,450-byte proof; signed-head verification and public-key-only receiver; 11 negative controls rejected; payload availability explicitly not verified.

Historical Phase 157 plan SHA-256: af1be19f28324cd64b18fe769ebe1d7cfdccf76c21162c8e2998e0019aa5e519. Original archive read-only SHA256SUMS check was 52/52 in earlier qualification. No archive modifications or new inference requests.

## Git / NAS handoff

Local engineering commit: 3fb2c6787ed62919e1ab769d783152bab9aed15f (23 files). Local push over HTTPS failed because this host could not prompt for GitHub username credentials. Do not claim this engineering commit was pushed.

A separate GitHub handoff branch was created from base d8dc1cc8c3992425c4bd73347b127e6c6ca3075d: handoff/strata-computational-memory-20261221. The handoff markdown and this qualification report are committed there; that branch is a documentation copy, not a mirror of all 23 engineering source files.

Full 23-file source + test + docs snapshot with SHA256SUMS was copied and read-back verified on NAS at:
 /nas/research-data/assistx-strata-computational-memory-handoff-20261221T1525EST

NAS share //192.168.1.202/fileserver was mounted, 23 TiB available. Root free 201 GiB was narrowly above the 200 GiB reserve; no reserve bypass was attempted.

## Production / distributed blockers

Historical/offline only. No production admission, live Strata model execution or production SensorGraph ingestion. Cross-host exchange unqualified: X-Wing SSH rejected local config ownership/permissions. Runtime-owner release/quiescence signing authority not established; inspected trust-anchor public key path absent. Local registry head pin is externally supplied and does not constitute distributed consensus or rollback-proof anchoring. Native SensorGraph importer uses a distinct evidence schema; do not forge identities or merge separate ledgers. Some database integration tests were skipped. Production graph writes, witness advancement, inference requests and archive writes: zero.

Current operator restrictions remain in force: protect the 73 GB fleet-traces.db and NO-REINGEST; no service retirement without specific approval; no model starts/stops, no production task dispatch, no emergency swap changes, no SSD reserve bypass, no TPM mutation or persistent witness advancement.
