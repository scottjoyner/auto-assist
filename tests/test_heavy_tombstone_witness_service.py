import hashlib
import json
import os
import sqlite3
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.heavy_archive_custody import open_custodied_reader
from assistx.heavy_cold_tombstone import compact_partitioned_index_to_cold
from assistx.heavy_cold_tombstone_replica import replicate_cold_snapshot
from assistx.heavy_graph_delivery import _canonical as delivery_canonical, _mac
from assistx.heavy_graph_inbox import _FINAL_STATUSES
from assistx.heavy_partitioned_tombstone import PartitionedExactTombstoneIndex
from assistx.heavy_task_queue import QueueUnavailable
from assistx.heavy_tombstone_witness import (
    PinnedWitnessKey,
    build_successor_payload,
    verify_signed_receipt,
)
from assistx.heavy_tombstone_witness_service import SQLiteInboxCheckpointWitness
from test_heavy_graph_archive import setup as setup_archive, open_archive
from test_heavy_task_queue import ALLOW, queue

KEY_EPOCH = "cd" * 32
ZERO = "0" * 64


def _write_private(path: Path, raw: bytes | str):
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    path.write_bytes(raw)
    path.chmod(0o600)


def _service_roots(tmp_path, queue, namespace="inbox_retired_event"):
    inbox, delivery, sink, archive_root = setup_archive(queue)
    archive = open_archive(sink, archive_root)
    while archive.tick()["status"] != "idle":
        pass
    anchor = archive.audit()

    archive_custody = tmp_path / "archive-custody"
    inbox_custody = tmp_path / "inbox-custody"
    state_root = tmp_path / "witness-state"
    signing_root = tmp_path / "witness-signing"
    scratch_root = tmp_path / "witness-scratch"
    replica_root = tmp_path / "replica-root"
    for root in (
        archive_custody,
        inbox_custody,
        state_root,
        signing_root,
        scratch_root,
        replica_root,
    ):
        root.mkdir(mode=0o700)

    archive_key = b"z" * 32
    _write_private(archive_custody / "transport.key", sink.key)
    _write_private(archive_custody / "archive.key", archive_key)
    anchor_payload = {
        "schema": "heavy-archive-anchor.v1",
        "source_binding": sink.binding,
        "cursor": anchor["cursor"],
        "head": anchor["head"],
    }
    anchor_envelope = {
        "payload": anchor_payload,
        "mac": _mac(archive_key, "heavy-archive-anchor.v1", anchor_payload),
    }
    anchor_raw = delivery_canonical(anchor_envelope).encode("utf-8")
    _write_private(archive_custody / "anchor.json", anchor_raw)

    _write_private(inbox_custody / "inbox.key", inbox.key)
    inbox_identity = {
        "schema": "heavy-inbox-custody.v1",
        "source_id": "source1",
        "owner": "a",
        "binding": inbox.binding,
        "key_epoch": KEY_EPOCH,
    }
    _write_private(
        inbox_custody / "inbox.identity.json",
        delivery_canonical(inbox_identity),
    )

    private_key = Ed25519PrivateKey.generate()
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    signing_key_path = signing_root / "witness-signing.key"
    _write_private(
        signing_key_path,
        private_key.private_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PrivateFormat.Raw,
            encryption_algorithm=serialization.NoEncryption(),
        ),
    )
    pinned = PinnedWitnessKey(
        key_id="test-witness-service",
        public_key_bytes=public_bytes,
        fingerprint_sha256=hashlib.sha256(public_bytes).hexdigest(),
    )

    service = SQLiteInboxCheckpointWitness(
        state_root=state_root,
        signing_key_root=signing_root,
        signing_key_path=signing_key_path,
        pinned_key=pinned,
        namespace=namespace,
        inbox_binding=inbox.binding,
        key_epoch=KEY_EPOCH,
        archive_root=archive_root,
        archive_custody_root=archive_custody,
        archive_anchor_sha256=hashlib.sha256(anchor_raw).hexdigest(),
        archive_source_binding=sink.binding,
        authorize_archive=lambda binding: binding == sink.binding,
        inbox_custody_root=inbox_custody,
        authorize_inbox=lambda source_id, owner, binding: (
            source_id == "source1" and owner == "a" and binding == inbox.binding
        ),
        delivery_destination=delivery.destination,
        replica_root=replica_root,
        scratch_root=scratch_root,
        max_keys=1000,
        max_replica_bytes=10_000_000,
        authorize_genesis=lambda payload, replica_id: True,
    )
    return {
        "service": service,
        "private_key": private_key,
        "pinned": pinned,
        "inbox": inbox,
        "delivery": delivery,
        "sink": sink,
        "archive_root": archive_root,
        "archive_anchor": anchor,
        "replica_root": replica_root,
        "scratch_root": scratch_root,
        "state_root": state_root,
        "key_epoch": KEY_EPOCH,
    }


def _make_snapshot_and_payload(tmp_path, context, namespace="inbox_retired_event"):
    inbox = context["inbox"]
    sink = context["sink"]
    anchor = context["archive_anchor"]
    archive_reader = context["service"]._open_archive_reader()
    events = [
        event
        for batches in archive_reader.segments()
        for batch in batches
        for event in batch["payload"]["events"]
    ]
    if namespace == "inbox_retired_event":
        keys = [inbox._retired_event_key(event["event_id"]) for event in events]
    else:
        keys = [
            inbox._task_key(event["task_ref"])
            for event in events
            if event["status"] in _FINAL_STATUSES
        ]

    connection = sqlite3.connect(tmp_path / f"{namespace}.sqlite")
    try:
        index = PartitionedExactTombstoneIndex(namespace)
        connection.execute("BEGIN")
        index.bind(connection, binding=inbox.binding)
        index.insert_many(connection, keys)
        cold = compact_partitioned_index_to_cold(
            tmp_path / f"cold-{namespace}",
            index,
            connection,
            key_epoch=context["key_epoch"],
        )
        connection.commit()
    finally:
        connection.close()

    replica = replicate_cold_snapshot(
        cold.root,
        context["replica_root"],
        namespace=namespace,
        binding=inbox.binding,
        key_epoch=context["key_epoch"],
    )
    audit = cold.audit()
    payload = {
        "schema": "heavy-tombstone-checkpoint.v3",
        "namespace": namespace,
        "binding": inbox.binding,
        "key_epoch": context["key_epoch"],
        "sequence": 0,
        "previous_receipt_sha256": None,
        "partition_count": 256,
        "tombstone_count": audit["rows"],
        "partition_counts": {
            f"{partition:02x}": audit["partition_rows"].get(partition, 0)
            for partition in range(256)
        },
        "partition_roots_sha256": audit["partition_roots_sha256"],
        "content_root_sha256": audit["content_root_sha256"],
        "archive_cursor": anchor["cursor"],
        "archive_head_sha256": anchor["head"],
        "retention_cursor": anchor["cursor"],
        "retention_head_sha256": anchor["head"],
        "replica_receipt_sha256": replica.receipt_sha256,
        "cold_manifest_generation": replica.manifest_generation,
        "cold_manifest_sha256": replica.manifest_sha256,
    }
    return cold, replica, payload


@pytest.mark.parametrize(
    "namespace", ["inbox_retired_event", "inbox_retired_task"]
)
def test_witness_enrolls_verified_genesis_and_durably_advances_successor(
    tmp_path, queue, namespace
):
    context = _service_roots(tmp_path, queue, namespace=namespace)
    cold, replica, genesis = _make_snapshot_and_payload(
        tmp_path, context, namespace=namespace
    )
    service = context["service"]

    genesis_raw = service.enroll_genesis(genesis, replica_id=replica.replica_id)
    verified_genesis = verify_signed_receipt(
        genesis_raw, pinned_key=context["pinned"]
    )
    assert verified_genesis.payload["sequence"] == 0
    assert service.read_latest() == genesis_raw

    audit = dict(
        cold.audit(),
        retention_cursor=genesis["retention_cursor"],
        retention_head_sha256=genesis["retention_head_sha256"],
    )
    successor = build_successor_payload(
        verified_genesis,
        namespace=genesis["namespace"],
        binding=genesis["binding"],
        key_epoch=genesis["key_epoch"],
        index_audit=audit,
        archive_cursor=genesis["archive_cursor"],
        archive_head_sha256=genesis["archive_head_sha256"],
        replica_receipt_sha256=replica.receipt_sha256,
    )
    from assistx.heavy_tombstone_witness import publish_successor

    committed = publish_successor(
        service,
        successor,
        pinned_key=context["pinned"],
        replica_id=replica.replica_id,
    )
    assert committed.payload["sequence"] == 1
    assert committed.payload["previous_receipt_sha256"] == verified_genesis.digest_sha256
    assert service.read_latest() == committed.raw

    with sqlite3.connect(service.db_path) as connection:
        assert connection.execute("SELECT count(*) FROM witness_receipt").fetchone()[0] == 2
        assert connection.execute("SELECT sequence FROM witness_head").fetchone()[0] == 1


def test_witness_rejects_wrong_replica_locator_without_advancing_head(tmp_path, queue):
    context = _service_roots(tmp_path, queue)
    cold, replica, genesis = _make_snapshot_and_payload(tmp_path, context)
    service = context["service"]
    genesis_raw = service.enroll_genesis(genesis, replica_id=replica.replica_id)
    current = verify_signed_receipt(genesis_raw, pinned_key=context["pinned"])
    audit = dict(
        cold.audit(),
        retention_cursor=genesis["retention_cursor"],
        retention_head_sha256=genesis["retention_head_sha256"],
    )
    successor = build_successor_payload(
        current,
        namespace=genesis["namespace"],
        binding=genesis["binding"],
        key_epoch=genesis["key_epoch"],
        index_audit=audit,
        archive_cursor=genesis["archive_cursor"],
        archive_head_sha256=genesis["archive_head_sha256"],
        replica_receipt_sha256=replica.receipt_sha256,
    )
    from assistx.heavy_tombstone_witness import publish_successor

    with pytest.raises(QueueUnavailable, match="CAS outcome unknown"):
        publish_successor(
            service,
            successor,
            pinned_key=context["pinned"],
            replica_id="f" * 32,
        )
    assert service.read_latest() == genesis_raw
    with sqlite3.connect(service.db_path) as connection:
        assert connection.execute("SELECT count(*) FROM witness_receipt").fetchone()[0] == 1


def test_witness_genesis_requires_out_of_band_custodian_approval(tmp_path, queue):
    context = _service_roots(tmp_path, queue)
    _, replica, genesis = _make_snapshot_and_payload(tmp_path, context)
    service = context["service"]
    service.authorize_genesis = lambda payload, replica_id: False
    with pytest.raises(QueueUnavailable, match="unauthorized"):
        service.enroll_genesis(genesis, replica_id=replica.replica_id)
    assert service.read_latest() is None


def test_witness_fails_closed_when_receipt_history_is_truncated(tmp_path, queue):
    context = _service_roots(tmp_path, queue)
    _, replica, genesis = _make_snapshot_and_payload(tmp_path, context)
    service = context["service"]
    service.enroll_genesis(genesis, replica_id=replica.replica_id)
    with sqlite3.connect(service.db_path) as connection:
        connection.execute("DELETE FROM witness_receipt WHERE sequence=0")
    with pytest.raises(QueueUnavailable, match="history is incomplete"):
        service.read_latest()



def _successor_for(service, context, cold, replica, genesis, genesis_raw):
    current = verify_signed_receipt(genesis_raw, pinned_key=context["pinned"])
    audit = dict(
        cold.audit(),
        retention_cursor=genesis["retention_cursor"],
        retention_head_sha256=genesis["retention_head_sha256"],
    )
    return build_successor_payload(
        current,
        namespace=genesis["namespace"],
        binding=genesis["binding"],
        key_epoch=genesis["key_epoch"],
        index_audit=audit,
        archive_cursor=genesis["archive_cursor"],
        archive_head_sha256=genesis["archive_head_sha256"],
        replica_receipt_sha256=replica.receipt_sha256,
    )


def test_witness_rejects_replayed_expected_head_after_first_cas(tmp_path, queue):
    context = _service_roots(tmp_path, queue)
    cold, replica, genesis = _make_snapshot_and_payload(tmp_path, context)
    service = context["service"]
    genesis_raw = service.enroll_genesis(genesis, replica_id=replica.replica_id)
    current = verify_signed_receipt(genesis_raw, pinned_key=context["pinned"])
    successor = _successor_for(
        service, context, cold, replica, genesis, genesis_raw
    )

    committed_raw = service.compare_and_swap(
        expected_sequence=0,
        expected_receipt_sha256=current.digest_sha256,
        payload=successor,
        replica_id=replica.replica_id,
    )
    assert verify_signed_receipt(
        committed_raw, pinned_key=context["pinned"]
    ).payload["sequence"] == 1

    with pytest.raises(QueueUnavailable, match="expected head is stale"):
        service.compare_and_swap(
            expected_sequence=0,
            expected_receipt_sha256=current.digest_sha256,
            payload=successor,
            replica_id=replica.replica_id,
        )
    assert verify_signed_receipt(
        service.read_latest(), pinned_key=context["pinned"]
    ).payload["sequence"] == 1


def test_witness_ambiguous_commit_requires_read_latest_not_retry(tmp_path, queue):
    context = _service_roots(tmp_path, queue)
    cold, replica, genesis = _make_snapshot_and_payload(tmp_path, context)
    service = context["service"]
    genesis_raw = service.enroll_genesis(genesis, replica_id=replica.replica_id)
    successor = _successor_for(
        service, context, cold, replica, genesis, genesis_raw
    )
    original_persist = service._persist_receipt
    calls = []

    def commit_then_lose_ack(*args, **kwargs):
        calls.append(1)
        original_persist(*args, **kwargs)
        raise TimeoutError("simulated lost witness acknowledgement")

    service._persist_receipt = commit_then_lose_ack
    from assistx.heavy_tombstone_witness import publish_successor

    with pytest.raises(QueueUnavailable, match="outcome unknown"):
        publish_successor(
            service,
            successor,
            pinned_key=context["pinned"],
            replica_id=replica.replica_id,
        )
    assert len(calls) == 1
    latest = verify_signed_receipt(
        service.read_latest(), pinned_key=context["pinned"]
    )
    assert latest.payload["sequence"] == 1
