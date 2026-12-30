# SDK-016D.4E.1 bounded continuation

Non-genesis rolling adapter extends the existing source-progress chain using
externally pinned head and exact authorized successor digest. Audits original
per-line custody and native historical source reads, reconstructs pending
decision bindings across the old full-snapshot limit, and rechecks accepted
live prefix in bounded reads before collecting one next complete line.
No separate cursor or database. Limits 128 accepted spans and 16 MiB of
accepted bytes; max line 128 KiB, existing native typed limits still apply.
Quiescent cooperating writer required; source identity is local inode/device.
Not an indefinite tailer, authenticated intent service or atomic snapshot.
Rotation is refused, not recovered. No lost-ack protocol for this adapter yet.
Audit scales with history and native chain scans; no optimization claim.
Fixture tests crossing both previous limits, prior decision correlation,
partial line withholding and refusals. No live deployment or economics.
