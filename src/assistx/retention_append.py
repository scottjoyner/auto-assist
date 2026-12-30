"""One explicitly authorized bounded append step over the existing collector."""
import argparse
import json
from pathlib import Path
from retention_acquisition import capture
from retention_collector import CAP, custody, digest, is_pin, require
from retention_pending import audit, object_bytes
from retention_snapshot import apply, plan


def advance(binary, journal, source, root, identity, scope, expected_snapshot,
            previous_snapshot=None, previous_head=None):
    """Acquire a complete prefix and publish at most one next accepted line.

    Previous head and expected newly acquired snapshot are externally supplied.
    No local mutable cursor; caller must retain returned commitments. One
    cooperating writer, no rotation or unbounded acquisition.
    """
    root = Path(root)
    require(is_pin(expected_snapshot), "expected snapshot pin required")
    require((previous_snapshot is None) == (previous_head is None), "previous anchor pair required")
    accepted, index = b"", 0
    if previous_head is not None:
        view = audit(binary, journal, root, previous_snapshot, *scope, previous_head)
        _, old = object_bytes(root, previous_snapshot, CAP)
        accepted = old[:view["accepted_bytes"]]
        index = view["accepted_spans"]
    raw, acquired = capture(source, identity, accepted)
    require(acquired["snapshot_sha256"] == expected_snapshot, "new snapshot not authorized")
    if len(raw) == len(accepted):
        return dict(status="NO_NEW_COMPLETE_LINE", acquisition=acquired,
                    accepted_head=previous_head, accepted_snapshot=previous_snapshot,
                    execution_authorized=False)
    steps, _ = plan(raw, *scope)
    require(index < len(steps), "no next step")
    require((digest(steps[index-1][0]) if index else None) == previous_head, "prefix claim mismatch")
    snapshot = custody(root, raw)
    result = apply(binary, journal, snapshot, root, expected_snapshot, *scope, index, previous_head)
    receipt = result["receipt"]
    view = audit(binary, journal, root, expected_snapshot, *scope, receipt["stream_head_sha256"])
    return dict(status="ADVANCED", acquisition=acquired, accepted_head=receipt["stream_head_sha256"],
                accepted_snapshot=expected_snapshot, view=view, execution_authorized=False)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("binary", "journal", "source", "custody", "collector", "stream", "incarnation", "expected-snapshot"):
        p.add_argument("--"+k, required=True)
    p.add_argument("--device", type=int, required=True)
    p.add_argument("--inode", type=int, required=True)
    p.add_argument("--previous-snapshot")
    p.add_argument("--previous-head")
    a = p.parse_args()
    print(json.dumps(advance(a.binary, a.journal, a.source, a.custody, (a.device,a.inode),
          (a.collector,a.stream,a.incarnation), a.expected_snapshot, a.previous_snapshot,a.previous_head),sort_keys=True))


if __name__ == "__main__":
    main()
