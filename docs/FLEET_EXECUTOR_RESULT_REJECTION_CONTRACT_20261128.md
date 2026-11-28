# Fleet executor result-rejection contract — source readback (2026-11-28)

## Scope

Research/static-only note. Records the *actual* fail-closed behaviour of the
result-validation predicate `FleetExecutor._result_from_router()` in
`src/assistx/fleet_executor.py` as it stands at base commit `efde712`
("reject empty, malformed, truncated and filtered model results"). No production
code was changed. Companion to `FLEET_EXECUTOR_CLAIM_LOSS_CAPACITY_20261103.md`.

## FACT — decision order and outcomes (read from source)

`_result_from_router(response)` coerces `status_code = int(response.get("status_code") or 0)`
and wraps a non-dict `body` as `{"response": body}`. It then applies these
guards in strict order; the **first** match returns:

1. `status_code != 200` -> `FAILED`, `error = body`. No content parsing.
2. `finish_reason` is present and **not** a `str` (e.g. `[]`, `{}`, `7`) ->
   `FAILED`, `error = "invalid_model_finish_reason"`.
3. `finish_reason` in `{"length", "content_filter", "tool_calls"}` -> `FAILED`,
   `error = "incomplete_or_filtered_model_generation"`, echoing only
   `finish_reason`. The untrusted/partial body is deliberately **not** persisted
   (no `content`, no `router_response`).
4. `content` is not a `str`, or is blank/whitespace-only -> `FAILED`,
   `error = "empty_or_invalid_model_generation"`. Lists, dicts and numbers are
   never stringified into "productive" text; no `router_response` is persisted.
5. Otherwise -> `DONE` with `content`, `model` and `usage` (the latter defaulting
   to `{}`). This path emits **no** `claim_id` and performs no independent task
   acceptance.

Derived facts worth stating explicitly:

- `choices` must be a non-empty `list` whose first element is a `dict`, and
  `message` must be a `dict`, or `content` resolves to `None` and guard 4 fails.
  Missing/empty/malformed `choices` therefore reject as
  `empty_or_invalid_model_generation`, not as an exception.
- `finish_reason is None` is tolerated (treated like a normal `stop`); only
  explicitly incomplete/filtered reasons in guard 3 reject.
- A `DONE` result is a statement about response *shape*, not proof that a Task
  was accepted by the authoritative owner.

## FACT — verification evidence already in the tree

`tests/test_safe_fleet_executor.py` (added in `efde712`) injects plain in-memory
`response` dicts directly into `_result_from_router` — no model call, no network,
no Neo4j, no service. Coverage of the four required sample classes:

- empty / non-text: `content` in `[None, '', '   ', [], ['...'], {'text': ...}, 123]`
  with `finish_reason='stop'` -> `empty_or_invalid_model_generation`;
- truncated / filtered: `finish_reason` in `[length, content_filter, tool_calls]`
  with otherwise valid text -> `incomplete_or_filtered_model_generation`;
- malformed: `finish_reason` in `[[], {}, 7]` -> `invalid_model_finish_reason`;
- positive control: valid nonblank `stop` text with `usage` -> `DONE`, no `claim_id`.

Static checks run for this note: `git diff --check`, read-back, and
`python -m py_compile` of the source module. Per the slice guard, **no tests,
builds or services were executed** here; the tests above are cited as existing
source evidence, not as freshly observed passes.

## NO_DATA

- No live router/HTTP response was produced, no model was invoked, and no Task
  was claimed for this note. Observations are source reads plus static checks.
- No production acceptance/rejection counts, shadow-mode rates, or incident
  telemetry were available in this worktree: **NO_DATA**. Nothing here claims
  the guard has observed real traffic.
- No authoritative Task receipt or claim-token data backs a `DONE` result:
  **NO_DATA**; claim ownership/revocation remains the open P0 hold described in
  the companion document.
- No new test was added by this change (the hermetic coverage already exists);
  this note is documentation only.
