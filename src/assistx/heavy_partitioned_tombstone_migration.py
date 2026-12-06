"""Non-destructive shadow migration for synthetic graph-retention tombstones.

The source exact index remains authoritative. This helper copies its HMAC keys
into a partitioned side index in the same SQLite transaction, then streams an
exact set comparison. It never deletes or rewrites the source table.
"""

from itertools import zip_longest

from .heavy_partitioned_tombstone import PartitionedExactTombstoneIndex
from .heavy_task_queue import QueueUnavailable

_SOURCES = {
    "inbox_retired_event": ("event_key", "inbox_retired_event"),
    "staging_retired_node": ("node_key", "staging_retired_node"),
}
_SAVEPOINT = "heavy_tombstone_shadow_migration"


def shadow_copy_retired_tombstones(
    connection,
    *,
    source_table,
    index,
    binding,
    authorize,
    synthetic_only=False,
    batch_size=4096,
):
    """Copy one known synthetic source table into a partitioned exact index.

    Caller owns the outer transaction. A private savepoint makes the shadow
    copy atomic even when the caller catches a migration exception. The
    original monolithic source table remains untouched and authoritative.
    """
    if not connection.in_transaction:
        raise QueueUnavailable("tombstone shadow migration requires an enclosing transaction")
    if synthetic_only is not True:
        raise QueueUnavailable("partitioned tombstone migration is synthetic-only")
    if not callable(authorize) or authorize(binding, source_table) is not True:
        raise QueueUnavailable("tombstone shadow migration not authorized")
    if source_table not in _SOURCES or not isinstance(index, PartitionedExactTombstoneIndex):
        raise QueueUnavailable("unsupported tombstone migration source")
    column, namespace = _SOURCES[source_table]
    if index.namespace != namespace:
        raise QueueUnavailable("tombstone migration namespace mismatch")
    if type(batch_size) is not int or not 1 <= batch_size <= 65536:
        raise ValueError("invalid tombstone migration batch size")

    info = list(connection.execute(f"PRAGMA table_info({source_table})"))
    definition = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
        (source_table,),
    ).fetchone()
    normalized = definition[0].upper().replace(" ", "") if definition else ""
    trigger = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='trigger' AND tbl_name=? LIMIT 1",
        (source_table,),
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
        raise QueueUnavailable("source tombstone schema mismatch")

    def check_authority():
        if authorize(binding, source_table) is not True:
            raise QueueUnavailable("tombstone shadow migration authority revoked")

    connection.execute(f"SAVEPOINT {_SAVEPOINT}")
    try:
        index.bind(connection, binding=binding)
        source_count = connection.execute(f"SELECT count(*) FROM {source_table}").fetchone()[0]
        existing_count = index.count(connection)
        inserted = 0
        if existing_count == 0:
            cursor = connection.execute(f"SELECT {column} FROM {source_table} ORDER BY {column}")
            try:
                while True:
                    check_authority()
                    rows = cursor.fetchmany(batch_size)
                    if not rows:
                        break
                    keys = [row[0] for row in rows]
                    if any(type(key) is not bytes or len(key) != 32 for key in keys):
                        raise QueueUnavailable("source tombstone key invalid")
                    inserted += index.insert_many(connection, keys, batch_size=batch_size)
            finally:
                cursor.close()
        elif existing_count != source_count:
            raise QueueUnavailable("partitioned tombstone destination is partial")

        check_authority()
        audit = index.audit(connection, expected_count=source_count)
        sentinel = object()
        source = (row[0] for row in connection.execute(f"SELECT {column} FROM {source_table} ORDER BY {column}"))
        for number, (source_key, partitioned_key) in enumerate(
            zip_longest(source, index.iter_keys(connection), fillvalue=sentinel),
            1,
        ):
            if (
                source_key is sentinel
                or partitioned_key is sentinel
                or type(source_key) is not bytes
                or source_key != partitioned_key
            ):
                raise QueueUnavailable("partitioned tombstone exact-set mismatch")
            if number % batch_size == 0:
                check_authority()

        check_authority()
        result = {
            "status": "copied" if inserted else "already_current",
            "source_table": source_table,
            "index_namespace": index.namespace,
            "source_rows": source_count,
            "inserted_rows": inserted,
            "index_rows": audit["rows"],
            "active_partitions": audit["active_partitions"],
            "partition_count": audit["partition_count"],
            "content_root_sha256": audit["content_root_sha256"],
            "root_authentic": audit["root_authentic"],
            "external_monotonic_anchor": audit["external_monotonic_anchor"],
            "exact_set_match": True,
            "source_preserved": True,
            "synthetic_only": True,
            "production_deletion_performed": False,
        }
        connection.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")
        return result
    except BaseException:
        try:
            connection.execute(f"ROLLBACK TO SAVEPOINT {_SAVEPOINT}")
        finally:
            connection.execute(f"RELEASE SAVEPOINT {_SAVEPOINT}")
        raise
