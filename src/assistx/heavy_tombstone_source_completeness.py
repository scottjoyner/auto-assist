"""Read-only proof that archive-derived replay keys reach partitioned indexes.

The existing retention audits derive event, artifact, task and batch replay
receipts from the pinned archive and validate the compact source tables. This
module composes those audits with an exact streaming comparison against the
partitioned tombstone index in the same SQLite read snapshot.

The result is qualification evidence only. An independent witness must repeat
the checks using its own archive anchor, key custody and index access before
signing a checkpoint. No retention, deletion, migration or authorization is
performed here.
"""

import hmac
import os
import sqlite3
import stat
from itertools import zip_longest
from pathlib import Path

from .heavy_graph_delivery import GraphDelivery
from .heavy_graph_restore import GraphArchiveReader
from .heavy_graph_staging_sink import ExecutionGraphStagingSink
from .heavy_graph_retention import audit_inbox_retention
from .heavy_partitioned_tombstone import PartitionedExactTombstoneIndex
from .heavy_staging_retention import audit_staging_retention
from .heavy_task_queue import QueueUnavailable


def _open_read_snapshot(path):
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("absolute retention database path required")
    try:
        parent = path.parent.lstat()
        target = path.lstat()
    except OSError as exc:
        raise QueueUnavailable("retention database custody unavailable") from exc
    if (
        not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != os.geteuid()
        or parent.st_mode & 0o077
        or not stat.S_ISREG(target.st_mode)
        or target.st_uid != os.geteuid()
        or target.st_mode & 0o077
        or target.st_nlink != 1
    ):
        raise QueueUnavailable("retention database custody invalid")
    connection = sqlite3.connect(
        path.as_uri() + "?mode=ro", uri=True, timeout=3, isolation_level=None
    )
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
    except BaseException:
        connection.close()
        raise
    return connection


def _validate_source_table(connection, table, column):
    info = list(connection.execute(f"PRAGMA table_info({table})"))
    definition = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    normalized = definition[0].upper().replace(" ", "") if definition else ""
    trigger = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name=? LIMIT 1",
        (table,),
    ).fetchone()
    if (
        len(info) != 1
        or info[0][1] != column
        or info[0][2].upper() != "BLOB"
        or info[0][3] != 1
        or info[0][5] != 1
        or "WITHOUTROWID" not in normalized
        or f"CHECK(LENGTH({column.upper()})=32)" not in normalized
        or trigger is not None
    ):
        raise QueueUnavailable("archive tombstone source table schema mismatch")


def _verify_partitioned_index_source(
    connection,
    index,
    *,
    namespace,
    binding,
    source_table,
    source_column,
    expected_rows,
):
    if (
        not isinstance(index, PartitionedExactTombstoneIndex)
        or index.namespace != namespace
    ):
        raise QueueUnavailable("partitioned tombstone index namespace mismatch")
    if type(expected_rows) is not int or expected_rows < 0:
        raise QueueUnavailable("archive-derived tombstone cardinality invalid")

    _validate_source_table(connection, source_table, source_column)
    source_rows = connection.execute(
        f"SELECT count(*) FROM {source_table}"
    ).fetchone()[0]
    if source_rows != expected_rows:
        raise QueueUnavailable("archive-derived tombstone source cardinality mismatch")

    index.attach_readonly(connection, binding=binding)
    audit = index.audit(connection, expected_count=expected_rows)
    if (
        audit.get("namespace") != namespace
        or audit.get("binding") != binding
        or audit.get("rows") != expected_rows
    ):
        raise QueueUnavailable("partitioned tombstone index identity mismatch")

    sentinel = object()
    source = (
        row[0]
        for row in connection.execute(
            f"SELECT {source_column} FROM {source_table} ORDER BY {source_column}"
        )
    )
    partitioned = index.iter_keys(connection)
    for source_key, index_key in zip_longest(
        source, partitioned, fillvalue=sentinel
    ):
        if (
            source_key is sentinel
            or index_key is sentinel
            or type(source_key) is not bytes
            or type(index_key) is not bytes
            or len(source_key) != 32
            or source_key != index_key
        ):
            raise QueueUnavailable(
                "partitioned tombstone index archive-derived exact-set mismatch"
            )
    return audit


def audit_staging_tombstone_source_completeness(
    sink, reader, index, *, authorize
):
    """Prove archive -> staging replay tables -> partitioned node tombstones.

    The archive audit independently derives transition, artifact, terminal
    task and retired-batch requirements. The partitioned node index is then
    compared byte-for-byte with the archive-verified source table, without
    trusting migration counts or client-provided cardinality claims.
    """
    if (
        not isinstance(sink, ExecutionGraphStagingSink)
        or not isinstance(reader, GraphArchiveReader)
        or reader.source_binding != sink.binding
        or not hmac.compare_digest(reader.source_key, sink.key)
    ):
        raise ValueError("archive and staging identity mismatch")
    if not callable(authorize):
        raise ValueError("staging completeness authorization required")

    connection = _open_read_snapshot(sink.path)

    def check():
        sink._check()
        reader._check()
        sink._parent()
        current = sink.path.lstat()
        if (
            not stat.S_ISREG(current.st_mode)
            or current.st_uid != os.geteuid()
            or current.st_mode & 0o077
            or current.st_nlink != 1
            or authorize(
                sink.binding,
                str(sink.path),
                reader.binding,
                reader.cursor,
                reader.head,
            )
            is not True
        ):
            raise QueueUnavailable("staging source completeness authority or custody")

    try:
        archive = audit_staging_retention(
            sink, reader, authorize=authorize, _connection=connection
        )
        index_audit = _verify_partitioned_index_source(
            connection,
            index,
            namespace="staging_retired_node",
            binding=sink.binding,
            source_table="staging_retired_node",
            source_column="node_key",
            expected_rows=archive["retired_nodes"],
        )
        check()
        connection.commit()
        return {
            **archive,
            "partitioned_index_audit": {
                **index_audit,
                "retention_cursor": archive["retention_cursor"],
                "retention_head_sha256": archive["retention_head_sha256"],
            },
            "partitioned_index_namespace": index_audit["namespace"],
            "partitioned_index_binding": index_audit["binding"],
            "partitioned_index_rows": index_audit["rows"],
            "partitioned_index_partition_counts": {
                f"{partition:02x}": index_audit["partition_rows"].get(partition, 0)
                for partition in range(256)
            },
            "partitioned_index_partition_roots_sha256": index_audit[
                "partition_roots_sha256"
            ],
            "partitioned_index_content_root_sha256": index_audit[
                "content_root_sha256"
            ],
            "partitioned_index_exact_set_match": True,
            "archive_to_partitioned_index": "verified",
            "production_retention_authorized": False,
        }
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def audit_inbox_tombstone_source_completeness(
    delivery, reader, index, *, authorize
):
    """Prove archive -> inbox replay tables -> partitioned event tombstones.

    The inbox audit derives every retired event and terminal-task key from the
    authenticated archive. This function additionally proves that the
    partitioned event index is exactly the same set as the audited source table.
    """
    if (
        not isinstance(delivery, GraphDelivery)
        or not isinstance(reader, GraphArchiveReader)
        or reader.source_binding != delivery.binding
        or not hmac.compare_digest(reader.source_key, delivery.key)
    ):
        raise ValueError("archive and inbox delivery identity mismatch")
    if not callable(authorize):
        raise ValueError("inbox completeness authorization required")

    inbox = delivery.inbox
    connection = _open_read_snapshot(inbox.path)

    def check():
        inbox._check()
        delivery._check()
        reader._check()
        inbox._parent()
        current = inbox.path.lstat()
        if (
            not stat.S_ISREG(current.st_mode)
            or current.st_uid != os.geteuid()
            or current.st_mode & 0o077
            or current.st_nlink != 1
            or authorize(
                inbox.owner,
                str(inbox.path),
                reader.binding,
                reader.cursor,
                reader.head,
            )
            is not True
        ):
            raise QueueUnavailable("inbox source completeness authority or custody")

    try:
        archive = audit_inbox_retention(
            delivery, reader, authorize=authorize, _connection=connection
        )
        index_audit = _verify_partitioned_index_source(
            connection,
            index,
            namespace="inbox_retired_event",
            binding=inbox.binding,
            source_table="inbox_retired_event",
            source_column="event_key",
            expected_rows=archive["retired_payloads"],
        )
        check()
        connection.commit()
        return {
            **archive,
            "partitioned_index_audit": {
                **index_audit,
                "retention_cursor": archive["retention_cursor"],
                "retention_head_sha256": archive["retention_head_sha256"],
            },
            "partitioned_index_namespace": index_audit["namespace"],
            "partitioned_index_binding": index_audit["binding"],
            "partitioned_index_rows": index_audit["rows"],
            "partitioned_index_partition_counts": {
                f"{partition:02x}": index_audit["partition_rows"].get(partition, 0)
                for partition in range(256)
            },
            "partitioned_index_partition_roots_sha256": index_audit[
                "partition_roots_sha256"
            ],
            "partitioned_index_content_root_sha256": index_audit[
                "content_root_sha256"
            ],
            "partitioned_index_exact_set_match": True,
            "archive_to_partitioned_index": "verified",
            "production_retention_authorized": False,
        }
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()