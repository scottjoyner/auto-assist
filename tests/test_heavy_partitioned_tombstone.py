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
    index.bind(connection, binding=binding)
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
    with pytest.raises(QueueUnavailable, match="binding"):
        changed.bind(connection, binding="b" * 64)

    table = f"retired_event_p{key[0]:02x}"
    connection.execute(f"DROP TABLE {table}")
    connection.execute(
        f"CREATE TABLE {table} (key BLOB PRIMARY KEY) WITHOUT ROWID"
    )
    reopened = PartitionedExactTombstoneIndex("retired_event")
    with pytest.raises(QueueUnavailable, match="schema mismatch"):
        reopened.bind(connection, binding=BINDING)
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
    with pytest.raises(QueueUnavailable, match="manifest schema"):
        PartitionedExactTombstoneIndex("retired_event").bind(
            connection, binding=BINDING
        )
    connection.close()

    connection, _ = open_index(tmp_path / "bad-catalog.db")
    connection.execute("DROP TABLE heavy_exact_tombstone_partitions")
    connection.execute(
        "CREATE TABLE heavy_exact_tombstone_partitions ("
        "namespace TEXT NOT NULL, partition INTEGER NOT NULL "
        "CHECK(partition BETWEEN 0 AND 255), PRIMARY KEY(partition)) WITHOUT ROWID"
    )
    with pytest.raises(QueueUnavailable, match="catalog schema"):
        PartitionedExactTombstoneIndex("retired_event").bind(
            connection, binding=BINDING
        )
    connection.close()
