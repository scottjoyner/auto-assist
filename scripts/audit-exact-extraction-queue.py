#!/usr/bin/env python3
"""Read-only audit of the local exact-extraction queue; never dispatches work."""
import argparse
import collections
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat

MODEL = "deathstar-lfm3-omni-2b-q8-rx480"
FIELDS = {"id", "source_file", "source_revision", "source", "source_sha256", "question", "expected"}
COUNTS = ("prompt_tokens", "completion_tokens", "total_tokens")
STATES = {"accepted", "rejected", "queued", "running", "uncertain"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def unique(pairs):
    out = {}
    for k, v in pairs:
        require(k not in out, "duplicate JSON key")
        out[k] = v
    return out


def decode(raw):
    return json.loads(raw, object_pairs_hook=unique)


def read_regular(path, limit):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid()
                and 0 < st.st_size <= limit, "invalid file custody")
        raw = f.read(limit + 1)
    require(len(raw) <= limit, "file exceeds limit")
    return raw


def job_identity(j):
    require(isinstance(j, dict) and set(j) == FIELDS, "invalid job fields")
    require(all(isinstance(v, str) for v in j.values()), "invalid job value")
    require(re.fullmatch("[0-9a-f]{40}", j["source_revision"]) is not None,
            "invalid source revision")
    require(sha(j["source"].encode()) == j["source_sha256"], "source hash mismatch")
    require(sha(json.dumps({k: v for k, v in j.items() if k != "id"},
                           sort_keys=True).encode()) == j["id"], "job hash mismatch")
    return j["id"]


def terminal(j, r, raw, state):
    require(isinstance(r, dict) and r.get("job_id") == j["id"], "receipt identity")
    require(r.get("source_revision") == j["source_revision"]
            and r.get("source_sha256") == j["source_sha256"], "receipt source")
    wire = json.dumps({"model": MODEL, "messages": [{"role": "user",
        "content": j["question"] + " Return only the requested value. Source:\n" + j["source"]}],
        "max_tokens": 32, "temperature": 0, "stream": False,
        "chat_template_kwargs": {"enable_thinking": False}}).encode()
    require(sha(wire) == r.get("wire_sha256"), "wire hash mismatch")
    require(sha(raw) == r.get("response_sha256"), "response hash mismatch")
    d = decode(raw)
    require(isinstance(d, dict) and d.get("model") == MODEL
            and isinstance(d.get("id"), str) and bool(d["id"])
            and d["id"] == r.get("response_id"), "response identity")
    require(isinstance(d.get("choices"), list) and len(d["choices"]) == 1, "choices")
    choice = d["choices"][0]
    answer, finish = choice["message"]["content"], choice["finish_reason"]
    require(isinstance(answer, str) and finish in ("stop", "length"), "terminal response")
    require(answer.strip() == r.get("answer") and finish == r.get("finish"), "receipt answer")
    require(r.get("production_claim") is False, "unexpected production claim")
    passed = finish == "stop" and answer.strip() == j["expected"]
    require(r.get("passed") is passed and passed == (state == "accepted"), "state mismatch")
    u = d["usage"]
    require(all(type(u[k]) is int and u[k] >= 0 and type(r["usage"][k]) is int
                and u[k] == r["usage"][k] for k in COUNTS), "invalid token count")
    require(u["total_tokens"] == u["prompt_tokens"] + u["completion_tokens"], "token mismatch")
    before, after = r["before"], r["after"]
    require(before["pid"] == after["pid"]
            and type(before["swap_kib"]) is int and type(after["swap_kib"]) is int
            and before["swap_kib"] == after["swap_kib"] == 0, "recorded resource mismatch")
    peak = r["peak_mC"]
    require(type(peak) is int and 0 <= peak <= 70000
            and all(type(x["temperature_mC"]) is int and 0 <= x["temperature_mC"] <= peak
                    for x in (before, after)), "recorded thermal mismatch")
    return d["id"], {k: u[k] for k in COUNTS}, peak


def audit(root):
    root = Path(root).resolve(strict=True)
    with (root.parent / "queue.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        jobs = decode(read_regular(root / "jobs.json", 8 * 1024 * 1024))
        require(isinstance(jobs, list) and 0 < len(jobs) <= 4096, "invalid manifest")
        indexed = {job_identity(j): j for j in jobs}
        require(len(indexed) == len(jobs), "duplicate manifest identity")
        with sqlite3.connect((root / "queue.sqlite3").as_uri() + "?mode=ro",
                             uri=True, timeout=2) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            rows = db.execute("SELECT id,payload,state,receipt FROM jobs LIMIT 4097").fetchall()
        require(len(rows) == len(indexed) and {r[0] for r in rows} == set(indexed),
                "manifest/queue divergence")
        states, totals, ids = collections.Counter(), collections.Counter(), set()
        peak = None
        for jid, payload, state, receipt in rows:
            require(state in STATES and decode(payload) == indexed[jid], "queue mismatch")
            states[state] += 1
            if state == "queued":
                require(receipt is None, "queued job has receipt")
            if state not in ("accepted", "rejected"):
                continue
            raw = read_regular(root / (jid + ".response.json"), 262144)
            rid, usage, temp = terminal(indexed[jid], decode(receipt), raw, state)
            require(rid not in ids, "duplicate provider response")
            ids.add(rid)
            totals.update(usage)
            peak = temp if peak is None else max(peak, temp)
        return {"schema": "assistx.exact-extraction-audit.v1", "queue_counts": dict(states),
                "verified_terminal_responses": len(ids), "tokens": {k: totals[k] for k in COUNTS},
                "recorded_peak_mC": peak, "unresolved_attempts": states["running"] + states["uncertain"],
                "production_claims": 0, "production_admission": False,
                "historical_only": True, "graph_import_performed": False}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    a = p.parse_args()
    try:
        print(json.dumps(audit(a.root), sort_keys=True))
    except (ValueError, OSError, sqlite3.Error, KeyError, TypeError) as exc:
        p.exit(2, "audit failed: " + type(exc).__name__ + "\n")


if __name__ == "__main__":
    main()
