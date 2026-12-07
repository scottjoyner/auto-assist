"""Read-only Hermes cumulative accounting snapshots, not per-request receipts."""
from __future__ import annotations
import hashlib
import json
import sqlite3
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import urlsplit

COUNTERS = ("usage_rows", "api_calls", "input_tokens", "output_tokens", "reasoning_tokens")
SCHEMA = "assistx.hermes-local-usage-snapshot.v1"


def _digest(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def read_local_usage(db: Path, *, host: str, model: str, port: int = 1234):
    """Select only exact model/provider/loopback route; never expose session content."""
    if not host or not model or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("invalid endpoint identity")
    with sqlite3.connect(Path(db).resolve().as_uri()+"?mode=ro", uri=True, timeout=2) as c:
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")
        rows = c.execute(
            "SELECT billing_base_url, count(*), sum(api_call_count), sum(input_tokens), "
            "sum(output_tokens), sum(reasoning_tokens), min(first_seen), max(last_seen) "
            ", sum(CASE WHEN typeof(api_call_count)!='integer' OR api_call_count<0 "
            "OR typeof(input_tokens)!='integer' OR input_tokens<0 "
            "OR typeof(output_tokens)!='integer' OR output_tokens<0 "
            "OR typeof(reasoning_tokens)!='integer' OR reasoning_tokens<0 "
            "OR typeof(first_seen) NOT IN ('real','integer') OR first_seen<0 "
            "OR typeof(last_seen) NOT IN ('real','integer') OR last_seen<first_seen "
            "OR first_seen>=9007199254740992 OR last_seen>=9007199254740992 "
            "THEN 1 ELSE 0 END) "
            "FROM session_model_usage WHERE model=? AND billing_provider='lmstudio' "
            "GROUP BY billing_base_url", (model,)).fetchall()
    counters = dict.fromkeys(COUNTERS, 0)
    first, last = [], []
    for url, *values in rows:
        try:
            parsed = urlsplit(url or "")
            local = (parsed.scheme in ("http", "https") and parsed.hostname in
                     ("127.0.0.1", "::1", "localhost") and parsed.port == port
                     and parsed.username is None and parsed.password is None
                     and not parsed.query and not parsed.fragment)
        except ValueError:
            local = False
        if not local:
            continue
        if values[7] != 0:
            raise ValueError("missing or invalid Hermes counter or timestamp")
        for key, value in zip(COUNTERS, values[:5]):
            if type(value) is not int or value < 0:
                raise ValueError("missing or invalid Hermes counter")
            counters[key] += value
        if not all(type(x) in (int, float) and 0 <= x < 2**53 for x in values[5:7]):
            raise ValueError("invalid usage time range")
        if values[5] > values[6]:
            raise ValueError("reversed usage time range")
        first.append(values[5]); last.append(values[6])
    payload = dict(schema=SCHEMA, host=host, model=model, provider="lmstudio",
                   endpoint=f"loopback:{port}", counters=counters,
                   total_tokens=counters["input_tokens"]+counters["output_tokens"],
                   first_seen=min(first) if first else None, last_seen=max(last) if last else None,
                   status="recorded" if first else "no_matching_usage",
                   cumulative=True, per_request_verified=False, production_admission=False,
                   add_to_receipt_totals=False)
    return {**payload, "snapshot_id": _digest(payload),
            "observed_at": datetime.now(timezone.utc).isoformat()}


def compare_snapshots(previous, current):
    """No sum of cumulative snapshots. A reset is not negative utilization."""
    for row in (previous, current):
        payload = {k: v for k, v in row.items() if k not in ("snapshot_id", "observed_at")}
        if row.get("schema") != SCHEMA or row.get("snapshot_id") != _digest(payload):
            raise ValueError("snapshot integrity mismatch")
        if any(row.get(k) is not False for k in ("per_request_verified", "production_admission", "add_to_receipt_totals")):
            raise ValueError("invalid snapshot authority")
    identity = ("host", "model", "provider", "endpoint")
    if any(previous[k] != current[k] for k in identity):
        raise ValueError("different usage series")
    old = datetime.fromisoformat(previous["observed_at"])
    new = datetime.fromisoformat(current["observed_at"])
    if old.tzinfo is None or new.tzinfo is None or new < old:
        raise ValueError("invalid snapshot order")
    if previous["status"] != "recorded" or current["status"] != "recorded":
        return {"status": "insufficient_evidence", "delta": None}
    if previous["first_seen"] != current["first_seen"] or current["last_seen"] < previous["last_seen"]:
        return {"status": "series_changed", "delta": None}
    delta = {k: current["counters"][k]-previous["counters"][k] for k in COUNTERS}
    if any(v < 0 for v in delta.values()):
        return {"status": "counter_reset_or_pruned", "delta": None}
    return {"status": "observed_counter_change", "delta": delta,
            "total_tokens": delta["input_tokens"]+delta["output_tokens"],
            "per_request_verified": False, "add_to_receipt_totals": False}
