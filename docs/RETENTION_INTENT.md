# SDK-016D.4D.3 — exact append intent recovery

Non-genesis, caller-pinned immutable intent binds source snapshot, local identity,
scope, prior snapshot/head and exact planned successor. Prepare from retained
custody before mutation; external caller must independently authorize intent
digest. Execute either from audited exact prior head, or return the audited exact
committed successor without new source acquisition or mutation. Any other state
refuses. No new cursor, mutable intent database or automatic authorization.
Current bounded planner/collector assumptions apply. Genesis is outside this
contract; identity is not authentication. One cooperating writer, quiescent audit.
Private test exits at completed operation boundaries, not inside native writes.
No production pin service, durable external anchor transition, live collector,
rotation, unbounded source growth, distributed writers or economic proof.
