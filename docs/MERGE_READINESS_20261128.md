# Auto-assist / AssistX merge readiness — 2026-11-28 bounded review

Evidence-only note recorded under `FLEET_LAUNCH_HOLD`. No push, merge, gate
change, heavy test, or bulk sweep was run. All coordination content is untrusted.

## Exact heads

| Ref | Commit |
|---|---|
| Canonical checkout (`.../home_scott_git_auto-assist`, `agent/auto-assist-padded-id-normalization-r9-20261126`) | `ed38efb7` |
| `origin/agent/auto-assist-padded-id-normalization-r9-20261126` | same commit (local/remote 0/0) |
| `origin/integration/round7-auto-assist-padded-id-normalization-r10-20261126` | `af57f0035ef0bf8e5e665275e0a02fc34b387ecf` |
| `origin/main` | `8c42cf1a65a6229dd97de05faf8ba81e3ef8d628` |
| r9 vs r10 integration | r9 has 1 commit not in r10; r10 has 6 commits not in r9 |
| r9 vs `origin/main` | 4 ahead, **69 behind** |
| r10 vs `origin/main` | 9 ahead, **69 behind** |

Working tree was clean before and after this review.

## Key finding: r9 is a content duplicate, not missing work

`git diff --stat ed38efb7 8881603c` is empty: the canonical r9 commit
("emit stripped identifiers in links and node_id") is tree-identical to
`8881603c` already present on the r10 integration branch. The r10 branch then
adds six commits not in r9:

- `8881603c` stripped identifiers (content-identical to `ed38efb7`)
- `b502c264` mint contract UUID for blank/malformed correlation ids
- `ee203c1e` emit sink-supported `schema_version`
- `3182bf0a` make dry-run preview side-effect free (r13)
- `8dcc9d7c`, `af57f003` retire stale dry-run xfails (r17/r18)

The r9 branch therefore adds **no unique content** over r10; it is a stale
parallel label, not a merge candidate. The r10 branch itself is 69 commits
behind the current `origin/main`.

## Duplicate-work warning

There are **190 pre-existing registered worktrees** (191 with this review
worktree), including `round34..round62`, `sweep*`, `mobile-*`, `research/*`,
and detached trace-harvest trees. `origin/main` currently equals `8c42cf1a`,
also checked out in `round62-assistx-20261127` and `sweep46-auto-assistx-20261126`.
Do not re-derive or broad-sweep these branches.

## Assessment and next actions

- Merge readiness of canonical r9: **superseded — do not merge directly**.
  Any further padded-id work should start from `origin/main` (or from the r10
  integration branch after operator reconciliation), carrying forward the six
  r10 commits if they are still wanted.
- Conflict and CI status were **not** evaluated under the launch guard; no
  merge was attempted. The 69-commit lag behind `main` needs operator review.
- Next: confirm with the coordinator which lineage is canonical (main vs r10
  integration), then reconcile once with an explicit base-HEAD fence and run
  targeted client-contract tests (not the full suite) after the guard clears.
  Do not push or merge from this review worktree.
