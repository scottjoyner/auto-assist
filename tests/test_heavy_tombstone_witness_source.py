import hashlib
import sqlite3

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.heavy_archive_custody import open_custodied_reader
from assistx.heavy_graph_delivery import _canonical, _mac
from assistx.heavy_graph_retention import reclaim_archived_inbox_segment
from assistx.heavy_partitioned_tombstone import PartitionedExactTombstoneIndex
from assistx.heavy_staging_retention import reclaim_archived_staging_segment
from assistx.heavy_task_queue import QueueUnavailable
from assistx.heavy_tombstone_source_completeness import (
    audit_inbox_tombstone_source_completeness,
    audit_staging_tombstone_source_completeness,
)
from assistx.heavy_tombstone_witness import (
    PinnedWitnessKey,
    _content_root_sha256,
    build_successor_payload,
    publish_successor,
    verify_signed_receipt,
)
from assistx.heavy_tombstone_witness_source import (
    InboxWitnessSource,
    SourceCompletenessEnforcingWitness,
    StagingWitnessSource,
    WitnessSourceCompletenessGate,
)
from test_heavy_graph_archive import open_archive, setup as setup_archive
from test_heavy_graph_delivery import KEY as DELIVERY_KEY
from test_heavy_graph_inbox import KEY as INBOX_KEY
from test_heavy_task_queue import queue
from test_heavy_tombstone_source_completeness import migrate, substitute_one_index_key
from test_heavy_tombstone_witness import FakeWitness


def allow_all(*_args):
    return True


ALLOW_ALL = allow_all


ZERO = "0" * 64
KEY_EPOCH = "cd" * 32
REPLICA_RECEIPT = "56" * 32
ARCHIVE_KEY = b"z" * 32


def custody_for(tmp_path, archive, source):
    custody = tmp_path / "witness-custody"
    custody.mkdir(mode=0o700)
    anchor = archive.audit()
    payload = {
        "schema": "heavy-archive-anchor.v1",
        "source_binding": source.binding,
        "cursor": anchor["cursor"],
        "head": anchor["head"],
    }
    raw = _canonical(
        {"payload": payload, "mac": _mac(ARCHIVE_KEY, "heavy-archive-anchor.v1", payload)}
    ).encode()
    for name, value in (
        ("transport.key", source.key),
        ("archive.key", ARCHIVE_KEY),
        ("anchor.json", raw),
    ):
        path = custody / name
        path.write_bytes(value)
        path.chmod(0o600)
    return custody, hashlib.sha256(raw).hexdigest()


def witness_for(namespace, binding):
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    pinned = PinnedWitnessKey(
        key_id="source-completeness-test",
        public_key_bytes=public,
        fingerprint_sha256=hashlib.sha256(public).hexdigest(),
    )
    index = PartitionedExactTombstoneIndex(namespace)
    connection = sqlite3.connect(":memory:")
    connection.execute("BEGIN")
    index.bind(connection, binding=binding)
    audit = index.audit(connection)
    connection.close()
    genesis = {
        "schema": "heavy-tombstone-checkpoint.v3",
        "namespace": namespace,
        "binding": binding,
        "key_epoch": KEY_EPOCH,
        "sequence": 0,
        "previous_receipt_sha256": None,
        "partition_count": 256,
        "tombstone_count": 0,
        "partition_counts": {f"{i:02x}": 0 for i in range(256)},
        "partition_roots_sha256": audit["partition_roots_sha256"],
        "content_root_sha256": _content_root_sha256(
            namespace, binding, audit["partition_roots_sha256"]
        ),
        "archive_cursor": 0,
        "archive_head_sha256": ZERO,
        "retention_cursor": 0,
        "retention_head_sha256": ZERO,
        "replica_receipt_sha256": "12" * 32,
        "cold_manifest_generation": None,
        "cold_manifest_sha256": None,
    }
    backend = FakeWitness(private, pinned, genesis)
    current = verify_signed_receipt(backend.latest, pinned_key=pinned)
    return pinned, backend, current


def candidate_for(namespace, binding, report, current):
    index_audit = dict(report["partitioned_index_audit"])
    return build_successor_payload(
        current,
        namespace=namespace,
        binding=binding,
        key_epoch=KEY_EPOCH,
        index_audit=index_audit,
        archive_cursor=report["archive_cursor"],
        archive_head_sha256=report["archive_head_sha256"],
        replica_receipt_sha256=REPLICA_RECEIPT,
    )


def staging_fixture(tmp_path, queue):
    _, _, sink, root = setup_archive(queue)
    archive = open_archive(sink, root)
    archive.tick()
    custody, anchor_sha256 = custody_for(tmp_path, archive, sink)
    reader = open_custodied_reader(
        root,
        custody,
        source_binding=sink.binding,
        expected_anchor_sha256=anchor_sha256,
        authorize=ALLOW_ALL,
    )
    reclaim_archived_staging_segment(sink, reader, authorize=ALLOW_ALL)
    index, _ = migrate(sink.path, "staging_retired_node", sink.binding)
    report = audit_staging_tombstone_source_completeness(
        sink, reader, index, authorize=ALLOW_ALL
    )
    source = StagingWitnessSource(
        path=sink.path,
        binding=sink.binding,
        key=sink.key,
        archive_root=root,
        custody_root=custody,
        anchor_sha256=anchor_sha256,
        authorize_source=ALLOW_ALL,
        authorize_archive=ALLOW_ALL,
        authorize_audit=ALLOW_ALL,
    )
    return sink, source, report, index


def inbox_fixture(tmp_path, queue):
    inbox, delivery, sink, root = setup_archive(queue)
    archive = open_archive(sink, root)
    archive.tick()
    custody, anchor_sha256 = custody_for(tmp_path, archive, sink)
    reader = open_custodied_reader(
        root,
        custody,
        source_binding=delivery.binding,
        expected_anchor_sha256=anchor_sha256,
        authorize=ALLOW_ALL,
    )
    reclaim_archived_inbox_segment(delivery, reader, authorize=ALLOW_ALL)
    index, _ = migrate(inbox.path, "inbox_retired_event", inbox.binding)
    report = audit_inbox_tombstone_source_completeness(
        delivery, reader, index, authorize=ALLOW_ALL
    )
    source = InboxWitnessSource(
        path=inbox.path,
        source_id="source1",
        owner="a",
        inbox_key=INBOX_KEY,
        destination="graph-staging",
        delivery_key=DELIVERY_KEY,
        archive_root=root,
        custody_root=custody,
        anchor_sha256=anchor_sha256,
        authorize_inbox=ALLOW_ALL,
        authorize_delivery=ALLOW_ALL,
        authorize_archive=ALLOW_ALL,
        authorize_audit=ALLOW_ALL,
    )
    return inbox, source, report, index


def test_staging_witness_recomputes_source_before_durable_cas(tmp_path, queue):
    sink, source, report, _ = staging_fixture(tmp_path, queue)
    before = hashlib.sha256(sink.path.read_bytes()).hexdigest()
    pinned, backend, current = witness_for("staging_retired_node", sink.binding)
    candidate = candidate_for("staging_retired_node", sink.binding, report, current)
    gate = WitnessSourceCompletenessGate(staging=source)
    service = SourceCompletenessEnforcingWitness(backend, pinned_key=pinned, gate=gate)

    committed = publish_successor(service, candidate, pinned_key=pinned)

    assert committed.payload["sequence"] == 1
    assert committed.payload["tombstone_count"] == report["partitioned_index_rows"]
    assert backend.cas_calls == 1
    assert hashlib.sha256(sink.path.read_bytes()).hexdigest() == before


def test_inbox_witness_recomputes_source_before_durable_cas(tmp_path, queue):
    inbox, source, report, _ = inbox_fixture(tmp_path, queue)
    before = hashlib.sha256(inbox.path.read_bytes()).hexdigest()
    pinned, backend, current = witness_for("inbox_retired_event", inbox.binding)
    candidate = candidate_for("inbox_retired_event", inbox.binding, report, current)
    service = SourceCompletenessEnforcingWitness(
        backend,
        pinned_key=pinned,
        gate=WitnessSourceCompletenessGate(inbox=source),
    )

    committed = publish_successor(service, candidate, pinned_key=pinned)

    assert committed.payload["sequence"] == 1
    assert committed.payload["tombstone_count"] == report["partitioned_index_rows"]
    assert backend.cas_calls == 1
    assert hashlib.sha256(inbox.path.read_bytes()).hexdigest() == before


def test_inbox_witness_rejects_equal_count_index_substitution_before_cas(tmp_path, queue):
    inbox, source, report, index = inbox_fixture(tmp_path, queue)
    pinned, backend, current = witness_for("inbox_retired_event", inbox.binding)
    candidate = candidate_for("inbox_retired_event", inbox.binding, report, current)
    substitute_one_index_key(inbox.path, index)
    after_substitution = hashlib.sha256(inbox.path.read_bytes()).hexdigest()
    gate = WitnessSourceCompletenessGate(inbox=source)
    service = SourceCompletenessEnforcingWitness(backend, pinned_key=pinned, gate=gate)

    with pytest.raises(QueueUnavailable, match="exact-set mismatch"):
        publish_successor(service, candidate, pinned_key=pinned)

    assert backend.cas_calls == 0
    assert hashlib.sha256(inbox.path.read_bytes()).hexdigest() == after_substitution


def test_witness_gate_rejects_wrong_archive_anchor_before_cas(tmp_path, queue):
    sink, source, report, _ = staging_fixture(tmp_path, queue)
    pinned, backend, current = witness_for("staging_retired_node", sink.binding)
    candidate = candidate_for("staging_retired_node", sink.binding, report, current)
    wrong_source = StagingWitnessSource(
        path=source.path,
        binding=source.binding,
        key=source.key,
        archive_root=source.archive_root,
        custody_root=source.custody_root,
        anchor_sha256="00" * 32,
        authorize_source=ALLOW_ALL,
        authorize_archive=ALLOW_ALL,
        authorize_audit=ALLOW_ALL,
    )
    service = SourceCompletenessEnforcingWitness(
        backend,
        pinned_key=pinned,
        gate=WitnessSourceCompletenessGate(staging=wrong_source),
    )

    with pytest.raises(QueueUnavailable, match="anchor digest"):
        publish_successor(service, candidate, pinned_key=pinned)

    assert backend.cas_calls == 0