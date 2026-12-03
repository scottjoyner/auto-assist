import hashlib
import os
import sqlite3

import pytest

from assistx.heavy_cold_tombstone import (
    ColdTombstoneSnapshot,
    compact_partitioned_index_to_cold,
)
from assistx.heavy_partitioned_tombstone import PartitionedExactTombstoneIndex
from assistx.heavy_task_queue import QueueUnavailable

NAMESPACE = "inbox_retired_event"
BINDING = "ab" * 32
KEY_EPOCH = "cd" * 32


def key(partition, number):
    suffix = hashlib.sha256(f"key:{partition}:{number}".encode()).digest()[1:]
    return bytes((partition,)) + suffix


def make_index(path, keys):
    connection = sqlite3.connect(path)
    index = PartitionedExactTombstoneIndex(NAMESPACE)
    connection.execute("BEGIN")
    index.bind(connection, binding=BINDING)
    index.insert_many(connection, keys)
    connection.commit()
    return connection, index


def snapshot(root, connection, index):
    connection.execute("BEGIN")
    result = compact_partitioned_index_to_cold(
        root, index, connection, key_epoch=KEY_EPOCH
    )
    connection.commit()
    return result


def test_cold_snapshot_exact_lookup_and_index_root_match(tmp_path):
    keys = [key(0x01, 1), key(0x01, 2), key(0x80, 3), key(0xFF, 4)]
    connection, index = make_index(tmp_path / "source.db", keys)
    connection.execute("BEGIN")
    source_audit = index.audit(connection)
    cold = compact_partitioned_index_to_cold(
        tmp_path / "cold", index, connection, key_epoch=KEY_EPOCH
    )
    connection.commit()

    audit = cold.audit()
    assert audit["rows"] == len(keys)
    assert audit["content_root_sha256"] == source_audit["content_root_sha256"]
    assert audit["partition_roots_sha256"] == source_audit["partition_roots_sha256"]
    assert audit["manifest_authentic"] is False
    assert audit["external_monotonic_anchor"] is False
    for item in keys:
        assert cold.contains(item)
    assert not cold.contains(key(0x01, 99))
    assert not cold.contains(key(0x02, 1))
    assert cold.manifest["generation"] == 0
    current = (tmp_path / "cold" / "CURRENT").read_text().strip()
    assert current == cold.manifest_digest_sha256
    connection.close()


def test_incremental_snapshot_merges_cold_history_and_hot_delta(tmp_path):
    old_keys = [key(0x10, 1), key(0x10, 2), key(0x20, 3)]
    first_connection, first_index = make_index(tmp_path / "first.db", old_keys)
    first = snapshot(tmp_path / "cold", first_connection, first_index)
    first_manifest = (
        tmp_path / "cold" / "manifests" / f"{first.manifest_digest_sha256}.json"
    )
    first_segments = list((tmp_path / "cold" / "segments").glob("*.keys"))
    first_connection.close()

    delta_keys = [old_keys[1], key(0x10, 4), key(0x30, 5)]
    second_connection, second_index = make_index(tmp_path / "delta.db", delta_keys)
    second = snapshot(tmp_path / "cold", second_connection, second_index)

    expected = set(old_keys + delta_keys)
    assert second.manifest["generation"] == 1
    assert second.manifest["previous_manifest_sha256"] == first.manifest_digest_sha256
    assert second.audit()["rows"] == len(expected)
    assert all(second.contains(item) for item in expected)
    assert first_manifest.is_file()
    assert all(path.is_file() for path in first_segments)
    assert len(list((tmp_path / "cold" / "manifests").glob("*.json"))) == 2
    second_connection.close()


def test_snapshot_never_deletes_source_index_rows(tmp_path):
    keys = [key(0x40, number) for number in range(100)]
    connection, index = make_index(tmp_path / "source.db", keys)
    before = connection.execute("SELECT count(*) FROM tombstones").fetchone()[0]
    snapshot(tmp_path / "cold", connection, index)
    after = connection.execute("SELECT count(*) FROM tombstones").fetchone()[0]
    assert before == after == len(keys)
    connection.close()


def test_interrupted_pointer_publication_leaves_previous_snapshot_authoritative(
    tmp_path, monkeypatch
):
    import assistx.heavy_cold_tombstone as cold_module

    first_connection, first_index = make_index(
        tmp_path / "first.db", [key(0x01, 1)]
    )
    first = snapshot(tmp_path / "cold", first_connection, first_index)
    first_connection.close()

    delta_connection, delta_index = make_index(
        tmp_path / "delta.db", [key(0x01, 2)]
    )
    monkeypatch.setattr(
        cold_module,
        "_publish_current",
        lambda *_: (_ for _ in ()).throw(
            OSError("simulated crash before pointer swap")
        ),
    )
    delta_connection.execute("BEGIN")
    with pytest.raises(OSError, match="simulated crash"):
        compact_partitioned_index_to_cold(
            tmp_path / "cold", delta_index, delta_connection, key_epoch=KEY_EPOCH
        )
    delta_connection.rollback()

    recovered = ColdTombstoneSnapshot.open(
        tmp_path / "cold", namespace=NAMESPACE, binding=BINDING, key_epoch=KEY_EPOCH
    )
    assert recovered.manifest_digest_sha256 == first.manifest_digest_sha256
    assert recovered.contains(key(0x01, 1))
    assert not recovered.contains(key(0x01, 2))
    delta_connection.close()


def test_corrupt_segment_is_rejected_on_open_and_after_cached_open(tmp_path):
    connection, index = make_index(
        tmp_path / "source.db", [key(0x02, 1), key(0x02, 2)]
    )
    cold = snapshot(tmp_path / "cold", connection, index)
    descriptor = cold.manifest["segments"]["02"]
    segment = tmp_path / "cold" / "segments" / f"{descriptor['sha256']}.keys"

    os.chmod(segment, 0o644)
    with segment.open("r+b") as stream:
        stream.write(b"X")
    os.chmod(segment, 0o444)

    with pytest.raises(QueueUnavailable):
        cold.contains(key(0x02, 1))
    with pytest.raises(QueueUnavailable):
        ColdTombstoneSnapshot.open(
            tmp_path / "cold", namespace=NAMESPACE, binding=BINDING, key_epoch=KEY_EPOCH
        )
    connection.close()


def test_wrong_binding_epoch_and_unstable_source_transaction_fail_closed(tmp_path):
    connection, index = make_index(tmp_path / "source.db", [key(0x03, 1)])
    with pytest.raises(QueueUnavailable, match="stable source read transaction"):
        compact_partitioned_index_to_cold(
            tmp_path / "cold", index, connection, key_epoch=KEY_EPOCH
        )
    cold = snapshot(tmp_path / "cold", connection, index)
    with pytest.raises(QueueUnavailable, match="identity or key epoch"):
        ColdTombstoneSnapshot.open(
            tmp_path / "cold", namespace=NAMESPACE, binding=BINDING,
            key_epoch="ff" * 32,
        )
    connection.close()


def test_corrupt_current_pointer_fails_closed(tmp_path):
    connection, index = make_index(tmp_path / "source.db", [key(0x04, 1)])
    snapshot(tmp_path / "cold", connection, index)
    (tmp_path / "cold" / "CURRENT").write_text("not-a-digest\n", encoding="ascii")
    with pytest.raises(QueueUnavailable, match="pointer digest invalid"):
        ColdTombstoneSnapshot.open(
            tmp_path / "cold", namespace=NAMESPACE, binding=BINDING, key_epoch=KEY_EPOCH
        )
    connection.close()


def test_restoring_old_current_is_detectable_only_with_external_witness(tmp_path):
    connection, index = make_index(
        tmp_path / "source.db", [key(0x05, 1), key(0x05, 2)]
    )
    first = snapshot(tmp_path / "cold", connection, index)
    first_pointer = (tmp_path / "cold" / "CURRENT").read_bytes()
    connection.close()

    delta_connection, delta_index = make_index(
        tmp_path / "delta.db", [key(0x05, 3)]
    )
    second = snapshot(tmp_path / "cold", delta_connection, delta_index)
    assert second.manifest_digest_sha256 != first.manifest_digest_sha256

    (tmp_path / "cold" / "CURRENT").write_bytes(first_pointer)
    restored = ColdTombstoneSnapshot.open(
        tmp_path / "cold", namespace=NAMESPACE, binding=BINDING, key_epoch=KEY_EPOCH
    )
    assert restored.manifest_digest_sha256 == first.manifest_digest_sha256
    assert restored.audit()["external_monotonic_anchor"] is False
    delta_connection.close()


def test_empty_snapshot_has_all_empty_partition_roots(tmp_path):
    connection, index = make_index(tmp_path / "empty.db", [])
    cold = snapshot(tmp_path / "cold-empty", connection, index)
    audit = cold.audit()
    assert audit["rows"] == 0
    assert audit["active_partitions"] == 0
    assert cold.manifest["segments"] == {}
    assert len(audit["partition_roots_sha256"]) == 256
    assert not cold.contains(key(0x00, 1))
    connection.close()


def test_manifest_view_is_defensively_copied(tmp_path):
    connection, index = make_index(tmp_path / "source.db", [key(0x06, 1)])
    cold = snapshot(tmp_path / "cold", connection, index)
    view = cold.manifest
    view["segments"].clear()
    assert cold.contains(key(0x06, 1))
    assert cold.manifest["segments"]
    connection.close()


def test_wrong_binding_symlink_and_missing_predecessor_fail_closed(tmp_path):
    connection, index = make_index(tmp_path / "source.db", [key(0x07, 1)])
    first = snapshot(tmp_path / "cold", connection, index)
    with pytest.raises(QueueUnavailable, match="identity or key epoch"):
        ColdTombstoneSnapshot.open(
            tmp_path / "cold", namespace=NAMESPACE, binding="ff" * 32,
            key_epoch=KEY_EPOCH,
        )
    alias = tmp_path / "cold-alias"
    alias.symlink_to(tmp_path / "cold", target_is_directory=True)
    with pytest.raises(QueueUnavailable, match="directory"):
        ColdTombstoneSnapshot.open(
            alias, namespace=NAMESPACE, binding=BINDING, key_epoch=KEY_EPOCH
        )

    connection.commit()
    second_connection, second_index = make_index(
        tmp_path / "delta.db", [key(0x07, 2)]
    )
    second = snapshot(tmp_path / "cold", second_connection, second_index)
    previous = tmp_path / "cold" / "manifests" / f"{first.manifest_digest_sha256}.json"
    previous.unlink()
    with pytest.raises(QueueUnavailable):
        ColdTombstoneSnapshot.open(
            tmp_path / "cold", namespace=NAMESPACE, binding=BINDING,
            key_epoch=KEY_EPOCH,
        )
    second_connection.close()
    connection.close()
