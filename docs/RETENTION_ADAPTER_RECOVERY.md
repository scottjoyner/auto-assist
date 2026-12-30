# SDK-016D.4B — native AssistX adapter boundary recovery

The executed harness tests the existing retention_snapshot and retention_collector
modules unchanged against native SensorGraft cc9a4124170860d18c78a464a64fa11322395a06.
Each child runs the actual adapter; instrumentation exists only in the private test.
Controlled exit 70 at custody completion (before first native call), after
decision evidence, after late outcome evidence, and after cursor publication
(before the caller receives a result). Independent retained claims distinguish
the old and new expected heads. Recover using the exact prior planned step,
verify successor head, retry without mutation, complete the seven-line source,
compare byte-identical journals with uninterrupted baseline, and refuse a
copied shorter journal relative to a known successor commitment.

Scope: completed native subprocess boundaries; no mid-frame write interruption,
physical power loss, independently operated pin authority, concurrent writer,
live collector, or trained-model economics. No runtime product changes.
Use an isolated fixture and pinned binary. Follow-on work must establish actual
source acquisition identity, bounded rolling source continuity and historical
audit, pending observations at an accepted head, durable authorized intent,
and explicit operational integration. Do not infer authentication from digests.
