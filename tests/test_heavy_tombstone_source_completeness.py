import sqlite3

import pytest

from assistx.heavy_graph_retention import reclaim_archived_inbox_segment
from assistx.heavy_partitioned_tombstone import PartitionedExactTombstoneIndex
from assistx.heavy_partitioned_tombstone_migration import shadow_copy_retired_tombstones
from assistx.heavy_staging_retention import reclaim_archived_staging_segment
from assistx.heavy_tombstone_source_completeness import (
    audit_inbox_tombstone_source_completeness,
    audit_staging_tombstone_source_completeness,
)
from assistx.heavy_task_queue import QueueUnavailable
from test_heavy_graph_archive import open_archive, setup
from test_heavy_graph_restore import reader
from test_heavy_task_queue import queue


ALLOW = lambda *_: True


def migrate(path, source_table, binding):
    index = PartitionedExactTombstoneIndex(source_table)
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        result = shadow_copy_retired_tombstones(
            connection,
            source_table=source_table,
            index=index,
            binding=binding,
            authorize=ALLOW,
            synthetic_only=True,
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()
    return index, result


def substitute_one_index_key(path, index):
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        old_key = next(index.iter_keys(connection))
        table = index._table(old_key[0])
        connection.execute(f"DELETE FROM {table} WHERE key=?", (old_key,))
        replacement = bytes([old_key[0]]) + b"\xff" * 31
        counter = 0
        while index.contains(connection, replacement):
            counter += 1
            replacement = bytes([old_key[0]]) + counter.to_bytes(31, "big")
        index.insert(connection, replacement)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def test_staging_archive_to_partitioned_index_completeness(queue):
    _, _, sink, root = setup(queue)
    archive = open_archive(sink, root)
    archive.tick()
    pinned = reader(archive, sink)
    reclaimed = reclaim_archived_staging_segment(sink, pinned, authorize=ALLOW)
    assert reclaimed["removed_events"] == 3

    index, copied = migrate(sink.path, "staging_retired_node", sink.binding)
    assert copied["source_rows"] == 4
    report = audit_staging_tombstone_source_completeness(
        sink, pinned, index, authorize=ALLOW
    )
    assert report["status"] == "verified"
    assert report["retired_events"] == 3
    assert report["retired_nodes"] == 4
    assert report["retired_artifacts"] == 1
    assert report["retired_tasks"] == 1
    assert report["retired_batches"] == 3
    assert report["partitioned_index_rows"] == 4
    assert report["partitioned_index_exact_set_match"] is True
    assert report["archive_to_partitioned_index"] == "verified"
    assert report["production_retention_authorized"] is False


def test_staging_completeness_rejects_equal_count_substitution(queue):
    _, _, sink, root = setup(queue)
    archive = open_archive(sink, root)
    archive.tick()
    pinned = reader(archive, sink)
    reclaim_archived_staging_segment(sink, pinned, authorize=ALLOW)
    index, _ = migrate(sink.path, "staging_retired_node", sink.binding)

    # Keep the partitioned index cardinality unchanged while replacing a
    # required archive-derived key with an unrelated key in the same partition.
    substitute_one_index_key(sink.path, index)
    with pytest.raises(
        QueueUnavailable, match="archive-derived exact-set mismatch"
    ):
        audit_staging_tombstone_source_completeness(
            sink, pinned, index, authorize=ALLOW
        )


def test_staging_completeness_rejects_missing_partitioned_key(queue):
    _, _, sink, root = setup(queue)
    archive = open_archive(sink, root)
    archive.tick()
    pinned = reader(archive, sink)
    reclaim_archived_staging_segment(sink, pinned, authorize=ALLOW)
    index, _ = migrate(sink.path, "staging_retired_node", sink.binding)

    connection = sqlite3.connect(sink.path, isolation_level=None)
    try:
        key = next(index.iter_keys(connection))
        connection.execute(f"DELETE FROM {index._table(key[0])} WHERE key=?", (key,))
    finally:
        connection.close()

    with pytest.raises(QueueUnavailable, match="cardinality mismatch"):
        audit_staging_tombstone_source_completeness(
            sink, pinned, index, authorize=ALLOW
        )


def test_inbox_archive_to_partitioned_index_completeness(queue):
    inbox, delivery, sink, root = setup(queue)
    archive = open_archive(sink, root)
    archive.tick()
    pinned = reader(archive, sink)
    reclaimed = reclaim_archived_inbox_segment(delivery, pinned, authorize=ALLOW)
    assert reclaimed["removed_payloads"] == 3

    index, copied = migrate(inbox.path, "inbox_retired_event", inbox.binding)
    assert copied["source_rows"] == 3
    report = audit_inbox_tombstone_source_completeness(
        delivery, pinned, index, authorize=ALLOW
    )
    assert report["status"] == "verified"
    assert report["retired_payloads"] == 3
    assert report["retired_tasks"] == 1
    assert report["partitioned_index_rows"] == 3
    assert report["partitioned_index_exact_set_match"] is True
    assert report["archive_to_partitioned_index"] == "verified"
    assert report["production_retention_authorized"] is False


def test_inbox_completeness_rejects_equal_count_substitution(queue):
    inbox, delivery, sink, root = setup(queue)
    archive = open_archive(sink, root)
    archive.tick()
    pinned = reader(archive, sink)
    reclaim_archived_inbox_segment(delivery, pinned, authorize=ALLOW)
    index, _ = migrate(inbox.path, "inbox_retired_event", inbox.binding)

    substitute_one_index_key(inbox.path, index)
    with pytest.raises(
        QueueUnavailable, match="archive-derived exact-set mismatch"
    ):
        audit_inbox_tombstone_source_completeness(
            delivery, pinned, index, authorize=ALLOW
        )


def test_completeness_rejects_wrong_index_namespace(queue):
    _, _, sink, root = setup(queue)
    archive = open_archive(sink, root)
    archive.tick()
    pinned = reader(archive, sink)
    reclaim_archived_staging_segment(sink, pinned, authorize=ALLOW)
    wrong = PartitionedExactTombstoneIndex("inbox_retired_event")
    with pytest.raises(QueueUnavailable, match="namespace mismatch"):
        audit_staging_tombstone_source_completeness(
            sink, pinned, wrong, authorize=ALLOW
        )


def test_completeness_requires_independent_archive_authorization(queue):
    _, _, sink, root = setup(queue)
    archive = open_archive(sink, root)
    archive.tick()
    pinned = reader(archive, sink)
    reclaim_archived_staging_segment(sink, pinned, authorize=ALLOW)
    index, _ = migrate(sink.path, "staging_retired_node", sink.binding)
    with pytest.raises(QueueUnavailable):
        audit_staging_tombstone_source_completeness(
            sink, pinned, index, authorize=lambda *_: False
        )
