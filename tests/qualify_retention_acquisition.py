"""Local filesystem qualification only; no native journal or service writes."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src/assistx"))
import retention_acquisition as acquisition


def identity(p):
    s = p.stat()
    return (s.st_dev, s.st_ino)


controls = []
positive = []
with tempfile.TemporaryDirectory() as tmp:
    d = Path(tmp)
    p = d / "source.log"
    p.write_bytes(b"")
    expected = identity(p)
    before = p.read_bytes()
    raw, receipt = acquisition.capture(p, expected, b"")
    assert raw == b"" and receipt["new_complete_lines"] == 0
    positive.append("empty")
    with p.open("ab") as f:
        f.write(b"first\npart")
    raw, receipt = acquisition.capture(p, expected, b"")
    assert raw == b"first\n" and receipt["withheld_bytes"] == 4
    positive.append("partial_withheld")
    with p.open("ab") as f:
        f.write(b"ial\nthird\n")
    raw2, receipt = acquisition.capture(p, expected, raw)
    assert raw2 == b"first\npartial\nthird\n" and receipt["new_complete_lines"] == 2
    assert receipt["snapshot_sha256"] == hashlib.sha256(raw2).hexdigest()
    positive.append("append_complete")
    assert acquisition.capture(p, expected, raw2)[1]["new_complete_lines"] == 0
    positive.append("no_change")
    def reject(name, path, ident, prefix):
        try:
            acquisition.capture(path, ident, prefix)
        except (ValueError, OSError):
            controls.append(name)
        else:
            raise AssertionError(name)
    reject("wrong_identity", p, (expected[0], expected[1]+1), raw2)
    reject("partial_accepted_prefix", p, expected, b"first")
    p.write_bytes(b"first\n")
    reject("truncated", p, expected, raw2)
    p.write_bytes(b"other\npartial\nthird\n")
    reject("rewritten_prefix", p, expected, raw2)
    p.rename(d / "rotated.log")
    p.write_bytes(raw2)
    reject("replaced_inode_same_bytes", p, expected, raw2)
    link = d / "link.log"
    link.symlink_to(p)
    reject("symlink", link, identity(p), raw2)
    fifo = d / "fifo"
    os.mkfifo(fifo)
    reject("nonregular", fifo, identity(fifo), b"")
    p.write_bytes(b"x\n"*65)
    reject("line_cap", p, identity(p), b"")
    p.write_bytes(b"x"*(acquisition.CAP+1))
    reject("byte_cap", p, identity(p), b"")
    # Simulate metadata drift during read by supplying a changed second fstat.
    p.write_bytes(b"one\n")
    ident=identity(p)
    actual = os.fstat
    calls=0
    def drift(fd):
        global calls
        calls += 1
        s=actual(fd)
        if calls==2:
            from types import SimpleNamespace
            return SimpleNamespace(st_dev=s.st_dev,st_ino=s.st_ino,st_size=s.st_size+1,
                                   st_mtime_ns=s.st_mtime_ns,st_ctime_ns=s.st_ctime_ns)
        return s
    with patch.object(acquisition.os,"fstat",drift):
        reject("simulated_mid_read_change", p, ident, b"")
print(json.dumps(dict(status="PASS", positive=positive, controls=controls,
                      native_execution=False, scope="local filesystem only"),sort_keys=True))
