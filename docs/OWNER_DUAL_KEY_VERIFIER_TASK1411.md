# Dual-key owner approval verifier — Task 1411, tranche 2

**Status:** isolated implementation candidate; not production-integrated, committed, or deployed.

## Baseline and lineage

- Prior Task 1399 base: `e3ddfe441725614f7521dae492f655c9ad3e5be2`.
- Prior candidate preserved unchanged in `/home/scott/worktrees/task1399-owner-dual-key-20261212`.
- New worktree: `/home/scott/worktrees/task1411-owner-dual-key-20261212`.
- Branch: `feat/inference-owner-dual-key-task1411`.
- No GitHub/Jira writes, commits, pushes, production writes, or service changes.

## Tranche 2 implementation

1. Trust-anchor loading now walks absolute paths using directory file descriptors and `openat`-style `dir_fd` operations. Every directory is opened with `O_DIRECTORY|O_NOFOLLOW`; each opened directory and the final anchor are checked with `fstat` for UID 0 and no group/world write bits. The leaf must be a regular PEM Ed25519 public key. This removes the previous lstat-then-open parent substitution window.
2. Intermediate directory descriptors are closed on normal and exception paths. An injected `fstat` failure test verifies descriptor cleanup.
3. A bounded read helper loops across short reads and never buffers more than limit+1. It is used for detached receipts and trust anchors.
4. Detached receipt paths are walked with no-follow directory descriptors; symlinked parents and leafs, special files, empty/oversized data, duplicate JSON fields, non-finite JSON and non-object JSON are rejected.
5. The verifier now validates the `ValidatedManifest`-shaped object, required payload fields, string identities, SHA-256 checksum format, integer generation values, nonnegative expected generation, and exact `generation = expected_current_generation + 1` before comparing signed receipt claims.
## Validation receipts

- Dual-key verifier suite: **49 passed**.
- Combined regression command:
  `python3 -m pytest --noconftest -q -p no:cacheprovider tests/test_runtime_projection_approval.py tests/test_runtime_owner_approval_receipt.py tests/test_fleet_roster_approval_guard.py tests/test_live_admission_keepalive_contract.py tests/test_runtime_owner_dual_key_receipt.py`
- Combined result: **96 passed, 0 failed**.
- `python3 -m py_compile scripts/runtime_owner_dual_key_receipt.py tests/test_runtime_owner_dual_key_receipt.py`: PASS.
- `ruff check scripts/runtime_owner_dual_key_receipt.py tests/test_runtime_owner_dual_key_receipt.py`: PASS.
- `git diff --check`: PASS.
- Dual-key tests include distinct key loading, same-key rejection, non-Ed25519 rejection, group/world-writable anchor and parent rejection, parent/leaf symlink rejection, short reads, FIFO/directory rejection, malformed manifest, generation range, stateless replay behavior, and descriptor cleanup.
- Successful anchor-load tests use synthetic root metadata in a test shim; they do not establish that the live host's trust hierarchy is safe.

## Security boundaries that remain

- `verify_dual_receipt` is deliberately stateless. It authenticates the nonce but does not consume it. A still-valid receipt verifies repeatedly. The production caller must atomically enforce a durable unique nonce/receipt-hash fence, generation compare-and-swap, and state transition in one transaction.
- The caller must load and validate the current independent required-node roster; a matching caller-supplied hash does not prove roster freshness or revocation state.
- Receipt identity labels are claims. The two independently controlled keys, their custodian identities, and out-of-band owner/security authority verification must be established by the custody process.
- Key rotation, revocation, and trust-anchor rollover are not implemented here.
- This module is not imported by the production publisher. No fallback to the legacy single-key verifier is authorized by this candidate.
## Live host disposition

The live rooted loader was executed read-only and failed closed with:

`ValueError dual_key_trust_path_untrusted`

Current observations:
- `/etc`, `/etc/assistx`, and `/etc/assistx/trust` are UID/GID 65534, mode 0755.
- `/etc/assistx/trust/runtime-approval-owner.pub` is absent.
- `/etc/assistx/trust/runtime-approval-security.pub` is absent.
- The existing user-owned public-key candidate is not a trust anchor.
- No private key material was read, generated, copied, or used outside ephemeral in-memory test keys.

No attempt was made to repair or chown `/etc`, create production anchors, install keys, alter the runtime publisher, change admission, or restart services.

**Disposition:** isolated verifier tranche 2 tested; production trust provisioning and publisher integration remain BLOCKED. WU-005/006 remain HOLD.
