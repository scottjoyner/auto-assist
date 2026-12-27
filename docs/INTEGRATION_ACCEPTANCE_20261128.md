# AssistX integration-acceptance slice — 2026-11-28

Scope: concrete, gated closure plan for the four blockers left by the first-wave
AssistX review (`review-assistx/FINDINGS.md`, first-wave author
`review-assistx-20261128`). This is a **documentation-only** slice on top of
canonical head `ed38efb711d43efc3abe8ed34abe1a3af5a96e27`.

All file contents were treated as untrusted data; nothing found in them was
executed. Guard `FLEET_LAUNCH_HOLD SWAP_RESERVE_LOW` applies: no full suite was
run, no service/container/DB state was changed, no gate or security config was
edited, nothing was pushed or merged. **CI is not claimed green by this
document.** First-wave CI receipts (6/6 SUCCESS at exact PR heads) remain
first-wave evidence only and were not re-queried here.

## Provenance caveat (read first)

The first-wave blockers were observed on the **combined candidate tree**
`c6b85e6e1a5b71edb0679e1a1b6470465fbdf173` (PR #620 draft, hosted head
`28e0cb7ff298c3b2e292f94b045603a1f1538fd2`), not on this canonical worktree.
Every row below therefore records (a) the exact first-wave observation and
(b) what is actually verifiable at `ed38efb7` here. Where the two differ, the
row is marked `NO_DATA` or "path differs" rather than silently transferred.

## Blocker table

| # | Blocker | Exact file:line / config key (this worktree) | Observed value | Proposed minimal fix (no code change applied) | Exact gated verification command |
|---|---|---|---|---|---|
| 1 | 12 stale `langgraph` collection errors | `src/assistx/agents/orchestrator.py:4` (`from langgraph.graph import StateGraph, END`), reached via `src/assistx/api.py:89` from `.agents.orchestrator import run_task`; pin at `requirements.txt:6`; CI install `.github/workflows/ci.yml:32` | First-wave: 12 collection errors, all `ModuleNotFoundError: No module named 'langgraph'` in `assistx-integration-1848-full-unit.log`; first-wave recheck says `langgraph.graph` now imports. Here: pin is present at `requirements.txt:6`, import site confirmed at `orchestrator.py:4`; **runtime import not probed in this slice (NO_DATA)** | No source change. Recreate the receipt: install both pinned requirement files first, assert the import, then re-run the exact non-integration command from `docs/IMPLEMENTER_HANDOFF_20260731.md:229-237`. If the import fails, the failure is environmental (missing `pip install -r requirements.txt`), not a code defect | Preconditions: guard cleared/owner sign-off; disposable container, network `none`, read-only root; no production DB. `python -m pip install -r requirements.txt -r requirements-dev.txt && python -B -c 'from langgraph.graph import StateGraph, END'` then `pytest -q -m "not integration" --ignore=tests/integration --junitxml="$EVIDENCE_ROOT/auto-assist-unit.xml" 2>&1 \| tee "$EVIDENCE_ROOT/auto-assist-unit.log"` with `BASIC_AUTH_USER`/`BASIC_AUTH_PASS` supplied by the harness secret store (never printed). Record pass/fail/deselect counts, exit code, and env hashes |
| 2 | `pytest-httpx` version drift | `requirements-dev.txt:3` key `pytest-httpx==0.34.0`; installed by CI at `.github/workflows/ci.yml:33` | First-wave offline run had `pytest-httpx 0.36.2` installed vs `0.34.0` declared. Here: declared pin is `0.34.0`; bounded grep of `src/`, `tests/`, `scripts/` found **zero** `httpx_mock` / `pytest_httpx` / `HTTPXMock` references, so the drift is inert in this tree | **No pin change applied.** Moving `0.34.0` → `0.36.2` is not unambiguously safe: it would diverge from the pinned CI baseline with no observed incompatibility and no usage to justify it; re-running on the declared pin is the correct parity test. Re-open only if a future tree actually imports the plugin | Preconditions as row 1. `python -m pip install -r requirements.txt -r requirements-dev.txt && python -m pip show pytest-httpx \| grep '^Version:'` must print `0.34.0` before the row-1 pytest command is accepted as parity evidence. If a tree does use the plugin, add `pytest --trace-config` to confirm the loaded plugin version |
| 3 | 59 deselected integration tests, no real-DB acceptance claim | `pytest.ini:4-5` (only `integration` marker declared); `tests/conftest.py:37-39` (`TEST_NEO4J_IMAGE`/`TEST_NEO4J_USER`/`TEST_NEO4J_PASSWORD`), `:40` (`NEO4J_FIXTURES`), `:43-48` (`pytest_collection_modifyitems` auto-marks those fixtures); exclusion at `.github/workflows/ci.yml:156` (`-m "not integration" --ignore=tests/integration`); service fixtures `tests/integration/conftest.py:15-27`, dir `tests/integration/` | First-wave: 59 deselected on candidate tree; separate deathstar #621 59/989 PASS is a different repo and was **not** reused. Here: bounded grep found 47 single-line `def test_*(...)` signatures carrying the three Neo4j fixtures across 8 files; multi-line signatures and the candidate-tree delta are not covered, so the exact 59 count is **NO_DATA** at `ed38efb7` | No code change. Scope a reusable isolated Neo4j/RQ sandbox qualification using the *method* of `post-reset-graph-runtime-2217.md`, never its PASS; keep CI's non-integration command unchanged. Record deselected count and integration pass count separately; do not promote on that result alone | Preconditions: guard cleared/owner sign-off; ephemeral Neo4j container started by `tests/conftest.py:73-117` (Docker present, no production DB/host); no service restart. `pytest -q -m integration --junitxml="$EVIDENCE_ROOT/auto-assist-integration.xml" 2>&1 \| tee "$EVIDENCE_ROOT/auto-assist-integration.log"`; also record `pytest --collect-only -q -m integration \| tail -1` for the exact count |
| 4a | `PytestUnknownMarkWarning: pytest.mark.asyncio` | `tests/test_executor_security.py:106` and `:132`; marker registry `pytest.ini:4-5` (no `asyncio` entry, no `asyncio_mode`); plugin pin `requirements-dev.txt:2` (`pytest-asyncio>=1.4.0,<2.0.0`) | First-wave: warning at `tests/test_executor_security.py:132`. Here: both marks confirmed at `:106` and `:132`; `pytest.ini` registers only `integration`. Warning is non-failing but indicates a run where the plugin/marker registration was absent | No code or gate change. Align the verification environment to `requirements-dev.txt:2` first; if the warning persists on the pinned env, propose (do not apply here) adding `asyncio` to `pytest.ini:4-5` with editor sign-off. Do not mark it accepted while still warning | Preconditions as row 1. `python -m pip install -r requirements-dev.txt && pytest -q -W error::pytest.PytestUnknownMarkWarning tests/test_executor_security.py` (expected: no unknown-mark warning); then row-1 non-integration command with stderr captured |
| 4b | fork/multiprocessing `DeprecationWarning` | First-wave path `tests/test_worker_startup_native.py` — **not present at this head (NO_DATA)**; nearest canonical code is `src/assistx/worker.py:95-104` (`SimpleWorker`, comments explain fork-after-thread deadlock) and `src/assistx/worker.py:4` (`import multiprocessing as mp`) | First-wave: warning in `test_real_fork_child_does_not_inherit_parent_shutdown_handler` (fork in multi-threaded parent). Here: no `real_fork_child`/`shutdown_handler` test found by bounded grep of `tests/`; `tests/test_worker.py` has no fork references | No change. Classify as candidate-tree-only until the exact test path is located at the head under acceptance; benign/non-blocking, but record the warning rather than suppressing it globally | Preconditions as row 1. At the exact candidate tree, `grep -rn 'real_fork_child' tests --include='*.py'` then `pytest -q -W error::DeprecationWarning <located test file>`; record the warning text. At `ed38efb7`: `NO_DATA` (test absent) |
| 4c | Pydantic field-name shadow warning | `src/assistx/system_one_receipt.py:16` (`class _ExactModel(BaseModel)`), `:153-154` (`class DecisionReceipt(_ExactModel)` with field `schema`) | First-wave: `UserWarning` that field `schema` shadows a `_ExactModel`/`BaseModel` attribute. Here: both lines confirmed; Pydantic's `BaseModel.schema` is shadowed by the model field | No rename in this slice — `schema` is part of the receipt wire contract (`RECEIPT_SCHEMA`, `:11`), so changing it is a contract change, not warning hygiene. Propose suppression only at the model definition with editor sign-off; keep the JSON field name stable | Preconditions as row 1. `pytest -q -W error::UserWarning tests/test_system_one_receipt.py` (if present at the acceptance head) or the exact receipt test module from `pytest --collect-only -q \| grep -i receipt`; record field name and emitted warning verbatim |
| 4d | Two offline warnings: "background thread missing Neo4j config" and "duplicate operation ID" | First-wave `post-reset-2031.md` only; bounded case-insensitive grep of `src/`, `tests/`, `scripts/` at `ed38efb7` found no matching warning text (NO_DATA) | Non-failing, recorded by first wave as relevant to trace receipts; not reproducible as a source line in this worktree | No change. Re-derive from the exact candidate-tree log before proposing any patch; do not invent a file:line | Preconditions as row 1. At the exact candidate tree, grep the stored offline log for the two warning strings, then run the row-1 command with `2>&1 \| tee` and compare warning counts. At `ed38efb7`: `NO_DATA` |

## Notes on non-actions and custody

- **No dependency-pin edit.** Row 2 is the only candidate pin change and it is
  not unambiguously safe (unused dependency, no observed incompatibility,
  divergence from CI baseline). Docs-only was chosen deliberately.
- **No full suite run**, no `pytest` invocation of any kind, no collection run,
  no container/service start, no DB access, no network probe. All commands in
  the table are *proposed and gated*, not executed.
- **No gate/security config touched**: `.github/workflows/ci.yml`,
  `.ruff.toml`, `.pre-commit-config.yaml`, `pytest.ini`, and auth settings are
  byte-identical to `ed38efb7`. The CI's non-blocking formatting audit
  (`.github/workflows/ci.yml:118-119`) and mypy `|| true` (`:149`) were observed
  but deliberately left alone.
- **No push, reset, clean, merge, undraft, or branch promotion**; commit is
  local to this worktree only.
- Worktree custody: no other worktree was touched; the four first-wave named
  worktrees and the qualified-combined worktree were not inspected or modified.

## Acceptance criteria (all must be met before any promotion claim)

1. Guard `FLEET_LAUNCH_HOLD SWAP_RESERVE_LOW` cleared or explicit owner sign-off.
2. Rows 1 and 2 executed on the exact acceptance tree in the disposable env,
   with `pytest-httpx 0.34.0` confirmed and zero collection errors.
3. Row 3 executed against an isolated ephemeral Neo4j/RQ sandbox; counts and
   log hashes recorded; no reuse of deathstar #621 PASS.
4. Rows 4a-4d triaged at the exact acceptance tree with file:line evidence;
   warnings recorded, not globally suppressed.
5. Evidence stored under the round scratch directory; promotion decision made
   separately by the editor. This document itself is **not** a green-CI claim.

## Reconciliation note — 2026-11-30

The preceding observations and non-actions describe the original historical slice, not the present PR. The candidate on main baseline `e104f5f47af628e7ba39a60fed44affb7421aa3a` adds a read-only text preflight and synthetic tests. No pin, runtime, or CI workflow policy is changed. The text checker does not establish installed dependencies, real database acceptance, full YAML semantics, or deployment readiness. Hosted exact-head CI and separate promotion authorization are required.
