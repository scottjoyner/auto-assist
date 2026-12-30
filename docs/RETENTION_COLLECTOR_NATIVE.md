# SDK-016D.3C: file-fed native collector candidate

Canonical AssistX repository is scottjoyner/auto-assist. The opt-in module
src/assistx/retention_collector.py invokes existing SensorGraft native journal
commands; no parallel database, service registration or scheduling. Run via
python src/assistx/retention_collector.py --help. Direct script invocation avoids
AssistX package initialization and runtime safety-boundary installation; the
fixture runs a fresh Python CLI process for every step and retry.
Each step consumes one complete physical line at externally supplied byte
offsets, validates pinned source, claim and optional late binding, stores
immutable copies in a private existing custody directory, verifies external
predecessor head or exact already-current successor, publishes native evidence,
then advances and reads the native source cursor. Ordinary lines are preserved
as bytes; unknown STRATA_RETENTION markers refuse. This handles arbitrary
interleaving of complete ordinary/decision/late-outcome lines by single-line
framing, not arbitrary record syntax or automatic claim generation. No source
bytes rewritten. External caller must supply trusted claim pins and decision
bindings; no authentication or independent source identity proof. Existing
journal must be explicitly initialized. Genesis conflicting with existing scope
may publish valid evidence before cursor refusal; no cross-command atomicity.
No automatic rollover, durable authorized intent service, pending index,
historical custody audit, multi-writer guarantee, or live collector deployment.
Run fixture harness against exact qualified SDK-016D.3B binary; no live inference.
