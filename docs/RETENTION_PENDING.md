# SDK-016D.4C — read-only accepted-prefix evidence audit

The opt-in script retention_pending.py consumes an independently retained current
head and bounded snapshot pin. Reconstruct only the prefix ending at the claimed
head, verify every exact custody object and native historical source read, and
bracket reads with the same current-head check. Derive pending and reported
outcome states from the accepted prefix, not future records or economic success.
No graph mutation, extra database or competing cursor. Requires a quiescent
cooperating writer, trusted external pins, original snapshot custody, and the
existing 64-line/128KiB planner limits. Head bracketing is not a transactional
snapshot or protection against concurrent replacement. No authentication, global
completeness, actual source rotation, trained-model economics or live deployment.
The fixture tests every intermediate head, reversed delayed outcomes, missing or
changed custody, shorter/stale journals and disposable historical graph corruption.
