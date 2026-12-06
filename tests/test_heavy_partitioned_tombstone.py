import hashlib
import sqlite3

import pytest

from assistx.heavy_partitioned_tombstone import PartitionedExactTombstoneIndex
from assistx.heavy_task_queue import QueueUnavailable

BINDING = "a" * 64


def key_for(namespace, number):
    return hashlib.sha256(f"{namespace}:{number}".encode()).digest()


def open_index(path, namespace="retired_event", binding=BINDING):
    connection = sqlite3.connect(path, isolation_level=None)
    index = PartitionedExactTombstoneIndex(namespace)
    connection.execute("BEGIN IMMEDIATE")
    index.bind(connection, binding=binding)
    connection.commit()
    return connection, index


def test_partitioned_exact_index_routes_and_verifies_large_keyset(tmp_path):
    connection, index = open_index(tmp_path / "partitioned.db")
    keys = [key_for("event", number) for number in range(20_000)]
    connection.execute("BEGIN")
    assert index.insert_many(connection, iter(keys), batch_size=1024) == len(keys)
    connection.commit()

    assert index.count(connection) == len(keys)
    assert all(index.contains(connection, key) for key in keys)
    assert not index.contains(connection, key_for("not-present", 1))
    report = index.audit(connection, expected_count=len(keys))
    assert report["status"] == "verified"
    assert report["partition_count"] == 256
    assert report["active_partitions"] == 256
    assert report["rows"] == len(keys)
    assert report["key_payload_bytes"] == len(keys) * 32
    assert report["exact"] is True
    assert report["false_positive_possible"] is False
    assert sum(report["partition_rows"].values()) == len(keys)

    sample = keys[0]
    table = f"retired_event_p{sample[0]:02x}"
    plan = connection.execute(
        f"EXPLAIN QUERY PLAN SELECT 1 FROM {table} WHERE key=?",
        (sample,),
    ).fetchone()[3]
    assert "PRIMARY KEY" in plan.upper()
    connection.close()


def test_partitioned_index_rejects_duplicates_and_invalid_keys(tmp_path):
    connection, index = open_index(tmp_path / "duplicate.db")
    key = key_for("duplicate", 1)
    connection.execute("BEGIN")
    index.insert(connection, key)
    with pytest.raises(QueueUnavailable, match="duplicate"):
        index.insert(connection, key)
    connection.rollback()
    assert not index.contains(connection, key)

    with pytest.raises(ValueError, match="32-byte"):
        index.contains(connection, b"short")
    connection.execute("BEGIN")
    with pytest.raises(ValueError, match="32-byte"):
        index.insert(connection, bytearray(key))
    with pytest.raises(ValueError, match="batch size"):
        index.insert_many(connection, [key], batch_size=0)
    connection.rollback()
    connection.close()


def test_partition_creation_and_catalog_are_transactional(tmp_path):
    connection, index = open_index(tmp_path / "rollback.db")
    key = key_for("rollback", 1)
    connection.execute("BEGIN")
    index.insert(connection, key)
    connection.rollback()

    assert index.contains(connection, key) is False
    assert index.count(connection) == 0

    connection.execute("BEGIN")
    index.insert(connection, key)
    connection.commit()
    assert index.contains(connection, key) is True
    assert index.audit(connection, expected_count=1)["rows"] == 1
    connection.close()


def test_partition_catalog_detects_missing_committed_shard(tmp_path):
    connection, index = open_index(tmp_path / "missing.db")
    key = key_for("missing", 1)
    connection.execute("BEGIN")
    index.insert(connection, key)
    connection.commit()
    table = f"retired_event_p{key[0]:02x}"
    connection.execute(f"DROP TABLE {table}")

    with pytest.raises(QueueUnavailable, match="disappeared|catalog disagreement"):
        index.contains(connection, key)
    with pytest.raises(QueueUnavailable, match="catalog disagreement"):
        index.audit(connection)
    connection.close()


def test_partition_audit_detects_key_in_wrong_shard(tmp_path):
    connection, index = open_index(tmp_path / "wrong-shard.db")
    key = key_for("wrong-shard", 1)
    connection.execute("BEGIN")
    index.insert(connection, key)
    connection.commit()
    table = f"retired_event_p{key[0]:02x}"
    wrong = bytes([key[0] ^ 0x80]) + key[1:]
    connection.execute(f"UPDATE {table} SET key=? WHERE key=?", (wrong, key))

    with pytest.raises(QueueUnavailable, match="wrong partition"):
        index.audit(connection)
    connection.close()


def test_partition_binding_and_schema_are_fail_closed(tmp_path):
    path = tmp_path / "binding.db"
    connection, index = open_index(path)
    key = key_for("schema", 1)
    connection.execute("BEGIN")
    index.insert(connection, key)
    connection.commit()

    changed = PartitionedExactTombstoneIndex("retired_event")
    connection.execute("BEGIN IMMEDIATE")
    with pytest.raises(QueueUnavailable, match="binding"):
        changed.bind(connection, binding="b" * 64)
    connection.rollback()

    table = f"retired_event_p{key[0]:02x}"
    connection.execute(f"DROP TABLE {table}")
    connection.execute(f"CREATE TABLE {table} (key BLOB PRIMARY KEY) WITHOUT ROWID")
    reopened = PartitionedExactTombstoneIndex("retired_event")
    connection.execute("BEGIN IMMEDIATE")
    with pytest.raises(QueueUnavailable, match="schema mismatch"):
        reopened.bind(connection, binding=BINDING)
    connection.rollback()
    connection.close()


def test_partitioned_index_streams_in_stable_order(tmp_path):
    connection, index = open_index(tmp_path / "stream.db")
    keys = [key_for("stream", number) for number in range(257)]
    connection.execute("BEGIN")
    assert index.insert_many(connection, (key for key in keys), batch_size=17) == 257
    connection.commit()

    streamed = list(index.iter_keys(connection))
    assert len(streamed) == 257
    assert streamed == sorted(keys, key=lambda key: (key[0], key))
    assert set(streamed) == set(keys)
    connection.close()


def test_partition_manifest_and_catalog_schema_tampering_fails_closed(tmp_path):
    connection, _ = open_index(tmp_path / "bad-manifest.db")
    connection.execute("DROP TABLE heavy_exact_tombstone_manifest")
    connection.execute(
        "CREATE TABLE heavy_exact_tombstone_manifest ("
        "namespace TEXT, schema_version INTEGER, partition_count INTEGER, "
        "key_bytes INTEGER, binding TEXT PRIMARY KEY) WITHOUT ROWID"
    )
    connection.execute("BEGIN IMMEDIATE")
    with pytest.raises(QueueUnavailable, match="manifest schema"):
        PartitionedExactTombstoneIndex("retired_event").bind(connection, binding=BINDING)
    connection.rollback()
    connection.close()

    connection, _ = open_index(tmp_path / "bad-catalog.db")
    connection.execute("DROP TABLE heavy_exact_tombstone_partitions")
    connection.execute(
        "CREATE TABLE heavy_exact_tombstone_partitions ("
        "namespace TEXT NOT NULL, partition INTEGER NOT NULL "
        "CHECK(partition BETWEEN 0 AND 255), PRIMARY KEY(partition)) WITHOUT ROWID"
    )
    connection.execute("BEGIN IMMEDIATE")
    with pytest.raises(QueueUnavailable, match="catalog schema"):
        PartitionedExactTombstoneIndex("retired_event").bind(connection, binding=BINDING)
    connection.rollback()
    connection.close()


def test_bind_requires_an_enclosing_transaction(tmp_path):
    connection = sqlite3.connect(tmp_path / "no-transaction.db", isolation_level=None)
    with pytest.raises(QueueUnavailable, match="enclosing transaction"):
        PartitionedExactTombstoneIndex("retired_event").bind(connection, binding=BINDING)
    connection.close()


def test_bound_index_cannot_be_reused_with_a_different_database_binding(tmp_path):
    first, index = open_index(tmp_path / "first.db")
    key = key_for("cross-database", 7)
    first.execute("BEGIN")
    index.insert(first, key)
    first.commit()

    second, other = open_index(tmp_path / "second.db", binding="b" * 64)
    with pytest.raises(QueueUnavailable, match="binding"):
        index.contains(second, key)
    with pytest.raises(QueueUnavailable, match="binding"):
        index.audit(second)
    first.close()
    second.close()


def test_bound_index_revalidates_on_a_second_connection_to_same_database(tmp_path):
    path = tmp_path / "second-connection.db"
    first, index = open_index(path)
    key = key_for("second-connection", 8)
    first.execute("BEGIN")
    index.insert(first, key)
    first.commit()

    second = sqlite3.connect(path, isolation_level=None)
    assert index.contains(second, key) is True
    assert index.audit(second, expected_count=1)["rows"] == 1
    first.close()
    second.close()


def test_cached_partition_schema_drift_is_detected_on_same_connection(tmp_path):
    connection, index = open_index(tmp_path / "cached-schema.db")
    key = key_for("cached-schema", 9)
    connection.execute("BEGIN")
    index.insert(connection, key)
    connection.commit()
    table = f"retired_event_p{key[0]:02x}"
    connection.execute(f"DROP TABLE {table}")
    connection.execute(f"CREATE TABLE {table} (key BLOB PRIMARY KEY) WITHOUT ROWID")
    with pytest.raises(QueueUnavailable, match="schema mismatch"):
        index.contains(connection, key)
    connection.close()


def test_cached_lookup_detects_catalog_row_removal(tmp_path):
    connection, index = open_index(tmp_path / "catalog-row.db")
    key = key_for("catalog-row", 10)
    connection.execute("BEGIN")
    index.insert(connection, key)
    connection.commit()
    connection.execute(
        "DELETE FROM heavy_exact_tombstone_partitions WHERE namespace=? AND partition=?",
        ("retired_event", key[0]),
    )
    with pytest.raises(QueueUnavailable, match="catalog disagreement"):
        index.contains(connection, key)
    connection.close()


def test_partition_triggers_are_rejected_after_schema_change(tmp_path):
    connection, index = open_index(tmp_path / "trigger.db")
    key = key_for("trigger", 11)
    connection.execute("BEGIN")
    index.insert(connection, key)
    connection.commit()
    table = f"retired_event_p{key[0]:02x}"
    connection.execute(
        f"CREATE TRIGGER unexpected_tombstone_trigger AFTER INSERT ON {table} "
        f"BEGIN DELETE FROM {table} WHERE key=NEW.key; END"
    )
    with pytest.raises(QueueUnavailable, match="unexpected trigger"):
        index.contains(connection, key)
    connection.close()


def test_manifest_binding_mutation_is_detected_on_every_operation(tmp_path):
    connection, index = open_index(tmp_path / "manifest-drift.db")
    connection.execute(
        "UPDATE heavy_exact_tombstone_manifest SET binding=? WHERE namespace=?",
        ("b" * 64, "retired_event"),
    )
    with pytest.raises(QueueUnavailable, match="binding"):
        index.contains(connection, key_for("manifest-drift", 12))
    connection.close()


@pytest.mark.parametrize(
    "table,trigger",
    [
        ("heavy_exact_tombstone_manifest", "manifest_trigger"),
        ("heavy_exact_tombstone_partitions", "catalog_trigger"),
    ],
)
def test_manifest_and_catalog_triggers_are_rejected(tmp_path, table, trigger):
    connection, index = open_index(tmp_path / f"{trigger}.db")
    connection.execute(
        f"CREATE TRIGGER {trigger} AFTER INSERT ON {table} BEGIN SELECT RAISE(ABORT, 'unexpected side effect'); END"
    )
    with pytest.raises(QueueUnavailable, match="unexpected trigger"):
        index.contains(connection, key_for(trigger, 13))
    connection.close()


def test_content_root_is_deterministic_across_insertion_order(tmp_path):
    keys = [key_for("root-order", i) for i in range(500)]
    first, index_a = open_index(tmp_path / "root-a.db")
    second, index_b = open_index(tmp_path / "root-b.db")
    first.execute("BEGIN")
    index_a.insert_many(first, keys)
    first.commit()
    second.execute("BEGIN")
    index_b.insert_many(second, reversed(keys))
    second.commit()
    report_a = index_a.audit(first, expected_count=500)
    report_b = index_b.audit(second, expected_count=500)
    assert report_a["content_root_sha256"] == report_b["content_root_sha256"]
    assert report_a["partition_roots_sha256"] == report_b["partition_roots_sha256"]
    assert report_a["root_authentic"] is False
    assert report_a["external_monotonic_anchor"] is False
    assert len(report_a["partition_roots_sha256"]) == 256
    first.close()
    second.close()


def test_content_root_changes_when_exact_key_set_changes(tmp_path):
    connection, index = open_index(tmp_path / "root-change.db")
    original = key_for("root-change", 1)
    replacement = bytes([original[0]]) + bytes([value ^ 0x5A for value in original[1:]])
    connection.execute("BEGIN")
    index.insert(connection, original)
    connection.commit()
    before = index.audit(connection, expected_count=1)["content_root_sha256"]
    table = f"retired_event_p{original[0]:02x}"
    connection.execute(f"DELETE FROM {table} WHERE key=?", (original,))
    connection.execute(f"INSERT INTO {table}(key) VALUES(?)", (replacement,))
    after = index.audit(connection, expected_count=1)["content_root_sha256"]
    assert before != after
    connection.close()
