"""Opt-in bounded Strata receipt collection into the native SensorGraft journal.

Caller retains exact claims and independently trusted pins. No scheduling,
inference, service startup, or execution authority. One cooperating writer.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile

DP = b"STRATA_RETENTION_V1 "
OP = b"STRATA_RETENTION_OUTCOME_V1 "
CAP = 131072


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def is_pin(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def bounded(path, cap):
    with Path(path).open("rb") as f:
        require(stat.S_ISREG(os.fstat(f.fileno()).st_mode), "regular file required")
        raw = f.read(cap + 1)
    require(len(raw) <= cap, "input cap")
    return raw


def pinned(path, expected, cap):
    raw = bounded(path, cap)
    require(is_pin(expected) and digest(raw) == expected, "input digest mismatch")
    return raw


def parse_claim(raw):
    c = json.loads(raw)
    keys = {"schema", "collector_sha256", "stream_sha256", "incarnation_sha256",
            "start", "end", "source_sha256", "previous_sha256", "late_manifest_sha256"}
    require(isinstance(c, dict) and set(c) == keys and c["schema"] == "retention-source-progress.v1", "claim schema")
    require(all(is_pin(c[k]) for k in ("collector_sha256", "stream_sha256", "incarnation_sha256", "source_sha256")), "claim pins")
    require(type(c["start"]) is int and type(c["end"]) is int and 0 <= c["start"] < c["end"] <= 2**64-1
            and c["end"]-c["start"] <= CAP, "claim range")
    require((c["start"] == 0 and c["previous_sha256"] is None) or
            (c["start"] > 0 and is_pin(c["previous_sha256"])), "claim predecessor")
    require(c["late_manifest_sha256"] is None or is_pin(c["late_manifest_sha256"]), "late pin")
    return c


def read_range(source, c):
    with Path(source).open("rb") as f:
        a = os.fstat(f.fileno())
        require(stat.S_ISREG(a.st_mode) and c["end"] <= a.st_size, "source range unavailable")
        f.seek(c["start"])
        raw = f.read(c["end"]-c["start"])
        b = os.fstat(f.fileno())
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
    require(all(getattr(a, k) == getattr(b, k) for k in fields), "source changed during read")
    require(len(raw) == c["end"]-c["start"] and digest(raw) == c["source_sha256"], "source digest or range")
    # One complete physical line per step, preserving all bytes and order.
    require(raw.endswith(b"\n") and raw.count(b"\n") == 1, "complete single line required")
    return raw


def custody(root, raw):
    root = Path(root)
    require(root.is_dir() and not root.is_symlink(), "existing private custody directory required")
    target = root / digest(raw)
    if not target.exists():
        with tempfile.NamedTemporaryFile(dir=root, prefix="pending-", delete=False) as f:
            tmp = Path(f.name)
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.link(tmp, target)
        except FileExistsError:
            pass
        finally:
            tmp.unlink()
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    require(not target.is_symlink() and pinned(target, digest(raw), CAP) == raw, "custody readback")
    return target


def native(binary, journal, command, *args, probe=False):
    result = subprocess.run([str(binary), command, str(journal), *map(str, args)],
                            capture_output=True, text=True, timeout=20, check=False)
    if result.returncode != 0:
        if probe:
            return None
        raise RuntimeError("native command refused: " + command)
    value = json.loads(result.stdout)
    require(isinstance(value, dict) and value.get("execution_authorized") is False, "native receipt authority")
    return value


def collect_one(binary, journal, source, root, claim_path, claim_pin, manifest=None,
                previous_claim=None, previous_manifest=None):
    """Apply one externally pinned source step; no implicit head selection.

    Non-genesis steps require the external predecessor claim and its custody
    bytes. If the intended successor is already current, return exact replay.
    A native refusal never advances the cursor. Evidence and cursor frames
    are separate, so a failed step may leave valid pre-published evidence.
    """
    binary, journal = Path(binary).resolve(strict=True), Path(journal)
    require(journal.is_file() and not journal.is_symlink(), "existing private journal required")
    raw_claim = pinned(claim_path, claim_pin, 2048)
    c = parse_claim(raw_claim)
    raw = read_range(source, c)
    manifest_pin = c["late_manifest_sha256"]
    binding = None
    if raw.startswith(OP):
        require(manifest is not None and manifest_pin is not None, "late binding required")
        binding = pinned(manifest, manifest_pin, 32768)
        m = json.loads(binding)
        require(m.get("source_sha256") == c["source_sha256"] and m.get("incarnation_sha256") == c["incarnation_sha256"], "manifest scope")
    else:
        require(manifest is None and manifest_pin is None, "unexpected manifest")
        require(raw.startswith(DP) or not raw.startswith(b"STRATA_RETENTION"), "unknown protocol marker")
    # Keep immutable claim and binding bytes with the source. CLI only reads
    # these copies, not paths which might change after initial validation.
    obj = custody(root, raw)
    cp = custody(root, raw_claim)
    mp = custody(root, binding) if binding is not None else "-"
    args = (cp, claim_pin, obj, mp)
    existing = native(binary, journal, "journal-retention-read-source-head", *args, probe=True)
    if existing is not None:
        require(existing["stream_head_sha256"] == claim_pin and existing["next_offset"] == c["end"], "successor head mismatch")
        return existing
    if c["start"] != 0:
        require(previous_claim is not None, "external predecessor required")
        prev_raw = pinned(previous_claim, c["previous_sha256"], 2048)
        p = parse_claim(prev_raw)
        require(p["end"] == c["start"] and all(p[k] == c[k] for k in ("collector_sha256", "stream_sha256", "incarnation_sha256")), "predecessor scope or range")
        prev_obj = Path(root) / p["source_sha256"]
        pinned(prev_obj, p["source_sha256"], CAP)
        prev_cp = custody(root, prev_raw)
        prev_mp = "-"
        if p["late_manifest_sha256"] is not None:
            require(previous_manifest is not None, "predecessor binding required")
            prev_mp = custody(root, pinned(previous_manifest, p["late_manifest_sha256"], 32768))
        else:
            require(previous_manifest is None, "unexpected predecessor binding")
        native(binary, journal, "journal-retention-read-source-head", prev_cp, c["previous_sha256"], prev_obj, prev_mp)
    else:
        require(previous_claim is None and previous_manifest is None, "unexpected genesis predecessor")
    if raw.startswith(DP):
        native(binary, journal, "journal-retention-ingest-segment", c["incarnation_sha256"], obj, c["source_sha256"])
    elif raw.startswith(OP):
        native(binary, journal, "journal-retention-ingest-late-outcomes", mp, manifest_pin, obj)
    native(binary, journal, "journal-retention-ingest-source-progress", *args)
    return native(binary, journal, "journal-retention-read-source-head", *args)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("binary", "journal", "source", "custody", "claim", "claim-pin"):
        p.add_argument("--" + k, required=True)
    p.add_argument("--manifest")
    p.add_argument("--previous-claim")
    p.add_argument("--previous-manifest")
    a = p.parse_args()
    r = collect_one(a.binary, a.journal, a.source, a.custody, a.claim, a.claim_pin,
                    a.manifest, a.previous_claim, a.previous_manifest)
    print(json.dumps(r, sort_keys=True))


if __name__ == "__main__":
    main()
