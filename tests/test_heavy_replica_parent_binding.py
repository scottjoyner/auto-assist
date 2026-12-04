"""Real snapshot lineage, not merely root and cardinality continuity."""
import pytest

from assistx.heavy_task_queue import QueueUnavailable
from assistx.heavy_tombstone_witness import (
    build_successor_payload_from_verified_replica,
    publish_successor,
    verify_signed_receipt,
)
from test_heavy_tombstone_witness import (
    BINDING,
    KEY_EPOCH,
    NAMESPACE,
    _build_cold_generation,
    _build_replica_for_cold,
    setup,
)


@pytest.mark.parametrize("forked", [False, True])
def test_replica_parent_must_extend_signed_manifest(tmp_path, forked):
    old = b"\x16" + b"a" * 31
    extra = b"\x16" + b"b" * 31
    added = b"\x16" + b"c" * 31
    root = tmp_path / "original"
    first_conn, first, first_audit = _build_cold_generation(
        tmp_path, root, "original", [old]
    )
    _, pinned, witness, _, current = setup()
    first_replica = _build_replica_for_cold(tmp_path, first, "a" * 32)
    assert first_replica.previous_manifest_sha256 is None

    def proposal(current, audit, replica):
        return build_successor_payload_from_verified_replica(
            current,
            namespace=NAMESPACE,
            binding=BINDING,
            key_epoch=KEY_EPOCH,
            index_audit=audit,
            archive_cursor=10,
            archive_head_sha256="34" * 32,
            replica=replica,
        )

    publish_successor(
        witness, proposal(current, first_audit, first_replica),
        pinned_key=pinned,
    )
    fork_conn = None
    if forked:
        root = tmp_path / "fork"
        fork_conn, fork, _ = _build_cold_generation(
            tmp_path, root, "fork", [old, extra]
        )
        assert fork.manifest_digest_sha256 != first.manifest_digest_sha256
    next_conn, successor, audit = _build_cold_generation(
        tmp_path, root, "next", [added]
    )
    replica = _build_replica_for_cold(tmp_path, successor, "b" * 32)
    assert successor.contains(old)
    assert successor.contains(added)
    current = verify_signed_receipt(witness.latest, pinned_key=pinned)
    if forked:
        assert replica.previous_manifest_sha256 != first.manifest_digest_sha256
        with pytest.raises(QueueUnavailable, match="does not extend witnessed manifest"):
            proposal(current, audit, replica)
    else:
        assert replica.previous_manifest_sha256 == first.manifest_digest_sha256
        payload = proposal(current, audit, replica)
        assert payload["cold_manifest_generation"] == 1
        publish_successor(witness, payload, pinned_key=pinned)
    first_conn.close()
    next_conn.close()
    if fork_conn is not None:
        fork_conn.close()
