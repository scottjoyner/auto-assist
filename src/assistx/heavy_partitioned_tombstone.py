"""Exact, binding-scoped partitioned tombstone indexes.

Keys are already domain-separated HMAC-SHA256 digests. Their first byte
selects one of 256 independent WITHOUT ROWID B-trees in the same SQLite file.
A lookup probes exactly one B-tree: no Bloom-filter false positives and no
cross-database transaction boundary.
"""

import hashlib
import re
import sqlite3

from .heavy_task_queue import QueueUnavailable

_MANIFEST = "heavy_exact_tombstone_manifest"
_CATALOG = "heavy_exact_tombstone_partitions"
_PARTITIONS = 256
_KEY_BYTES = 32
_NAMESPACE = re.compile(r"[a-z][a-z0-9_]{0,27}\Z")
_BINDING = re.compile(r"[0-9a-f]{64}\Z")


class PartitionedExactTombstoneIndex:
    """Immutable exact membership index, partitioned by keyed digest prefix."""

    def __init__(self, namespace):
        if not isinstance(namespace, str) or not _NAMESPACE.fullmatch(namespace):
            raise ValueError("invalid tombstone index namespace")
        self.namespace = namespace
        self._validated_partitions = set()
        self._bound = False
        self._binding = None
        self._validated_connection = None
        self._validated_schema_version = None

    @staticmethod
    def _validate_key(key):
        if type(key) is not bytes or len(key) != _KEY_BYTES:
            raise ValueError("tombstone key must be a 32-byte HMAC digest")
        return key[0]

    def _table(self, partition):
        if type(partition) is not int or not 0 <= partition < _PARTITIONS:
            raise ValueError("invalid tombstone partition")
        return f"{self.namespace}_p{partition:02x}"

    @staticmethod
    def _require_no_triggers(connection, table):
        trigger = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name=? LIMIT 1",
            (table,),
        ).fetchone()
        if trigger is not None:
            raise QueueUnavailable("tombstone schema contains an unexpected trigger")

    @staticmethod
    def _validate_partition_schema(connection, table):
        columns = list(connection.execute(f"PRAGMA table_info({table})"))
        definition = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (table,),
        ).fetchone()
        normalized = definition[0].upper().replace(" ", "") if definition else ""
        if (
            len(columns) != 1
            or columns[0][1] != "key"
            or columns[0][2].upper() != "BLOB"
            or columns[0][3] != 1
            or columns[0][5] != 1
            or "WITHOUTROWID" not in normalized
            or "CHECK(LENGTH(KEY)=32)" not in normalized
        ):
            raise QueueUnavailable("partitioned tombstone schema mismatch")
        PartitionedExactTombstoneIndex._require_no_triggers(connection, table)

    @staticmethod
    def _validate_manifest_schema(connection):
        info = list(connection.execute(f"PRAGMA table_info({_MANIFEST})"))
        definition = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (_MANIFEST,),
        ).fetchone()
        normalized = definition[0].upper().replace(" ", "") if definition else ""
        if (
            [(row[1], row[2].upper(), row[5]) for row in info]
            != [
                ("namespace", "TEXT", 1),
                ("schema_version", "INTEGER", 0),
                ("partition_count", "INTEGER", 0),
                ("key_bytes", "INTEGER", 0),
                ("binding", "TEXT", 0),
            ]
            or "WITHOUTROWID" not in normalized
            or "CHECK(SCHEMA_VERSION=1)" not in normalized
            or "CHECK(PARTITION_COUNT=256)" not in normalized
            or "CHECK(KEY_BYTES=32)" not in normalized
            or "CHECK(LENGTH(BINDING)=64)" not in normalized
        ):
            raise QueueUnavailable("tombstone manifest schema mismatch")
        PartitionedExactTombstoneIndex._require_no_triggers(connection, _MANIFEST)

    @staticmethod
    def _validate_catalog_schema(connection):
        info = list(connection.execute(f"PRAGMA table_info({_CATALOG})"))
        definition = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name=?",
            (_CATALOG,),
        ).fetchone()
        normalized = definition[0].upper().replace(" ", "") if definition else ""
        if (
            [(row[1], row[2].upper(), row[5]) for row in info]
            != [("namespace", "TEXT", 1), ("partition", "INTEGER", 2)]
            or "WITHOUTROWID" not in normalized
            or "CHECK(PARTITIONBETWEEN0AND255)" not in normalized
        ):
            raise QueueUnavailable("tombstone partition catalog schema mismatch")
        PartitionedExactTombstoneIndex._require_no_triggers(connection, _CATALOG)

    def attach_readonly(self, connection, *, binding):
        """Attach to an existing index without DDL, inserts, or schema repair."""
        if (
            not connection.in_transaction
            or connection.execute("PRAGMA query_only").fetchone()[0] != 1
        ):
            raise QueueUnavailable("read-only tombstone attachment requires a query-only snapshot")
        if not isinstance(binding, str) or not _BINDING.fullmatch(binding):
            raise ValueError("invalid tombstone index binding")
        self._validate_manifest_schema(connection)
        self._validate_catalog_schema(connection)
        expected = (1, _PARTITIONS, _KEY_BYTES, binding)
        row = connection.execute(
            f"SELECT schema_version,partition_count,key_bytes,binding FROM {_MANIFEST} WHERE namespace=?",
            (self.namespace,),
        ).fetchone()
        if row is None or tuple(row) != expected:
            raise QueueUnavailable("read-only tombstone index binding or partition mismatch")
        self._binding = binding
        self._bound = True
        self._validated_connection = None
        self._validated_schema_version = None
        self._ensure_bound_connection(connection)
        return self

    def bind(self, connection, *, binding):
        """Create or validate the binding manifest and physical partition catalog."""
        if not connection.in_transaction:
            raise QueueUnavailable("tombstone binding requires an enclosing transaction")
        if not isinstance(binding, str) or not _BINDING.fullmatch(binding):
            raise ValueError("invalid tombstone index binding")
        connection.execute(
            f"CREATE TABLE IF NOT EXISTS {_MANIFEST} ("
            "namespace TEXT PRIMARY KEY, "
            "schema_version INTEGER NOT NULL CHECK(schema_version=1), "
            "partition_count INTEGER NOT NULL CHECK(partition_count=256), "
            "key_bytes INTEGER NOT NULL CHECK(key_bytes=32), "
            "binding TEXT NOT NULL CHECK(length(binding)=64)) WITHOUT ROWID"
        )
        self._validate_manifest_schema(connection)
        connection.execute(
            f"CREATE TABLE IF NOT EXISTS {_CATALOG} ("
            "namespace TEXT NOT NULL, partition INTEGER NOT NULL "
            "CHECK(partition BETWEEN 0 AND 255), "
            "PRIMARY KEY(namespace,partition)) WITHOUT ROWID"
        )
        self._validate_catalog_schema(connection)
        expected = (1, _PARTITIONS, _KEY_BYTES, binding)
        row = connection.execute(
            f"SELECT schema_version,partition_count,key_bytes,binding FROM {_MANIFEST} WHERE namespace=?",
            (self.namespace,),
        ).fetchone()
        if row is None:
            connection.execute(
                f"INSERT INTO {_MANIFEST} VALUES(?,?,?,?,?)",
                (self.namespace, *expected),
            )
        elif tuple(row) != expected:
            raise QueueUnavailable("tombstone index binding or partition mismatch")
        self._binding = binding
        self._bound = True
        self._validated_connection = None
        self._validated_schema_version = None
        self._ensure_bound_connection(connection)

    def _discover_partitions(self, connection):
        prefix = self.namespace + "_p"
        names = connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name GLOB ?",
            (prefix + "*",),
        ).fetchall()
        discovered = set()
        for (table,) in names:
            suffix = table[len(prefix) :]
            if len(suffix) != 2 or not re.fullmatch(r"[0-9a-f]{2}", suffix):
                raise QueueUnavailable("unexpected tombstone partition table")
            partition = int(suffix, 16)
            self._validate_partition_schema(connection, table)
            discovered.add(partition)
        catalog = {
            row[0]
            for row in connection.execute(
                f"SELECT partition FROM {_CATALOG} WHERE namespace=?",
                (self.namespace,),
            )
        }
        if discovered != catalog:
            raise QueueUnavailable("tombstone partition catalog disagreement")
        self._validated_partitions = discovered
        return discovered

    def _require_bound(self):
        if not self._bound or self._binding is None:
            raise QueueUnavailable("tombstone index has not been bound")

    def _ensure_bound_connection(self, connection, *, check_manifest=True):
        """Revalidate binding and schemas when the connection or schema changes."""
        self._require_bound()
        schema_version = connection.execute("PRAGMA schema_version").fetchone()[0]
        if connection is not self._validated_connection or schema_version != self._validated_schema_version:
            self._validate_manifest_schema(connection)
            self._validate_catalog_schema(connection)
            self._discover_partitions(connection)
            self._validated_connection = connection
            self._validated_schema_version = schema_version
        if check_manifest:
            row = connection.execute(
                f"SELECT schema_version,partition_count,key_bytes,binding FROM {_MANIFEST} WHERE namespace=?",
                (self.namespace,),
            ).fetchone()
            if row is None or tuple(row) != (1, _PARTITIONS, _KEY_BYTES, self._binding):
                raise QueueUnavailable("tombstone index binding or partition mismatch")

    def _ensure_partition(self, connection, partition, known_partitions):
        table = self._table(partition)
        if partition not in known_partitions:
            connection.execute(f"CREATE TABLE {table} (key BLOB PRIMARY KEY CHECK(length(key)=32)) WITHOUT ROWID")
            connection.execute(
                f"INSERT INTO {_CATALOG}(namespace,partition) VALUES(?,?)",
                (self.namespace, partition),
            )
            self._validate_partition_schema(connection, table)
            known_partitions.add(partition)
            self._validated_partitions.add(partition)
        return table

    def contains(self, connection, key):
        """Return exact membership; probe only the key's one partition."""
        self._ensure_bound_connection(connection, check_manifest=False)
        partition = self._validate_key(key)
        table = self._table(partition)
        metadata = connection.execute(
            f"SELECT "
            f"(SELECT schema_version FROM {_MANIFEST} WHERE namespace=?), "
            f"(SELECT partition_count FROM {_MANIFEST} WHERE namespace=?), "
            f"(SELECT key_bytes FROM {_MANIFEST} WHERE namespace=?), "
            f"(SELECT binding FROM {_MANIFEST} WHERE namespace=?), "
            f"EXISTS(SELECT 1 FROM {_CATALOG} WHERE namespace=? AND partition=?), "
            "EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?)",
            (self.namespace, self.namespace, self.namespace, self.namespace, self.namespace, partition, table),
        ).fetchone()
        if tuple(metadata[:4]) != (1, _PARTITIONS, _KEY_BYTES, self._binding):
            raise QueueUnavailable("tombstone index binding or partition mismatch")
        catalogued, exists = metadata[4:]
        if bool(catalogued) != bool(exists):
            raise QueueUnavailable("tombstone partition catalog disagreement")
        if not exists:
            return False
        if partition not in self._validated_partitions:
            self._validate_partition_schema(connection, table)
            self._validated_partitions.add(partition)
        try:
            return (
                connection.execute(
                    f"SELECT 1 FROM {table} WHERE key=?",
                    (key,),
                ).fetchone()
                is not None
            )
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc).lower():
                raise
            catalogued, exists = connection.execute(
                f"SELECT EXISTS(SELECT 1 FROM {_CATALOG} "
                "WHERE namespace=? AND partition=?), "
                "EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name=?)",
                (self.namespace, partition, table),
            ).fetchone()
            if catalogued or exists:
                raise QueueUnavailable("committed tombstone partition disappeared") from exc
            self._validated_partitions.discard(partition)
            return False

    def insert(self, connection, key):
        self.insert_many(connection, (key,))
        return True

    def insert_many(self, connection, keys, *, batch_size=4096):
        """Insert exact keys in bounded batches grouped by physical partition."""
        self._ensure_bound_connection(connection)
        if type(batch_size) is not int or not 1 <= batch_size <= 65536:
            raise ValueError("invalid tombstone insert batch size")
        if not connection.in_transaction:
            raise QueueUnavailable("tombstone inserts require an enclosing transaction")
        known_partitions = self._discover_partitions(connection)
        grouped = {}
        pending = 0
        inserted = 0

        def flush():
            nonlocal inserted, pending
            for partition in sorted(grouped):
                values = grouped[partition]
                table = self._ensure_partition(connection, partition, known_partitions)
                try:
                    connection.executemany(
                        f"INSERT INTO {table}(key) VALUES(?)",
                        values,
                    )
                except sqlite3.IntegrityError as exc:
                    raise QueueUnavailable("duplicate tombstone key") from exc
                inserted += len(values)
            grouped.clear()
            pending = 0

        for key in keys:
            partition = self._validate_key(key)
            grouped.setdefault(partition, []).append((key,))
            pending += 1
            if pending >= batch_size:
                flush()
        if pending:
            flush()
        return inserted

    def partition_counts(self, connection):
        self._ensure_bound_connection(connection)
        partitions = self._discover_partitions(connection)
        return {
            partition: connection.execute(f"SELECT count(*) FROM {self._table(partition)}").fetchone()[0]
            for partition in sorted(partitions)
        }

    def count(self, connection):
        return sum(self.partition_counts(connection).values())

    def iter_keys(self, connection):
        """Stream keys in deterministic partition order without loading the index."""
        self._ensure_bound_connection(connection)
        partitions = self._discover_partitions(connection)
        for partition in sorted(partitions):
            table = self._table(partition)
            cursor = connection.execute(f"SELECT key FROM {table} ORDER BY key")
            for (key,) in cursor:
                yield key

    def audit(self, connection, *, expected_count=None):
        """Verify placement and return a deterministic, non-authenticating content root.

        The root is suitable for inclusion in a separately authenticated,
        monotonic receipt. It does not itself prevent rollback or prove that an
        external receipt is the latest authorized one.
        """
        self._ensure_bound_connection(connection)
        counts = self.partition_counts(connection)
        total = 0
        partition_roots = {}
        root = hashlib.sha256()
        root.update(b"heavy-exact-tombstone-index-root.v1\0")
        root.update(self.namespace.encode("ascii"))
        root.update(bytes.fromhex(self._binding))
        root.update(_PARTITIONS.to_bytes(2, "big"))

        for partition in range(_PARTITIONS):
            partition_hash = hashlib.sha256()
            partition_hash.update(b"heavy-exact-tombstone-partition.v1\0")
            partition_hash.update(self.namespace.encode("ascii"))
            partition_hash.update(bytes.fromhex(self._binding))
            partition_hash.update(bytes((partition,)))
            expected = counts.get(partition, 0)
            seen = 0
            if expected:
                table = self._table(partition)
                for (key,) in connection.execute(f"SELECT key FROM {table} ORDER BY key"):
                    if type(key) is not bytes or len(key) != _KEY_BYTES or key[0] != partition:
                        raise QueueUnavailable("tombstone key stored in wrong partition")
                    partition_hash.update(key)
                    seen += 1
            if seen != expected:
                raise QueueUnavailable("tombstone partition cardinality mismatch")
            digest = partition_hash.digest()
            partition_roots[f"{partition:02x}"] = digest.hex()
            root.update(bytes((partition,)))
            root.update(digest)
            total += seen

        if expected_count is not None and (type(expected_count) is not int or expected_count != total):
            raise QueueUnavailable("tombstone index total cardinality mismatch")
        return {
            "status": "verified",
            "namespace": self.namespace,
            "binding": self._binding,
            "partition_count": _PARTITIONS,
            "active_partitions": len(counts),
            "rows": total,
            "key_payload_bytes": total * _KEY_BYTES,
            "partition_rows": counts,
            "content_root_sha256": root.hexdigest(),
            "partition_roots_sha256": partition_roots,
            "root_authentic": False,
            "external_monotonic_anchor": False,
            "exact": True,
            "false_positive_possible": False,
        }