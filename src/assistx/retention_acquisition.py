"""Read-only bounded append acquisition for the existing retention collector.

The caller supplies a previously audited accepted prefix and expected file
identity. This does not authorize collection, publish evidence or advance a cursor.
"""
import hashlib
import os
import stat

CAP = 131072
MAX_LINES = 64


def capture(path, expected_identity, accepted_prefix):
    """Return complete source prefix and metadata; refuse identity/prefix drift.

    A trailing incomplete record is withheld. Entire source remains bounded;
    rotation and windows beyond the cap require a separately qualified protocol.
    Expected identity is local device/inode, not authenticated producer identity.
    """
    if not isinstance(accepted_prefix, bytes) or (accepted_prefix and not accepted_prefix.endswith(b"\n")):
        raise ValueError("accepted prefix must end at a complete line")
    if len(accepted_prefix) > CAP or accepted_prefix.count(b"\n") > MAX_LINES:
        raise ValueError("accepted prefix exceeds cap")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        a = os.fstat(source.fileno())
        if not stat.S_ISREG(a.st_mode) or (a.st_dev, a.st_ino) != expected_identity:
            raise ValueError("source identity mismatch")
        if a.st_size > CAP:
            raise ValueError("source byte cap")
        raw = source.read(CAP + 1)
        b = os.fstat(source.fileno())
    fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
    if any(getattr(a, k) != getattr(b, k) for k in fields) or len(raw) != a.st_size:
        raise ValueError("source changed during acquisition")
    # Check that the pathname still refers to the captured regular file.
    current = os.stat(path, follow_symlinks=False)
    if any(getattr(b, k) != getattr(current, k) for k in fields) or not stat.S_ISREG(current.st_mode):
        raise ValueError("source replaced or changed after acquisition")
    if len(raw) > CAP or not raw.startswith(accepted_prefix):
        raise ValueError("source cap or accepted prefix mismatch")
    end = raw.rfind(b"\n") + 1
    complete = raw[:end]
    if complete.count(b"\n") > MAX_LINES:
        raise ValueError("source line cap")
    return complete, {
        "snapshot_sha256": hashlib.sha256(complete).hexdigest(),
        "accepted_bytes": len(accepted_prefix),
        "complete_bytes": len(complete),
        "new_complete_lines": complete[len(accepted_prefix):].count(b"\n"),
        "withheld_bytes": len(raw) - end,
        "execution_authorized": False,
        "completeness_verified": False,
    }
