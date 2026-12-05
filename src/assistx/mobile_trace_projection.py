"""Read-only, bounded operator trace projection; no raw event payloads."""
from datetime import datetime, timezone
import re

_ID = re.compile(r"[A-Za-z0-9_.:/-]{1,128}")
_TYPE = re.compile(r"[a-z][a-z0-9_]{0,31}(?:\.[a-z][a-z0-9_]{0,31}){1,3}")


def valid_id(value):
    return isinstance(value, str) and _ID.fullmatch(value) is not None


def _integer(value):
    return value if type(value) is int and 0 <= value <= 10_000_000_000_000 else None


def project_index(raw, account_id):
    if not isinstance(raw, dict) or not isinstance(raw.get("traces"), list):
        raise ValueError("trace index unavailable")
    rows = []
    seen = set()
    for row in raw["traces"][:25]:
        if not isinstance(row, dict):
            continue
        cid = row.get("correlation_id")
        outcome = row.get("outcome")
        if not valid_id(cid) or cid in seen or outcome not in ("open", "completed", "failed"):
            continue
        seen.add(cid)
        rows.append({"correlation_id": cid, "outcome": outcome,
                     **{key: _integer(row.get(key)) for key in
                        ("events", "last_ts_ms", "duration_ms")}})
    return {"schema_version": 1, "source": "assistx_trace_index",
            "scope": "fleet_operator", "account_id": account_id,
            "observed_at": datetime.now(timezone.utc).isoformat(), "traces": rows}


def read_index(account_id):
    from .neo4j_client import Neo4jClient
    from .swarm_core import list_traces
    neo = Neo4jClient()
    try:
        return project_index(list_traces(neo, limit=25, offset=0), account_id)
    finally:
        neo.close()


def project_events(records):
    rows = []
    for record in records[:100]:
        if not isinstance(record, dict):
            continue
        ts = _integer(record.get("ts_ms"))
        kind = record.get("event_type")
        if ts is None or not isinstance(kind, str) or not _TYPE.fullmatch(kind):
            continue
        rows.append({"ts_ms": ts, "event_type": kind})
    return rows


def read_timeline(correlation_id, account_id):
    if not valid_id(correlation_id):
        raise ValueError("invalid trace identifier")
    from .neo4j_client import Neo4jClient
    neo = Neo4jClient()
    try:
        with neo._session() as session:
            records = [dict(row) for row in session.run(
                """MATCH (:TraceGroup {correlation_id:$cid})-[:HAS_EVENT]->(t:TraceEvent)
                RETURN t.ts_ms AS ts_ms, t.event_type AS event_type
                ORDER BY ts_ms ASC, event_type ASC LIMIT 101""", {"cid": correlation_id})]
    finally:
        neo.close()
    if not records:
        return None
    return {"schema_version": 1, "source": "assistx_trace_index",
            "scope": "fleet_operator", "account_id": account_id,
            "correlation_id": correlation_id, "truncated": len(records) > 100,
            "events": project_events(records)}
