import hashlib
import sqlite3

import pytest

from assistx.heavy_partitioned_tombstone import PartitionedExactTombstoneIndex
from assistx.heavy_partitioned_tombstone_migration import shadow_copy_retired_tombstones
from assistx.heavy_task_queue import QueueUnavailable

BINDING = "a" * 64


def make_source(path, table, column, keys):
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute(f"CREATE TABLE {table} ({column} BLOB PRIMARY KEY CHECK(length({column})=32)) WITHOUT ROWID")
    connection.executemany(
        f"INSERT INTO {table} VALUES(?)",
        ((key,) for key in keys),
    )
    return connection


def run_copy(connection, table, binding=BINDING, authorize=lambda *_: True):
    namespace = table
    index = PartitionedExactTombstoneIndex(namespace)
    connection.execute("BEGIN IMMEDIATE")
    result = shadow_copy_retired_tombstones(
        connection,
        source_table=table,
        index=index,
        binding=binding,
        authorize=authorize,
        synthetic_only=True,
        batch_size=17,
    )
    connection.commit()
    return result, index


@pytest.mark.parametrize(
    "table,column",
    [("inbox_retired_event", "event_key"), ("staging_retired_node", "node_key")],
)
def test_shadow_migration_copies_exact_source_without_deleting_it(tmp_path, table, column):
    keys = [hashlib.sha256(f"{table}:{i}".encode()).digest() for i in range(1000)]
    connection = make_source(tmp_path / f"{table}.db", table, column, keys)
    result, index = run_copy(connection, table)
    assert result["status"] == "copied"
    assert result["source_rows"] == result["index_rows"] == 1000
    assert result["inserted_rows"] == 1000
    assert result["exact_set_match"] is True
    assert result["source_preserved"] is True
    assert result["production_deletion_performed"] is False
    assert index.audit(connection, expected_count=1000)["rows"] == 1000
    assert connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 1000
    connection.close()


def test_shadow_migration_is_idempotent_for_an_already_exact_copy(tmp_path):
    keys = [hashlib.sha256(f"inbox:{i}".encode()).digest() for i in range(120)]
    connection = make_source(tmp_path / "idempotent.db", "inbox_retired_event", "event_key", keys)
    first, index = run_copy(connection, "inbox_retired_event")
    connection.execute("BEGIN IMMEDIATE")
    second = shadow_copy_retired_tombstones(
        connection,
        source_table="inbox_retired_event",
        index=index,
        binding=BINDING,
        authorize=lambda *_: True,
        synthetic_only=True,
    )
    connection.commit()
    assert first["status"] == "copied"
    assert second["status"] == "already_current"
    assert second["inserted_rows"] == 0
    connection.close()


def test_shadow_migration_rejects_partial_destination_without_mutation(tmp_path):
    keys = [hashlib.sha256(f"partial:{i}".encode()).digest() for i in range(4)]
    connection = make_source(tmp_path / "partial.db", "inbox_retired_event", "event_key", keys)
    index = PartitionedExactTombstoneIndex("inbox_retired_event")
    connection.execute("BEGIN IMMEDIATE")
    index.bind(connection, binding=BINDING)
    index.insert(connection, keys[0])
    connection.commit()

    connection.execute("BEGIN IMMEDIATE")
    with pytest.raises(QueueUnavailable, match="destination is partial"):
        shadow_copy_retired_tombstones(
            connection,
            source_table="inbox_retired_event",
            index=index,
            binding=BINDING,
            authorize=lambda *_: True,
            synthetic_only=True,
        )
    connection.rollback()
    assert index.count(connection) == 1
    assert connection.execute("SELECT count(*) FROM inbox_retired_event").fetchone()[0] == 4
    connection.close()


def test_shadow_migration_requires_synthetic_scope_and_authorization(tmp_path):
    key = hashlib.sha256(b"scope").digest()
    connection = make_source(tmp_path / "scope.db", "inbox_retired_event", "event_key", [key])
    index = PartitionedExactTombstoneIndex("inbox_retired_event")
    connection.execute("BEGIN IMMEDIATE")
    with pytest.raises(QueueUnavailable, match="synthetic-only"):
        shadow_copy_retired_tombstones(
            connection,
            source_table="inbox_retired_event",
            index=index,
            binding=BINDING,
            authorize=lambda *_: True,
        )
    with pytest.raises(QueueUnavailable, match="not authorized"):
        shadow_copy_retired_tombstones(
            connection,
            source_table="inbox_retired_event",
            index=index,
            binding=BINDING,
            authorize=lambda *_: False,
            synthetic_only=True,
        )
    connection.rollback()
    assert (
        connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'heavy_exact_tombstone_%'"
        ).fetchall()
        == []
    )
    connection.close()


def test_shadow_migration_rejects_unknown_or_triggered_source(tmp_path):
    key = hashlib.sha256(b"trigger").digest()
    connection = make_source(tmp_path / "trigger.db", "inbox_retired_event", "event_key", [key])
    connection.execute(
        "CREATE TRIGGER source_mutation AFTER INSERT ON inbox_retired_event BEGIN SELECT RAISE(ABORT, 'blocked'); END"
    )
    index = PartitionedExactTombstoneIndex("inbox_retired_event")
    connection.execute("BEGIN IMMEDIATE")
    with pytest.raises(QueueUnavailable, match="source tombstone schema"):
        shadow_copy_retired_tombstones(
            connection,
            source_table="inbox_retired_event",
            index=index,
            binding=BINDING,
            authorize=lambda *_: True,
            synthetic_only=True,
        )
    with pytest.raises(QueueUnavailable, match="unsupported"):
        shadow_copy_retired_tombstones(
            connection,
            source_table="other_table",
            index=index,
            binding=BINDING,
            authorize=lambda *_: True,
            synthetic_only=True,
        )
    connection.rollback()
    connection.close()


def test_shadow_migration_detects_binding_mismatch_and_rolls_back(tmp_path):
    key = hashlib.sha256(b"binding").digest()
    connection = make_source(tmp_path / "binding.db", "inbox_retired_event", "event_key", [key])
    index = PartitionedExactTombstoneIndex("inbox_retired_event")
    connection.execute("BEGIN IMMEDIATE")
    index.bind(connection, binding="b" * 64)
    connection.commit()

    connection.execute("BEGIN IMMEDIATE")
    with pytest.raises(QueueUnavailable, match="binding or partition mismatch"):
        shadow_copy_retired_tombstones(
            connection,
            source_table="inbox_retired_event",
            index=index,
            binding="a" * 64,
            authorize=lambda *_: True,
            synthetic_only=True,
        )
    connection.rollback()
    assert (
        connection.execute(
            "SELECT binding FROM heavy_exact_tombstone_manifest WHERE namespace='inbox_retired_event'"
        ).fetchone()[0]
        == "b" * 64
    )
    connection.close()


def test_shadow_migration_revocation_rolls_back_partial_copy_to_savepoint(tmp_path):
    keys = [hashlib.sha256(f"revoked:{i}".encode()).digest() for i in range(1000)]
    connection = make_source(tmp_path / "revoked.db", "inbox_retired_event", "event_key", keys)
    index = PartitionedExactTombstoneIndex("inbox_retired_event")
    calls = []

    def authorize(*_):
        calls.append(True)
        return len(calls) < 3

    connection.execute("BEGIN IMMEDIATE")
    with pytest.raises(QueueUnavailable, match="authority revoked"):
        shadow_copy_retired_tombstones(
            connection,
            source_table="inbox_retired_event",
            index=index,
            binding=BINDING,
            authorize=authorize,
            synthetic_only=True,
            batch_size=17,
        )
    assert len(calls) == 3
    assert (
        connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'heavy_exact_tombstone_%'"
        ).fetchall()
        == []
    )
    assert connection.execute("SELECT count(*) FROM inbox_retired_event").fetchone()[0] == 1000
    connection.commit()
    connection.close()


def test_shadow_migration_against_real_inbox_retention_output(tmp_path):
    from test_heavy_graph_archive import open_archive, setup
    from test_heavy_graph_restore import reader

    from assistx.heavy_graph_retention import reclaim_archived_inbox_segment
    from assistx.heavy_task_queue import HeavyTaskQueue

    private = tmp_path / "private-inbox"
    private.mkdir(mode=0o700)
    queue = HeavyTaskQueue(private / "queue.sqlite")
    inbox, delivery, staging, root = setup(queue)
    archive = open_archive(staging, root)
    archive.tick()
    archive_reader = reader(archive, staging)
    reclaimed = reclaim_archived_inbox_segment(delivery, archive_reader, authorize=lambda *_: True)
    assert reclaimed["removed_payloads"] == 3

    index = PartitionedExactTombstoneIndex("inbox_retired_event")
    with sqlite3.connect(inbox.path, isolation_level=None) as connection:
        connection.execute("BEGIN IMMEDIATE")
        result = shadow_copy_retired_tombstones(
            connection,
            source_table="inbox_retired_event",
            index=index,
            binding=inbox.binding,
            authorize=lambda *_: True,
            synthetic_only=True,
        )
        connection.commit()
        assert result["source_rows"] == 3
        assert result["exact_set_match"] is True
        assert len(result["content_root_sha256"]) == 64
        assert result["root_authentic"] is False
        assert result["external_monotonic_anchor"] is False
        assert connection.execute("SELECT count(*) FROM inbox_retired_event").fetchone()[0] == 3
    assert index.audit(connection, expected_count=3)["rows"] == 3


def test_shadow_migration_against_real_staging_retention_output(tmp_path):
    from test_heavy_graph_archive import open_archive, setup
    from test_heavy_graph_restore import reader

    from assistx.heavy_staging_retention import reclaim_archived_staging_segment
    from assistx.heavy_task_queue import HeavyTaskQueue

    private = tmp_path / "private-staging"
    private.mkdir(mode=0o700)
    queue = HeavyTaskQueue(private / "queue.sqlite")
    inbox, delivery, staging, root = setup(queue)
    archive = open_archive(staging, root)
    archive.tick()
    archive_reader = reader(archive, staging)
    reclaimed = reclaim_archived_staging_segment(staging, archive_reader, authorize=lambda *_: True)
    assert reclaimed["removed_events"] == 3

    index = PartitionedExactTombstoneIndex("staging_retired_node")
    with sqlite3.connect(staging.path, isolation_level=None) as connection:
        connection.execute("BEGIN IMMEDIATE")
        result = shadow_copy_retired_tombstones(
            connection,
            source_table="staging_retired_node",
            index=index,
            binding=staging.binding,
            authorize=lambda *_: True,
            synthetic_only=True,
        )
        connection.commit()
        assert result["source_rows"] == 4
        assert result["exact_set_match"] is True
        assert connection.execute("SELECT count(*) FROM staging_retired_node").fetchone()[0] == 4
    assert index.audit(connection, expected_count=4)["rows"] == 4
