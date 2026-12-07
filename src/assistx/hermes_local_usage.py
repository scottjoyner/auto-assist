"""Read-only Hermes cumulative accounting snapshots, not per-request receipts."""
from __future__ import annotations
import hashlib
import json
import re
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


def validate_snapshot(row):
    """Validate detached cumulative evidence; hashes do not prove physical execution."""
    fields = {"schema", "host", "model", "provider", "endpoint", "counters",
              "total_tokens", "first_seen", "last_seen", "status", "cumulative",
              "per_request_verified", "production_admission", "add_to_receipt_totals",
              "snapshot_id", "observed_at"}
    if not isinstance(row, dict) or set(row) != fields:
        raise ValueError("invalid snapshot fields")
    payload = {k: v for k, v in row.items() if k not in ("snapshot_id", "observed_at")}
    if row["schema"] != SCHEMA or row["snapshot_id"] != _digest(payload):
        raise ValueError("snapshot integrity mismatch")
    if row["cumulative"] is not True or any(row[k] is not False for k in
            ("per_request_verified", "production_admission", "add_to_receipt_totals")):
        raise ValueError("invalid snapshot authority")
    for k in ("host", "model"):
        if not isinstance(row[k], str) or not 0 < len(row[k]) <= 512 or any(ord(c)<32 for c in row[k]):
            raise ValueError("invalid snapshot identity")
    match = re.fullmatch(r"loopback:([1-9][0-9]{0,4})", row["endpoint"]) if isinstance(row["endpoint"], str) else None
    if row["provider"] != "lmstudio" or not match or int(match[1]) > 65535:
        raise ValueError("invalid snapshot route")
    c = row["counters"]
    if not isinstance(c, dict) or set(c) != set(COUNTERS) or any(type(v) is not int or v < 0 for v in c.values()):
        raise ValueError("invalid snapshot counters")
    if type(row["total_tokens"]) is not int or row["total_tokens"] != c["input_tokens"] + c["output_tokens"]:
        raise ValueError("invalid snapshot total")
    try:
        observed = datetime.fromisoformat(row["observed_at"])
        if observed.tzinfo is None:
            raise ValueError("timezone required")
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid observation time") from exc
    if row["status"] == "recorded":
        first, last = row["first_seen"], row["last_seen"]
        if not all(type(x) in (int, float) and 0 <= x < 2**53 for x in (first, last)) or first > last or c["usage_rows"] == 0:
            raise ValueError("invalid recorded usage interval")
    elif row["status"] == "no_matching_usage":
        if row["first_seen"] is not None or row["last_seen"] is not None or any(c.values()):
            raise ValueError("invalid empty usage")
    else:
        raise ValueError("invalid snapshot status")
    return observed


def summarize_latest_snapshots(snapshots):
    """One latest observation per identity. Never sum overlapping cumulative samples."""
    latest = {}
    for row in snapshots:
        at = validate_snapshot(row)
        key = tuple(row[k] for k in ("host", "model", "provider", "endpoint"))
        prior = latest.get(key)
        if prior and at == prior[0] and row["snapshot_id"] != prior[1]["snapshot_id"]:
            raise ValueError("conflicting simultaneous snapshots")
        if not prior or at > prior[0]:
            latest[key] = (at, row)
    return {"schema": "assistx.hermes-local-usage-summary.v1",
            "series": [latest[k][1] for k in sorted(latest)],
            "historical_only": True, "production_admission": False,
            "per_request_verified": False, "add_to_receipt_totals": False}


def compare_snapshots(previous, current):
    """No sum of cumulative snapshots. A reset is not negative utilization."""
    old, new = validate_snapshot(previous), validate_snapshot(current)
    identity = ("host", "model", "provider", "endpoint")
    if any(previous[k] != current[k] for k in identity):
        raise ValueError("different usage series")
    if new < old:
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
