# Auto-assist / auto-ingest r9→r10 lineage reconciliation (2026-11-28)

Author: `impl-autoassist-20261128` (slice-2 implementation subagent)
Guard: `FLEET_LAUNCH_HOLD SWAP_RESERVE_LOW` — light, bounded, git-only work. No builds,
tests, services, bulk staging, deletions, pushes, merges, or gate changes.

## 1. Lineage verdict (independently verified)

Verified from a clean read-only inspection of canonical
`/media/scott/SSD_4TB/hermes-home/home_scott_git_auto-assist` and a fresh worktree
(`impl-autoassist-20261128`) based on `origin/main`:

| Fact | Evidence | Result |
|------|----------|--------|
| r9 `ed38efb7` tree-identical to an r10-branch commit | `git rev-parse ed38efb7^{tree} 8881603c^{tree}` | both `dbcfcfea774840b355fa556d40766d4e715c7dfd` |
| Empty diff between them | `git diff --stat ed38efb7 8881603c` | empty |
| Common ancestor of r9 and r10 | `git merge-base ed38efb7 8881603c` | `cc6d1d86` |
| r10 integration tip | `git rev-parse origin/integration/round7-auto-assist-padded-id-normalization-r10-20261126` | `af57f003` |
| r10 branch set above `cc6d1d86` | `git log --oneline cc6d1d86..af57f003` | 6 commits (below) |
| r9 behind `origin/main` | `git rev-list --count ed38efb7..origin/main` | 69 |
| r10 tip behind `origin/main` | `git rev-list --count af57f003..origin/main` | 69 |
| r10 tip vs main merge-base | `git merge-base af57f003 origin/main` | `69d4907c` |
| r10 commits already on main? | `git cherry -v origin/main af57f003` | all `+` (none matched by patch-id) |

**Verdict:** r9 (`ed38efb7`) is **superseded**. It is not merely "similar" to the r10
branch — it is *tree-identical* to `8881603c`, the **first** commit on the r10
integration branch. The full r10 set above `cc6d1d86` is:

```
8881603c  fix(auto-ingest): emit stripped identifiers in links and node_id (r9)
b502c264  fix(auto-ingest): mint contract UUID for blank/malformed correlation ids
ee203c1e  fix(auto-ingest): emit sink-supported schema_version
3182bf0a  fix(assistx): make dry_run preview side-effect free (r13)
8dcc9d7c  test(assistx): retire stale dry-run task-status xfail (r17)
af57f003  test(assistx): retire stale dry-run xfail docstring (r18)
```

Slice-1 framing correction: the tree-identical commit is `8881603c` (not `af57f003`,
which is the tip). There are **5** additional commits after `8881603c`, for **6** total
above `cc6d1d86` — consistent with slice-1's six-commit list, but with the roles of the
tip and the tree-identical commit swapped.

The full r10 branch is **9 commits** ahead of the main divergence point `69d4907c`:
three uncounted prerequisites `bca4a16b`, `05ccee7a`, `cc6d1d86` precede the six above.
`origin/main` contains **none** of these nine (git cherry all `+`), and its
`src/assistx/auto_ingest_client.py` still carries the pre-fix behavior
(`schema_version = "2026-08.v1"`, `cid = correlation_id or str(uuid4())`, no stripping).

### Correct base for an r10-style branch

**Use the r10 integration tip `af57f003`**
(`origin/integration/round7-auto-assist-padded-id-normalization-r10-20261126`), **not**
bare `origin/main`. Rationale:

* The integration tip already contains r9's change plus all five follow-ups; it is the
  unique branch carrying the complete r10 work tree.
* `origin/main` has zero of the nine auto-assist commits. Basing on it silently drops the
  entire auto-ingest/assistx program and recreates the superseded r9 state.
* The 69-commit gap to main is a separate integration debt. Close it with a deliberate
  merge/rebase + conflict resolution, not by choosing main as the base.

Recommended continuation (no replay needed):

```bash
git switch -c r10-continuation-20261128 \
  origin/integration/round7-auto-assist-padded-id-normalization-r10-20261126
```

## 2. Why option (a) (clean rebase onto `origin/main`) was rejected

Attempted in fresh worktree `/home/scott/worktrees/impl-autoassist-20261128` based on
`origin/main` (`8c42cf1a`):

```
git cherry-pick 8881603c
CONFLICT (content): Merge conflict in tests/test_auto_ingest_client_contract.py
error: could not apply 8881603c... fix(auto-ingest): emit stripped identifiers in links and node_id (r9)
```

The conflict is not a clean add: `8881603c` appends two tests after two *guard* tests
(`test_evidence_linked_refuses_empty_endpoints_without_enqueueing`,
`test_context_available_refuses_empty_packet_id_without_enqueueing`) that live only in
prerequisite `cc6d1d86` and are **absent from `origin/main`**
(`git diff --stat 8881603c^ HEAD -- tests/test_auto_ingest_client_contract.py` = 15
deletions). Replaying the six commits therefore requires the uncounted prerequisite
commits as well, and the first of six already conflicts. Five more commits touch the same
source/test files. This is non-trivial; per instructions it was **not** hand-merged.
The worktree was returned to a clean state via `git cherry-pick --abort`.

## 3. Reconciliation plan — exact replay commands

Prerequisites (must be replayed first, in order, for the six commits to be coherent):

```bash
git cherry-pick bca4a16b   # feat: read-only private-path fleet readiness probe
git cherry-pick 05ccee7a   # test: private-only dual-path preflight / deny unsafe admission
git cherry-pick cc6d1d86   # auto-ingest: refuse events with no resolvable target link (+ guard tests)
```

The six r10 commits, each with its own exact replay command, in order:

| # | Commit | Intent | Files | Exact replay command |
|---|--------|--------|-------|----------------------|
| 1 | `8881603c` | Emit stripped identifiers in emitted links and `node_id`/payload (the r9 change, superseded). Regression tests for padded node/evidence/context IDs. | `src/assistx/auto_ingest_client.py`, `tests/test_auto_ingest_client_contract.py` | `git cherry-pick 8881603c` |
| 2 | `b502c264` | Mint a contract UUID when `correlation_id` is blank/malformed; old `or uuid4()` let bad values through to a 422/dead-letter. Regression tests for both notify paths. | `src/assistx/auto_ingest_client.py`, `tests/test_auto_ingest_client_contract.py` | `git cherry-pick b502c264` |
| 3 | `ee203c1e` | Emit a sink-supported `schema_version` (`2026-06-08.v1` / `1.0`) instead of `2026-08.v1`, which every event rejected with 400. Regression test asserts body passes `validate_event_envelope()`. | `src/assistx/auto_ingest_client.py`, `tests/test_auto_ingest_client_contract.py` | `git cherry-pick ee203c1e` |
| 4 | `3182bf0a` | Make `dry_run` preview side-effect free: no writes by `orchestrator`/`jobs`/`pipeline_execute` during preview (r13). Adds the no-write guarantee suite. | `src/assistx/agents/orchestrator.py`, `src/assistx/jobs.py`, `src/assistx/pipeline_execute.py`, `tests/test_dry_run_no_write_guarantee_r12.py` | `git cherry-pick 3182bf0a` |
| 5 | `8dcc9d7c` | Retire stale strict xfail for dry-run task status; expect `FAILED` on failed acceptance (r17). | `tests/test_dry_run_no_write_guarantee_r12.py` | `git cherry-pick 8dcc9d7c` |
| 6 | `af57f003` | Retire stale xfail docstring; point module doc at the landed no-write invariant (r18). | `tests/test_dry_run_no_write_guarantee_r12.py` | `git cherry-pick af57f003` |

Full copy-paste replay onto a branch based on `origin/main`:

```bash
git switch -c auto-assist-r10-replay-20261128 origin/main
git cherry-pick bca4a16b 05ccee7a cc6d1d86 \
                8881603c b502c264 ee203c1e 3182bf0a 8dcc9d7c af57f003
# Expect conflicts where main diverged over the intervening 69 commits —
# resolve each explicitly, then `git cherry-pick --continue`.
# Do NOT hand-merge under the current HOLD; defer to an unguarded integration window.
```

Alternative (preferred, zero conflict): continue from the integration tip as in §1 rather
than replaying at all.

### Post-replay verification (trivial checks only, to run when guard clears)

```
git diff --stat 8881603c HEAD        # expect empty for a faithful tree replay
python -m py_compile src/assistx/auto_ingest_client.py \
    src/assistx/agents/orchestrator.py src/assistx/jobs.py src/assistx/pipeline_execute.py \
    tests/test_auto_ingest_client_contract.py tests/test_dry_run_no_write_guarantee_r12.py
```

Full targeted test suite is explicitly out of scope under `FLEET_LAUNCH_HOLD`.

## 4. Scope and safety

* Canonical checkout `home_scott_git_auto-assist` was only read; it remains clean on
  `ed38efb7` and was not modified.
* All writes confined to the fresh worktree `/home/scott/worktrees/impl-autoassist-20261128`
  and the SSD scratch summary file. No pushes, merges, gate changes, or heavy jobs.
