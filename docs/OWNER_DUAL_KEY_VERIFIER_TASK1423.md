# Dual-key trust-anchor rehearsal and caller transaction — Task 1423, cycle 231

**Disposition:** isolated enrollment rehearsal and SQLite caller-transaction prototype EXECUTED. Production trust enrollment, custodian authority, and publisher integration remain BLOCKED.

## Baseline and current live trust state

The Task 1411 dual-key verifier remains an isolated candidate, not imported by the production publisher. Its fixed anchors are:

- Owner: `/etc/assistx/trust/runtime-approval-owner.pub`
- Security witness: `/etc/assistx/trust/runtime-approval-security.pub`

At 2026-12-12 21:19:30 UTC, a read-only metadata check found:

| Path | UID:GID | Mode |
|---|---:|---:|
| `/etc` | 65534:65534 | 0755 |
| `/etc/assistx` | 65534:65534 | 0755 |
| `/etc/assistx/trust` | 65534:65534 | 0755 |

Both fixed anchor files remain absent. The user-owned candidate `/home/scott/assistx-owner/runtime-approval-owner.pub` is UID:GID 1000:1000, mode 0600, 113 bytes. It is not a trust anchor and its provenance remains unestablished. No candidate contents or private key material were read during this recheck.

Noninteractive sudo is unavailable. The live `load_dual_trust_anchors()` check was executed read-only and returned the expected fail-closed result: `ValueError dual_key_trust_path_untrusted`.

## Enrollment rehearsal

Added `tests/test_runtime_owner_dual_key_transaction_rehearsal.py::test_isolated_enrollment_rehearsal_loads_two_synthetic_public_anchors`.

- Two independent ephemeral Ed25519 private keys are generated in memory.
- Only their public PEM encodings are written into pytest's temporary directory.
- The production loader's actual openat/no-follow path walk and PEM parser are exercised against those temporary files.
- A test-only `os.fstat` metadata shim supplies UID 0 and safe directory mode bits so the root-owned checks can be exercised without privilege.
- The loaded public keys are compared byte-for-byte with the two generated public keys.
- A dual-signed synthetic receipt is verified through `verify_rooted_dual_receipt()`.
- The test asserts that only the two public anchor files exist; no private-key file is created.

**Critical limitation:** the temporary files remain actually owned by UID 1000. The root metadata shim is a unit-test simulation, not a real root-owned installation, not proof that the live host trust path is safe, and not an enrollment authorization. The actual live loader still fails closed. No files were written beneath `/etc`.

## Dual-key tranche 3 — transactional caller prototype

Added:

- `scripts/runtime_owner_dual_key_transaction_rehearsal.py`
- `tests/test_runtime_owner_dual_key_transaction_rehearsal.py`

The rehearsal uses a disposable file-backed SQLite database. Within one `BEGIN IMMEDIATE` transaction it:

1. Reads the current generation and active current-roster hash.
2. Checks the manifest's expected generation against current state.
3. Verifies both Ed25519 signatures against the current roster hash.
4. Inserts the nonce and receipt hash into unique constraints.
5. Performs generation CAS with an exact row-count check.
6. Inserts the grant record.
7. Commits; any exception rolls back all three writes.

Seven new tests cover positive synthetic enrollment, successful atomic grant, nonce reuse with a newly signed next-generation receipt, stale generation, roster drift, roster revocation, injected grant-write failure with full rollback, and concurrent same-generation approvals where exactly one commits.

The SQLite prototype is **not production integration**. SQLite writer locking applies to processes sharing the same database file and correctly functioning filesystem locks; it is not a distributed consensus layer across independent hosts/databases. It does not prove Neo4j transaction semantics, production durability settings, or atomicity with any live publisher state. A production implementation must use the actual state database's transaction and uniqueness/CAS facilities.

Additional production requirements:
- The roster hash must come from the authoritative current roster and bind the relevant epoch/revocation state; a fixture table is not a roster authority.
- A trusted clock must supply the receipt verification time.
- Nonce/receipt-hash retention and cleanup must preserve replay protection for the full validity and audit windows.
- External effects must be represented through a transactional outbox or another explicitly designed consistency boundary.
- Key rotation/revocation, anchor-version control, and independent custody approval remain separate gates.
## Validation

- Existing Task 1411 combined regression: 96 passed.
- New tranche-3 rehearsal suite: 7 passed.
- Combined regression after tranche-3 addition: 103 passed.
- Ruff: PASS.
- Python compile: PASS.
- Trailing-whitespace scan: PASS.
- Live production anchor load: EXPECTED BLOCKED, `dual_key_trust_path_untrusted`.
- Worktree base: `e3ddfe441725614f7521dae492f655c9ad3e5be2`.
- Branch: `feat/inference-owner-dual-key-task1411`; candidate files remain uncommitted/unpushed.

## Security and change-control boundary

No private production key was read, generated, exported, copied, or sent to an inference endpoint. Synthetic private keys existed only in process memory during tests. No production trust file, production configuration, publisher, router, service, or graph state was changed. No GitHub/Jira write or deletion occurred. No commit, push, deployment, or service restart occurred. WU-005/006 remain HOLD.

The independent X-Wing model review was advisory only: both responses ended at the output limit. Neither was used as acceptance evidence; the source inspection and tests are authoritative for this tranche.
