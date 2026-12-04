import base64
import hashlib
import json
import sqlite3

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.heavy_partitioned_tombstone import PartitionedExactTombstoneIndex
from assistx.heavy_archive_custody import open_custodied_reader
from assistx.heavy_graph_delivery import _mac
from test_heavy_graph_archive import setup as setup_archive, open_archive
from test_heavy_task_queue import ALLOW, queue
from assistx.heavy_tombstone_continuity import (
    verify_and_build_replica_successor,
    verify_and_build_replica_successor_from_custodied_archive,
    verify_staging_archive_projection,
)
from assistx.heavy_cold_tombstone import compact_partitioned_index_to_cold
from assistx.heavy_cold_tombstone_replica import replicate_cold_snapshot
from assistx.heavy_task_queue import QueueUnavailable
from assistx.heavy_tombstone_witness import (
    PinnedWitnessKey,
    _canonical,
    _content_root_sha256,
    _validate_successor,
    build_successor_payload,
    build_successor_payload_from_verified_replica,
    publish_successor,
    verify_index_audit_matches_receipt,
    verify_local_checkpoint_is_latest,
    verify_signed_receipt,
)

NAMESPACE = "inbox_retired_event"
BINDING = "ab" * 32
KEY_EPOCH = "cd" * 32
ARCHIVE_HEAD = "ef" * 32
REPLICA_RECEIPT = "12" * 32
ZERO = "0" * 64


def audit_for(keys):
    counts = {f"{i:02x}": 0 for i in range(256)}
    groups = {i: [] for i in range(256)}
    for key in keys:
        assert len(key) == 32
        groups[key[0]].append(key)
        counts[f"{key[0]:02x}"] += 1
    roots = {}
    for partition in range(256):
        digest = hashlib.sha256()
        digest.update(b"heavy-exact-tombstone-partition.v1\0")
        digest.update(NAMESPACE.encode("ascii"))
        digest.update(bytes.fromhex(BINDING))
        digest.update(bytes((partition,)))
        for key in sorted(groups[partition]):
            digest.update(key)
        roots[f"{partition:02x}"] = digest.hexdigest()
    return {
        "status": "verified",
        "namespace": NAMESPACE,
        "binding": BINDING,
        "partition_count": 256,
        "active_partitions": sum(value > 0 for value in counts.values()),
        "rows": len(keys),
        "partition_rows": {
            i: value for i, value in enumerate(counts.values()) if value
        },
        "partition_roots_sha256": roots,
        "content_root_sha256": _content_root_sha256(NAMESPACE, BINDING, roots),
        "root_authentic": False,
        "external_monotonic_anchor": False,
        "exact": True,
        "false_positive_possible": False,
        "retention_cursor": len(keys),
        "retention_head_sha256": (
            ZERO
            if not keys
            else hashlib.sha256(
                b"synthetic-retention-head.v1\\0" + b"".join(sorted(keys))
            ).hexdigest()
        ),
    }


def with_retention_boundary(audit, *, cursor=None, head=None):
    if cursor is None:
        cursor = audit["rows"]
    if head is None:
        head = (
            ZERO
            if cursor == 0
            else hashlib.sha256(
                b"synthetic-retention-head.v1\\0"
                + str(cursor).encode("ascii")
                + bytes.fromhex(audit["content_root_sha256"])
            ).hexdigest()
        )
    audit["retention_cursor"] = cursor
    audit["retention_head_sha256"] = head
    return audit


def payload_from_audit(audit, *, sequence=0, previous=None, archive_cursor=None):
    if archive_cursor is None:
        archive_cursor = audit["retention_cursor"]
    return {
        "schema": "heavy-tombstone-checkpoint.v3",
        "namespace": NAMESPACE,
        "binding": BINDING,
        "key_epoch": KEY_EPOCH,
        "sequence": sequence,
        "previous_receipt_sha256": previous,
        "partition_count": 256,
        "tombstone_count": audit["rows"],
        "partition_counts": {
            f"{i:02x}": audit["partition_rows"].get(i, 0) for i in range(256)
        },
        "partition_roots_sha256": audit["partition_roots_sha256"],
        "content_root_sha256": audit["content_root_sha256"],
        "archive_cursor": archive_cursor,
        "archive_head_sha256": ZERO if archive_cursor == 0 else ARCHIVE_HEAD,
        "retention_cursor": audit["retention_cursor"],
        "retention_head_sha256": audit["retention_head_sha256"],
        "replica_receipt_sha256": REPLICA_RECEIPT,
        "cold_manifest_generation": None,
        "cold_manifest_sha256": None,
    }


def signed_receipt(private_key, key_id, payload):
    unsigned = {
        "schema": "heavy-tombstone-witness-receipt.v1",
        "key_id": key_id,
        "payload": payload,
    }
    signature = private_key.sign(_canonical(unsigned))
    return _canonical({
        **unsigned,
        "signature": base64.b64encode(signature).decode("ascii"),
    })


class FakeWitness:
    def __init__(self, private_key, pinned_key, genesis_payload):
        self.private_key = private_key
        self.pinned_key = pinned_key
        self.latest = signed_receipt(private_key, pinned_key.key_id, genesis_payload)
        self.cas_calls = 0
        self.race_receipt = None
        self.timeout_after_commit = False

    def read_latest(self):
        return self.latest

    def compare_and_swap(self, *, expected_sequence, expected_receipt_sha256, payload, replica_id=None):
        self.cas_calls += 1
        if self.race_receipt is not None:
            self.latest = self.race_receipt
            self.race_receipt = None
        current = verify_signed_receipt(self.latest, pinned_key=self.pinned_key)
        if (
            current.payload["sequence"] != expected_sequence
            or current.digest_sha256 != expected_receipt_sha256
        ):
            raise RuntimeError("CAS conflict")
        _validate_successor(current, payload)
        self.latest = signed_receipt(self.private_key, self.pinned_key.key_id, payload)
        if self.timeout_after_commit:
            self.timeout_after_commit = False
            raise TimeoutError("response lost after durable commit")
        return self.latest


def make_cold_source(path, keys):
    connection = sqlite3.connect(path)
    index = PartitionedExactTombstoneIndex(NAMESPACE)
    connection.execute("BEGIN")
    index.bind(connection, binding=BINDING)
    index.insert_many(connection, keys)
    connection.commit()
    return connection, index


def setup():
    private_key = Ed25519PrivateKey.generate()
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    key = PinnedWitnessKey(
        key_id="test-witness-01",
        public_key_bytes=public_bytes,
        fingerprint_sha256=hashlib.sha256(public_bytes).hexdigest(),
    )
    genesis = payload_from_audit(audit_for([]))
    witness = FakeWitness(private_key, key, genesis)
    genesis_raw = witness.latest
    current = verify_signed_receipt(genesis_raw, pinned_key=key)
    return private_key, key, witness, genesis_raw, current


def candidate(current, keys, *, archive_cursor=10):
    return build_successor_payload(
        current,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        index_audit=audit_for(keys),
        archive_cursor=archive_cursor,
        archive_head_sha256=("34" if archive_cursor == 10 else "78") * 32,
        replica_receipt_sha256=("56" if archive_cursor == 10 else "90") * 32,
    )


def test_publish_successor_and_reject_restored_old_receipt():
    _, key, witness, genesis_raw, current = setup()
    next_payload = candidate(current, [b"\x01" + b"a" * 31, b"\xff" + b"b" * 31])
    committed = publish_successor(witness, next_payload, pinned_key=key)
    assert committed.payload["sequence"] == 1
    assert committed.payload["tombstone_count"] == 2
    latest = verify_local_checkpoint_is_latest(
        witness.latest, witness, pinned_key=key
    )
    assert latest.digest_sha256 == committed.digest_sha256
    with pytest.raises(QueueUnavailable, match="stale relative"):
        verify_local_checkpoint_is_latest(genesis_raw, witness, pinned_key=key)


def test_valid_signature_does_not_make_old_receipt_latest():
    _, key, witness, genesis_raw, current = setup()
    old = verify_signed_receipt(genesis_raw, pinned_key=key)
    committed = publish_successor(
        witness, candidate(current, [b"\x09" + b"k" * 31]), pinned_key=key
    )
    assert old.payload["sequence"] == 0
    assert old.digest_sha256 != committed.digest_sha256


def test_rejects_noncanonical_json_and_duplicate_keys():
    _, key, witness, genesis_raw, _ = setup()
    with pytest.raises(QueueUnavailable, match="canonical"):
        verify_signed_receipt(b" " + genesis_raw, pinned_key=key)
    duplicate = b'{"schema":"x","schema":"y"}'
    with pytest.raises(QueueUnavailable, match="JSON invalid"):
        verify_signed_receipt(duplicate, pinned_key=key)


def test_rejects_signature_tampering_and_wrong_pinned_fingerprint():
    _, key, _, genesis_raw, _ = setup()
    envelope = json.loads(genesis_raw)
    envelope["payload"]["archive_cursor"] = 1
    tampered = _canonical(envelope)
    with pytest.raises(QueueUnavailable, match="signature invalid"):
        verify_signed_receipt(tampered, pinned_key=key)
    with pytest.raises(ValueError, match="pinned"):
        PinnedWitnessKey(key.key_id, key.public_key_bytes, "00" * 32)


def test_rejects_partition_root_not_matching_content_root():
    _, key, witness, _, current = setup()
    payload = candidate(current, [b"\x02" + b"c" * 31])
    payload["partition_roots_sha256"]["02"] = "99" * 32
    with pytest.raises(QueueUnavailable, match="content root"):
        publish_successor(witness, payload, pinned_key=key)
    assert witness.cas_calls == 0


def test_rejects_extra_or_missing_payload_fields():
    _, key, witness, _, current = setup()
    payload = candidate(current, [])
    payload["unreviewed"] = True
    with pytest.raises(QueueUnavailable, match="schema"):
        publish_successor(witness, payload, pinned_key=key)


def mutate_namespace(payload):
    payload["namespace"] = "staging_retired_node"
    payload["content_root_sha256"] = _content_root_sha256(
        payload["namespace"], BINDING, payload["partition_roots_sha256"]
    )


def mutate_binding(payload):
    payload["binding"] = "01" * 32
    payload["content_root_sha256"] = _content_root_sha256(
        NAMESPACE, payload["binding"], payload["partition_roots_sha256"]
    )


def mutate_partition_counts(payload):
    payload["tombstone_count"] = 0
    payload["partition_counts"] = {f"{i:02x}": 0 for i in range(256)}


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda p: p.update(sequence=0), "genesis"),
        (lambda p: p.update(previous_receipt_sha256="00" * 32), "successor"),
        (mutate_namespace, "successor"),
        (mutate_binding, "successor"),
        (lambda p: p.update(key_epoch="02" * 32), "successor"),
        (
            lambda p: p.update(archive_cursor=0, archive_head_sha256="03" * 32),
            "payload fields invalid",
        ),
        (mutate_partition_counts, "partition content changed"),
    ],
)
def test_rejects_nonmonotonic_or_rebound_successors(mutate, message):
    _, key, witness, _, current = setup()
    payload = candidate(current, [b"\x03" + b"d" * 31])
    mutate(payload)
    with pytest.raises(QueueUnavailable, match=message):
        publish_successor(witness, payload, pinned_key=key)
    assert witness.cas_calls == 0


def test_rejects_partition_count_decrease_and_same_count_set_change():
    _, key, witness, _, current = setup()
    old_key = b"\x04" + b"e" * 31
    first = candidate(current, [old_key])
    committed = publish_successor(witness, first, pinned_key=key)

    lower = candidate(committed, [b"\x05" + b"f" * 31, b"\x06" + b"g" * 31])
    with pytest.raises(QueueUnavailable, match="partition count regressed"):
        publish_successor(witness, lower, pinned_key=key)

    replacement = candidate(committed, [b"\x04" + b"f" * 31], archive_cursor=11)
    replacement["retention_head_sha256"] = committed.payload["retention_head_sha256"]
    with pytest.raises(QueueUnavailable, match="partition content changed"):
        publish_successor(witness, replacement, pinned_key=key)


def test_rejects_archive_cursor_regression():
    _, key, witness, _, current = setup()
    first = candidate(current, [b"\x05" + b"g" * 31], archive_cursor=10)
    committed = publish_successor(witness, first, pinned_key=key)
    older = candidate(committed, [b"\x05" + b"g" * 31], archive_cursor=9)
    with pytest.raises(QueueUnavailable, match="successor"):
        publish_successor(witness, older, pinned_key=key)


def test_cas_race_fails_closed_and_requires_fresh_read():
    private_key, key, witness, _, current = setup()
    candidate_a = candidate(current, [b"\x06" + b"h" * 31], archive_cursor=10)
    candidate_b = candidate(current, [b"\x07" + b"i" * 31], archive_cursor=10)
    witness.race_receipt = signed_receipt(private_key, key.key_id, candidate_b)
    with pytest.raises(QueueUnavailable, match="outcome unknown"):
        publish_successor(witness, candidate_a, pinned_key=key)
    stale_raw = signed_receipt(
        private_key, key.key_id, payload_from_audit(audit_for([]))
    )
    with pytest.raises(QueueUnavailable, match="stale relative"):
        verify_local_checkpoint_is_latest(stale_raw, witness, pinned_key=key)


def test_ambiguous_cas_commit_is_not_retried():
    _, key, witness, _, current = setup()
    payload = candidate(current, [b"\x08" + b"j" * 31])
    witness.timeout_after_commit = True
    with pytest.raises(QueueUnavailable, match="outcome unknown"):
        publish_successor(witness, payload, pinned_key=key)
    assert witness.cas_calls == 1
    latest = verify_signed_receipt(witness.latest, pinned_key=key)
    assert latest.payload["sequence"] == 1
    with pytest.raises(QueueUnavailable, match="successor"):
        publish_successor(witness, payload, pinned_key=key)
    assert witness.cas_calls == 1


def test_uninitialized_or_unavailable_witness_never_bootstraps_locally():
    _, key, witness, _, current = setup()
    payload = candidate(current, [])

    class EmptyWitness:
        def read_latest(self):
            return None

        def compare_and_swap(self, **kwargs):
            pytest.fail("must not initialize witness from client")

    with pytest.raises(QueueUnavailable, match="genesis must be enrolled"):
        publish_successor(EmptyWitness(), payload, pinned_key=key)

    class OfflineWitness:
        def read_latest(self):
            raise TimeoutError("offline")

    with pytest.raises(QueueUnavailable, match="unavailable"):
        verify_local_checkpoint_is_latest(
            witness.latest, OfflineWitness(), pinned_key=key
        )


def test_builder_requires_exact_non_authoritative_index_audit():
    _, key, witness, _, current = setup()
    audit = audit_for([])
    audit["exact"] = False
    with pytest.raises(QueueUnavailable, match="exact partitioned"):
        build_successor_payload(
            current,
            namespace=NAMESPACE,
            binding=BINDING,
            key_epoch=KEY_EPOCH,
            index_audit=audit,
            archive_cursor=0,
            archive_head_sha256=ARCHIVE_HEAD,
            replica_receipt_sha256=REPLICA_RECEIPT,
        )


def test_verified_receipt_payload_is_defensively_copied():
    _, key, witness, _, _ = setup()
    verified = verify_signed_receipt(witness.latest, pinned_key=key)
    first = verified.payload
    first["sequence"] = 99
    assert verified.payload["sequence"] == 0


def test_builder_consumes_partitioned_index_audit_shape():
    connection = sqlite3.connect(":memory:")
    index = PartitionedExactTombstoneIndex(NAMESPACE)
    connection.execute("BEGIN")
    index.bind(connection, binding=BINDING)
    index.insert_many(connection, [b"\x0a" + b"m" * 31, b"\xf0" + b"n" * 31])
    connection.commit()
    audit = with_retention_boundary(index.audit(connection))
    _, key, witness, _, current = setup()
    payload = build_successor_payload(
        current,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        index_audit=audit,
        archive_cursor=10,
        archive_head_sha256="34" * 32,
        replica_receipt_sha256="56" * 32,
    )
    assert payload["tombstone_count"] == 2
    assert payload["partition_counts"]["0a"] == 1
    assert payload["partition_counts"]["f0"] == 1
    assert len(payload["partition_roots_sha256"]) == 256
    connection.close()


def test_builder_rejects_audit_from_different_database_binding():
    _, _, _, _, current = setup()
    audit = audit_for([])
    audit["binding"] = "ff" * 32
    with pytest.raises(QueueUnavailable, match="exact partitioned"):
        build_successor_payload(
            current,
            namespace=NAMESPACE,
            binding=BINDING,
            key_epoch=KEY_EPOCH,
            index_audit=audit,
            archive_cursor=0,
            archive_head_sha256=ARCHIVE_HEAD,
            replica_receipt_sha256=REPLICA_RECEIPT,
        )


def test_rejects_receipt_from_unpinned_key_id():
    private_key, key, _, genesis_raw, _ = setup()
    envelope = json.loads(genesis_raw)
    envelope["key_id"] = "other-witness"
    unsigned = {
        "schema": envelope["schema"],
        "key_id": envelope["key_id"],
        "payload": envelope["payload"],
    }
    envelope["signature"] = base64.b64encode(
        private_key.sign(_canonical(unsigned))
    ).decode("ascii")
    with pytest.raises(QueueUnavailable, match="envelope mismatch"):
        verify_signed_receipt(_canonical(envelope), pinned_key=key)



def test_rejects_boolean_and_overflow_checkpoint_counters():
    _, key, witness, _, current = setup()
    payload = candidate(current, [])
    payload["sequence"] = 1 << 63
    with pytest.raises(QueueUnavailable, match="payload fields invalid"):
        publish_successor(witness, payload, pinned_key=key)

    payload = candidate(current, [])
    payload["partition_counts"]["00"] = True
    with pytest.raises(QueueUnavailable, match="partition inventory invalid"):
        publish_successor(witness, payload, pinned_key=key)



def test_witness_receipt_binds_cold_manifest_and_detects_local_manifest_rollback(
    tmp_path,
):
    from assistx.heavy_cold_tombstone import compact_partitioned_index_to_cold

    connection, index = make_cold_source(
        tmp_path / "source.db", [b"\x0b" + b"p" * 31]
    )
    connection.execute("BEGIN")
    cold = compact_partitioned_index_to_cold(
        tmp_path / "cold", index, connection, key_epoch=KEY_EPOCH
    )
    connection.commit()
    audit = with_retention_boundary(cold.audit())

    _, key, witness, _, current = setup()
    payload = build_successor_payload(
        current,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        index_audit=audit,
        archive_cursor=10,
        archive_head_sha256="34" * 32,
        replica_receipt_sha256="56" * 32,
    )
    committed = publish_successor(witness, payload, pinned_key=key)
    assert committed.payload["cold_manifest_generation"] == 0
    assert committed.payload["cold_manifest_sha256"] == cold.manifest_digest_sha256
    verify_index_audit_matches_receipt(audit, committed)
    with pytest.raises(QueueUnavailable, match="cold manifest audit required"):
        verify_local_checkpoint_is_latest(witness.latest, witness, pinned_key=key)

    stale_audit = dict(audit)
    stale_audit["manifest_sha256"] = "99" * 32
    with pytest.raises(QueueUnavailable, match="cold manifest differs"):
        verify_local_checkpoint_is_latest(
            witness.latest, witness, pinned_key=key, index_audit=stale_audit
        )
    connection.close()


def test_witness_rejects_cold_manifest_generation_rollback(tmp_path):
    from assistx.heavy_cold_tombstone import compact_partitioned_index_to_cold

    first_connection, first_index = make_cold_source(
        tmp_path / "first.db", [b"\x0c" + b"q" * 31]
    )
    first_connection.execute("BEGIN")
    first_cold = compact_partitioned_index_to_cold(
        tmp_path / "cold", first_index, first_connection, key_epoch=KEY_EPOCH
    )
    first_connection.commit()
    first_audit = with_retention_boundary(first_cold.audit())

    _, key, witness, _, current = setup()
    first_payload = build_successor_payload(
        current,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        index_audit=first_audit,
        archive_cursor=10,
        archive_head_sha256="34" * 32,
        replica_receipt_sha256="56" * 32,
    )
    first_receipt = publish_successor(witness, first_payload, pinned_key=key)

    delta_connection, delta_index = make_cold_source(
        tmp_path / "delta.db", [b"\x0c" + b"r" * 31]
    )
    delta_connection.execute("BEGIN")
    second_cold = compact_partitioned_index_to_cold(
        tmp_path / "cold", delta_index, delta_connection, key_epoch=KEY_EPOCH
    )
    delta_connection.commit()
    second_audit = with_retention_boundary(second_cold.audit())
    second_payload = build_successor_payload(
        first_receipt,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        index_audit=second_audit,
        archive_cursor=10,
        archive_head_sha256="34" * 32,
        replica_receipt_sha256="56" * 32,
    )
    second_receipt = publish_successor(witness, second_payload, pinned_key=key)
    assert second_receipt.payload["cold_manifest_generation"] == 1

    stale_audit = dict(second_audit)
    stale_audit["manifest_generation"] = first_audit["manifest_generation"]
    stale_audit["manifest_sha256"] = first_audit["manifest_sha256"]
    stale_payload = build_successor_payload(
        second_receipt,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        index_audit=stale_audit,
        archive_cursor=10,
        archive_head_sha256="34" * 32,
        replica_receipt_sha256="56" * 32,
    )
    with pytest.raises(QueueUnavailable, match="cold manifest generation"):
        publish_successor(witness, stale_payload, pinned_key=key)
    first_connection.close()
    delta_connection.close()



def partition_reader(items):
    partitions = {}
    for item in items:
        partitions.setdefault(item[0], []).append(item)
    return lambda partition: iter(sorted(partitions.get(partition, [])))


def exact_evidence_setup(old, new):
    from assistx.heavy_tombstone_continuity import verify_exact_set_successor

    private, pinned, _, _, _ = setup()
    previous = signed_receipt(
        private, pinned.key_id, payload_from_audit(audit_for(old))
    )
    current = verify_signed_receipt(previous, pinned_key=pinned)
    proposed = candidate(current, new)

    def verify(before=None, after=None):
        return verify_exact_set_successor(
            previous,
            proposed,
            pinned_key=pinned,
            previous_partition=partition_reader(old) if before is None else before,
            candidate_partition=partition_reader(new) if after is None else after,
        )

    return proposed, verify


def test_exact_continuity_proves_all_prior_keys_survive_growth():
    old = [b"\x00" + b"b" * 31, b"\xff" + b"x" * 31]
    new = old + [b"\x00" + b"a" * 31, b"\x00" + b"z" * 31]
    proposed, verify = exact_evidence_setup(old, new)
    proof = verify()
    assert (proof.previous_rows, proof.candidate_rows, proof.added_rows) == (2, 4, 2)
    assert proof.candidate_payload_json == _canonical(proposed)
    assert proof.candidate_payload_sha256 == hashlib.sha256(
        _canonical(proposed)
    ).hexdigest()


def test_exact_continuity_rejects_replacement_hidden_by_growth():
    old = [b"\x01" + b"b" * 31]
    new = [b"\x01" + b"a" * 31, b"\x01" + b"c" * 31]
    _, verify = exact_evidence_setup(old, new)
    with pytest.raises(QueueUnavailable, match="removed a prior tombstone"):
        verify()


def test_exact_continuity_rejects_forged_predecessor_evidence():
    old = [b"\x02" + b"b" * 31]
    new = old + [b"\x02" + b"c" * 31]
    _, verify = exact_evidence_setup(old, new)
    with pytest.raises(QueueUnavailable, match="count or root mismatch"):
        verify(before=partition_reader([new[-1]]))


def test_exact_continuity_rejects_forged_candidate_evidence():
    old = [b"\x03" + b"b" * 31]
    new = old + [b"\x03" + b"c" * 31]
    _, verify = exact_evidence_setup(old, new)
    with pytest.raises(QueueUnavailable, match="count or root mismatch"):
        verify(after=partition_reader(old + [b"\x03" + b"d" * 31]))


@pytest.mark.parametrize("kind", ["duplicate", "unsorted", "wrong_partition", "short"])
def test_exact_continuity_rejects_malformed_partition_streams(kind):
    old = []
    new = [b"\x04" + b"a" * 31, b"\x04" + b"b" * 31]
    _, verify = exact_evidence_setup(old, new)
    malformed = {
        "duplicate": [new[0], new[0]],
        "unsorted": new[::-1],
        "wrong_partition": [b"\x05" + b"a" * 31],
        "short": [b"\x04"],
    }[kind]
    with pytest.raises(QueueUnavailable, match="ordering or shape invalid"):
        verify(after=lambda p: iter(malformed if p == 4 else []))


def test_exact_continuity_rejects_reader_failure_in_final_partition():
    _, verify = exact_evidence_setup([], [])

    def broken(partition):
        if partition == 255:
            raise OSError("synthetic lost evidence connection")
        return iter(())

    with pytest.raises(QueueUnavailable, match="reader unavailable"):
        verify(after=broken)


def test_exact_continuity_freezes_proposal_before_reading():
    old = [b"\x06" + b"a" * 31]
    new = old + [b"\x06" + b"b" * 31]
    proposed, verify = exact_evidence_setup(old, new)
    expected = _canonical(proposed)
    reader = partition_reader(new)

    def mutate(partition):
        proposed["partition_counts"]["06"] = 999
        return reader(partition)

    proof = verify(after=mutate)
    assert proof.candidate_payload_json == expected
    assert proof.candidate_rows == 2


def test_exact_continuity_reads_real_cold_snapshots(tmp_path):
    from assistx.heavy_cold_tombstone import compact_partitioned_index_to_cold

    old = [b"\x07" + b"a" * 31]
    new = old + [b"\x07" + b"b" * 31]
    first_conn, first_index = make_cold_source(tmp_path / "first.db", old)
    first_conn.execute("BEGIN")
    first = compact_partitioned_index_to_cold(
        tmp_path / "cold", first_index, first_conn, key_epoch=KEY_EPOCH
    )
    first_conn.commit()
    second_conn, second_index = make_cold_source(tmp_path / "second.db", new)
    second_conn.execute("BEGIN")
    second = compact_partitioned_index_to_cold(
        tmp_path / "cold", second_index, second_conn, key_epoch=KEY_EPOCH
    )
    second_conn.commit()
    _, verify = exact_evidence_setup(old, new)
    proof = verify(before=first.iter_partition, after=second.iter_partition)
    assert proof.added_rows == 1
    first_conn.close()
    second_conn.close()


def test_builder_binds_actual_verified_replica_receipt_to_witness_payload(
    tmp_path,
):
    keys = [b"\x11" + b"r" * 31, b"\x21" + b"s" * 31]
    connection, index = make_cold_source(tmp_path / "source.db", keys)
    connection.execute("BEGIN")
    cold = compact_partitioned_index_to_cold(
        tmp_path / "cold", index, connection, key_epoch=KEY_EPOCH
    )
    connection.commit()
    audit = with_retention_boundary(cold.audit())
    connection.close()

    replica_root = tmp_path / "nas"
    replica_root.mkdir()
    replica = replicate_cold_snapshot(
        tmp_path / "cold",
        replica_root,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        replica_id="6" * 32,
    )
    _, key, witness, _, current = setup()
    payload = build_successor_payload_from_verified_replica(
        current,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        index_audit=audit,
        archive_cursor=10,
        archive_head_sha256="34" * 32,
        replica=replica,
    )

    assert payload["replica_receipt_sha256"] == replica.receipt_sha256
    assert payload["cold_manifest_sha256"] == replica.manifest_sha256
    assert payload["cold_manifest_generation"] == replica.manifest_generation
    assert payload["content_root_sha256"] == replica.content_root_sha256

    committed = publish_successor(witness, payload, pinned_key=key)
    assert committed.payload["replica_receipt_sha256"] == replica.receipt_sha256

    mismatched_audit = dict(audit)
    mismatched_audit["manifest_sha256"] = "ff" * 32
    with pytest.raises(QueueUnavailable, match="differs from cold manifest audit"):
        build_successor_payload_from_verified_replica(
            committed,
            namespace=NAMESPACE,
            binding=BINDING,
            key_epoch=KEY_EPOCH,
            index_audit=mismatched_audit,
            archive_cursor=10,
            archive_head_sha256="34" * 32,
            replica=replica,
        )



def _build_cold_generation(tmp_path, cold_root, name, keys):
    connection, index = make_cold_source(tmp_path / f"{name}.db", keys)
    connection.execute("BEGIN")
    cold = compact_partitioned_index_to_cold(
        cold_root, index, connection, key_epoch=KEY_EPOCH
    )
    connection.commit()
    return connection, cold, with_retention_boundary(cold.audit())


def _build_replica_for_cold(tmp_path, cold, replica_id):
    replica_root = tmp_path / f"nas-{replica_id}"
    replica_root.mkdir()
    return replicate_cold_snapshot(
        cold.root,
        replica_root,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        replica_id=replica_id,
    )


def test_verified_replica_successor_combines_real_cold_stream_continuity(
    tmp_path,
):
    old_key = b"\x12" + b"o" * 31
    added_key = b"\x12" + b"a" * 31
    cold_root = tmp_path / "cold"
    first_connection, first, first_audit = _build_cold_generation(
        tmp_path, cold_root, "first", [old_key]
    )

    _, pinned, witness, _, current = setup()
    first_payload = build_successor_payload(
        current,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        index_audit=first_audit,
        archive_cursor=10,
        archive_head_sha256="34" * 32,
        replica_receipt_sha256="56" * 32,
    )
    publish_successor(witness, first_payload, pinned_key=pinned)

    second_connection, second, second_audit = _build_cold_generation(
        tmp_path, cold_root, "second", [old_key, added_key]
    )
    replica = _build_replica_for_cold(
        tmp_path, second, "a" * 32
    )
    proposed = build_successor_payload_from_verified_replica(
        verify_signed_receipt(witness.latest, pinned_key=pinned),
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        index_audit=second_audit,
        archive_cursor=10,
        archive_head_sha256="34" * 32,
        replica=replica,
    )

    verified = verify_and_build_replica_successor(
        witness.latest,
        proposed,
        pinned_key=pinned,
        previous_partition=first.iter_partition,
        candidate_partition=second.iter_partition,
        index_audit=second_audit,
        archive_cursor=10,
        archive_head_sha256="34" * 32,
        replica=replica,
    )
    assert verified.continuity.previous_rows == 1
    assert verified.continuity.candidate_rows == 2
    assert verified.continuity.added_rows == 1
    assert verified.payload_json == _canonical(proposed)
    assert verified.payload_sha256 == hashlib.sha256(
        verified.payload_json
    ).hexdigest()
    first_connection.close()
    second_connection.close()


def test_verified_replica_successor_rejects_growth_that_replaces_old_key(
    tmp_path,
):
    old_key = b"\x13" + b"o" * 31
    replacement_a = b"\x13" + b"a" * 31
    replacement_b = b"\x13" + b"b" * 31
    cold_root = tmp_path / "cold"
    first_connection, first, first_audit = _build_cold_generation(
        tmp_path, cold_root, "first", [old_key]
    )

    _, pinned, witness, _, current = setup()
    first_payload = build_successor_payload(
        current,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        index_audit=first_audit,
        archive_cursor=10,
        archive_head_sha256="34" * 32,
        replica_receipt_sha256="56" * 32,
    )
    publish_successor(witness, first_payload, pinned_key=pinned)

    second_connection, second, second_audit = _build_cold_generation(
        tmp_path,
        cold_root,
        "replacement",
        [old_key, replacement_a, replacement_b],
    )
    replica = _build_replica_for_cold(
        tmp_path, second, "b" * 32
    )

    # Model a compromised/corrupt candidate audit that substitutes two new
    # keys for the old key while claiming the real replica receipt and the
    # real next manifest generation. The cold snapshot itself remains intact.
    substituted_audit = audit_for([replacement_a, replacement_b])
    substituted_audit["manifest_generation"] = second_audit["manifest_generation"]
    substituted_audit["manifest_sha256"] = second_audit["manifest_sha256"]
    proposed = build_successor_payload(
        verify_signed_receipt(witness.latest, pinned_key=pinned),
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        index_audit=substituted_audit,
        archive_cursor=10,
        archive_head_sha256="34" * 32,
        replica_receipt_sha256=replica.receipt_sha256,
    )

    # The ordinary monotonic builder accepts net growth; the combined handoff
    # must reject it because the predecessor's exact key disappeared.
    assert proposed["tombstone_count"] == 2
    with pytest.raises(QueueUnavailable, match="removed a prior tombstone"):
        verify_and_build_replica_successor(
            witness.latest,
            proposed,
            pinned_key=pinned,
            previous_partition=first.iter_partition,
            candidate_partition=partition_reader(
                [replacement_a, replacement_b]
            ),
            index_audit=second_audit,
            archive_cursor=10,
            archive_head_sha256="34" * 32,
            replica=replica,
        )
    first_connection.close()
    second_connection.close()



def test_replica_successor_binds_to_fully_audited_custodied_archive(
    tmp_path, queue
):
    inbox, delivery, source, archive_root = setup_archive(queue)
    archive = open_archive(source, archive_root)
    archive.tick()
    first_anchor = archive.audit()
    queue.submit('a', 'archive-boundary-1', 'query')
    queue.submit('a', 'archive-boundary-2', 'query')
    inbox.tick(queue)
    while delivery.pending():
        delivery.tick(lambda batch, _: source.accept(batch))
    archive.tick()
    anchor = archive.audit()
    assert anchor['cursor'] == first_anchor['cursor'] + 2

    custody_root = tmp_path / "archive-custody"
    custody_root.mkdir(mode=0o700)
    archive_key = b"z" * 32
    anchor_payload = {
        "schema": "heavy-archive-anchor.v1",
        "source_binding": source.binding,
        "cursor": anchor["cursor"],
        "head": anchor["head"],
    }
    anchor_raw = _canonical(
        {
            "payload": anchor_payload,
            "mac": _mac(archive_key, "heavy-archive-anchor.v1", anchor_payload),
        }
    )
    for name, data in (
        ("transport.key", source.key),
        ("archive.key", archive_key),
        ("anchor.json", anchor_raw),
    ):
        path = custody_root / name
        path.write_bytes(data)
        path.chmod(0o600)
    archive_reader = open_custodied_reader(
        archive_root,
        custody_root,
        source_binding=source.binding,
        expected_anchor_sha256=hashlib.sha256(anchor_raw).hexdigest(),
        authorize=ALLOW,
    )

    old_key = b"\x14" + b"o" * 31
    added_key = b"\x14" + b"a" * 31
    cold_root = tmp_path / "cold"
    first_connection, first, first_audit = _build_cold_generation(
        tmp_path, cold_root, "archive-first", [old_key]
    )
    first_audit = with_retention_boundary(first_audit, cursor=first_anchor['cursor'], head=first_anchor['head'])
    _, pinned, witness, _, current = setup()
    first_payload = build_successor_payload(
        current,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        index_audit=first_audit,
        archive_cursor=first_anchor["cursor"],
        archive_head_sha256=first_anchor["head"],
        replica_receipt_sha256="56" * 32,
    )
    publish_successor(witness, first_payload, pinned_key=pinned)

    second_connection, second, second_audit = _build_cold_generation(
        tmp_path, cold_root, "archive-second", [old_key, added_key]
    )
    second_audit = with_retention_boundary(second_audit, cursor=anchor["cursor"], head=anchor["head"])
    replica = _build_replica_for_cold(tmp_path, second, "c" * 32)
    proposed = build_successor_payload_from_verified_replica(
        verify_signed_receipt(witness.latest, pinned_key=pinned),
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        index_audit=second_audit,
        archive_cursor=anchor["cursor"],
        archive_head_sha256=anchor["head"],
        replica=replica,
    )

    verified = verify_and_build_replica_successor_from_custodied_archive(
        witness.latest,
        proposed,
        pinned_key=pinned,
        previous_partition=first.iter_partition,
        candidate_partition=second.iter_partition,
        index_audit=second_audit,
        archive_reader=archive_reader,
        replica=replica,
    )
    assert verified.continuity.previous_rows == 1
    assert verified.continuity.candidate_rows == 2
    assert json.loads(verified.payload_json)["archive_cursor"] == anchor["cursor"]
    assert json.loads(verified.payload_json)["archive_head_sha256"] == anchor["head"]
    assert json.loads(verified.payload_json)["retention_cursor"] == anchor["cursor"]
    for cursor, head, error in (
        (first_anchor["cursor"] + 1, "91" * 32, "not a sealed boundary"),
        (anchor["cursor"], "92" * 32, "conflicting archive boundary"),
    ):
        bad = dict(proposed, retention_cursor=cursor, retention_head_sha256=head)
        with pytest.raises(QueueUnavailable, match=error):
            verify_and_build_replica_successor_from_custodied_archive(
                witness.latest, bad, pinned_key=pinned,
                previous_partition=first.iter_partition,
                candidate_partition=second.iter_partition,
                index_audit=second_audit, archive_reader=archive_reader,
                replica=replica,
            )
    first_connection.close()
    second_connection.close()


def test_v3_requires_explicit_retention_boundary():
    _, _, _, _, current = setup()
    audit = audit_for([])
    del audit["retention_cursor"]
    with pytest.raises(QueueUnavailable, match="retention boundary audit required"):
        build_successor_payload(
            current, namespace=NAMESPACE, binding=BINDING, key_epoch=KEY_EPOCH,
            index_audit=audit, archive_cursor=10, archive_head_sha256="34" * 32,
            replica_receipt_sha256="56" * 32,
        )


def test_v3_rejects_retention_rollback_and_head_substitution():
    _, pinned, witness, _, current = setup()
    key = b"\x15" + b"a" * 31
    committed = publish_successor(witness, candidate(current, [key]), pinned_key=pinned)
    proposed = candidate(committed, [key, b"\x15" + b"b" * 31], archive_cursor=11)
    regressed = dict(proposed, retention_cursor=0, retention_head_sha256=ZERO)
    with pytest.raises(QueueUnavailable, match="retention cursor regressed"):
        publish_successor(witness, regressed, pinned_key=pinned)
    changed = dict(proposed, retention_cursor=1, retention_head_sha256="fa" * 32)
    with pytest.raises(QueueUnavailable, match="retention head changed"):
        publish_successor(witness, changed, pinned_key=pinned)
    assert witness.cas_calls == 1



def test_staging_archive_projection_exact_keys_and_rejects_substitution(tmp_path, queue):
    _, _, source, archive_root = setup_archive(queue)
    archive = open_archive(source, archive_root)
    archive.tick()
    anchor = archive.audit()
    from assistx.heavy_graph_restore import GraphArchiveReader
    reader = GraphArchiveReader(
        archive_root, source_binding=source.binding, source_key=source.key,
        key=b"z" * 32, authorize=ALLOW, expected_cursor=anchor["cursor"],
        expected_head=anchor["head"],
    )
    keys = []
    for batches in reader.segments():
        for batch in batches:
            for event in batch["payload"]["events"]:
                keys.append(source._retired_node_key("transition:" + event["event_id"]))
                if "artifact_ref" in event:
                    keys.append(source._retired_node_key("artifact:" + event["artifact_ref"]))

    def proposal(items):
        index = PartitionedExactTombstoneIndex("staging_retired_node")
        with sqlite3.connect(":memory:") as db:
            db.execute("BEGIN")
            index.bind(db, binding=source.binding)
            index.insert_many(db, items)
            audit = index.audit(db)
        return {
            "schema": "heavy-tombstone-checkpoint.v3",
            "namespace": "staging_retired_node",
            "binding": source.binding,
            "key_epoch": KEY_EPOCH,
            "sequence": 0,
            "previous_receipt_sha256": None,
            "partition_count": 256,
            "tombstone_count": audit["rows"],
            "partition_counts": {
                f"{i:02x}": audit["partition_rows"].get(i, 0) for i in range(256)
            },
            "partition_roots_sha256": audit["partition_roots_sha256"],
            "content_root_sha256": audit["content_root_sha256"],
            "archive_cursor": anchor["cursor"],
            "archive_head_sha256": anchor["head"],
            "retention_cursor": anchor["cursor"],
            "retention_head_sha256": anchor["head"],
            "replica_receipt_sha256": REPLICA_RECEIPT,
            "cold_manifest_generation": None,
            "cold_manifest_sha256": None,
        }

    candidate_payload = proposal(keys)
    evidence = verify_staging_archive_projection(
        reader, candidate_payload, scratch_root=tmp_path, max_keys=len(keys)
    )
    assert evidence.projected_keys == len(keys)
    assert evidence.retention_cursor == anchor["cursor"]
    assert evidence.payload_sha256 == hashlib.sha256(_canonical(candidate_payload)).hexdigest()

    forged = bytes([keys[0][0]]) + hashlib.sha256(b"substitution").digest()[1:]
    with pytest.raises(QueueUnavailable, match="root mismatch"):
        verify_staging_archive_projection(
            reader, proposal([forged, *keys[1:]]), scratch_root=tmp_path,
            max_keys=len(keys),
        )
    with pytest.raises(QueueUnavailable, match="key limit"):
        verify_staging_archive_projection(
            reader, candidate_payload, scratch_root=tmp_path, max_keys=len(keys)-1
        )
    assert not list(tmp_path.glob("assistx-archive-proof-*"))


@pytest.mark.parametrize("case", ["valid", "substitution", "fork", "byte_limit", "receipt_tamper"])
def test_staging_replica_handoff_checks_actual_restored_objects(tmp_path, queue, case):
    from assistx.heavy_graph_restore import GraphArchiveReader
    from assistx.heavy_tombstone_continuity import verify_staging_replica_handoff

    _, _, source, archive_root = setup_archive(queue)
    archive = open_archive(source, archive_root)
    archive.tick()
    anchor = archive.audit()
    reader = GraphArchiveReader(
        archive_root, source_binding=source.binding, source_key=source.key,
        key=b"z" * 32, authorize=ALLOW, expected_cursor=anchor["cursor"],
        expected_head=anchor["head"],
    )
    namespace = "staging_retired_node"
    keys = []
    for batches in reader.segments():
        for batch in batches:
            for event in batch["payload"]["events"]:
                keys.append(source._retired_node_key("transition:" + event["event_id"]))
                if "artifact_ref" in event:
                    keys.append(source._retired_node_key("artifact:" + event["artifact_ref"]))

    def snapshot(root, name, items):
        db = sqlite3.connect(tmp_path / (name + ".sqlite"))
        try:
            index = PartitionedExactTombstoneIndex(namespace)
            db.execute("BEGIN")
            index.bind(db, binding=source.binding)
            index.insert_many(db, items)
            cold = compact_partitioned_index_to_cold(root, index, db, key_epoch=KEY_EPOCH)
            db.commit()
            return cold
        finally:
            db.close()

    cold_root = tmp_path / "cold-handoff"
    old = snapshot(cold_root, "genesis", [])
    if case == "fork":
        old = snapshot(tmp_path / "fork", "fork-genesis", [keys[0]])
    private, pinned, _, _, _ = setup()
    old_audit = with_retention_boundary(old.audit(), cursor=0, head=ZERO)
    genesis = payload_from_audit(old_audit, archive_cursor=0)
    genesis.update(
        namespace=namespace, binding=source.binding,
        cold_manifest_generation=old_audit["manifest_generation"],
        cold_manifest_sha256=old_audit["manifest_sha256"],
    )
    previous_raw = signed_receipt(private, pinned.key_id, genesis)
    current = verify_signed_receipt(previous_raw, pinned_key=pinned)

    items = keys
    if case == "substitution":
        items = [
            bytes([keys[0][0]]) + hashlib.sha256(b"forged-staging-node").digest()[1:],
            *keys[1:],
        ]
    new = snapshot(cold_root, "successor", items)
    replica_root = tmp_path / "nas-handoff"
    replica_root.mkdir()
    replica = replicate_cold_snapshot(
        cold_root, replica_root, namespace=namespace, binding=source.binding,
        key_epoch=KEY_EPOCH, replica_id="a" * 32,
    )
    audit = with_retention_boundary(
        new.audit(), cursor=anchor["cursor"], head=anchor["head"]
    )
    proposed = build_successor_payload_from_verified_replica(
        current, namespace=namespace, binding=source.binding, key_epoch=KEY_EPOCH,
        index_audit=audit, archive_cursor=anchor["cursor"],
        archive_head_sha256=anchor["head"], replica=replica,
    )
    if case == "receipt_tamper":
        proposed["replica_receipt_sha256"] = "f" * 64

    def verify():
        return verify_staging_replica_handoff(
            previous_raw, proposed, pinned_key=pinned,
            archive_reader=reader, replica_root=replica_root,
            replica_id=replica.replica_id, scratch_root=tmp_path,
            max_keys=100, max_replica_bytes=1 if case == "byte_limit" else 10_000_000,
        )

    if case == "valid":
        result = verify()
        assert result.continuity.candidate_rows == len(keys)
        assert result.projection.projected_keys == len(keys)
        assert result.projection.payload_sha256 == result.continuity.candidate_payload_sha256
        assert result.replica_receipt_sha256 == replica.receipt_sha256
    else:
        error = {
            "substitution": "root mismatch",
            "fork": "predecessor manifest mismatch",
            "byte_limit": "byte limit",
            "receipt_tamper": "replica commitment",
        }[case]
        with pytest.raises(QueueUnavailable, match=error):
            verify()
    assert not list(tmp_path.glob("assistx-staging-handoff-*"))


@pytest.mark.parametrize("namespace", ["inbox_retired_event", "inbox_retired_task"])
def test_inbox_archive_projection_derives_both_private_index_domains(tmp_path, queue, namespace):
    from assistx.heavy_graph_restore import GraphArchiveReader
    from assistx.heavy_graph_inbox import _FINAL_STATUSES
    from assistx.heavy_tombstone_continuity import verify_inbox_archive_projection

    inbox_source, delivery, sink, archive_root = setup_archive(queue)
    archive = open_archive(sink, archive_root)
    archive.tick()
    anchor = archive.audit()
    reader = GraphArchiveReader(
        archive_root, source_binding=sink.binding, source_key=sink.key,
        key=b"z" * 32, authorize=ALLOW, expected_cursor=anchor["cursor"],
        expected_head=anchor["head"],
    )
    events = [
        event
        for batches in reader.segments()
        for batch in batches
        for event in batch["payload"]["events"]
    ]
    if namespace == "inbox_retired_event":
        keys = [inbox_source._retired_event_key(event["event_id"]) for event in events]
    else:
        keys = [
            inbox_source._task_key(event["task_ref"])
            for event in events if event["status"] in _FINAL_STATUSES
        ]
    index = PartitionedExactTombstoneIndex(namespace)
    db = sqlite3.connect(":memory:")
    try:
        db.execute("BEGIN")
        index.bind(db, binding=inbox_source.binding)
        index.insert_many(db, keys)
        audit = index.audit(db)
    finally:
        db.close()
    payload = {
        "schema": "heavy-tombstone-checkpoint.v3",
        "namespace": namespace,
        "binding": inbox_source.binding,
        "key_epoch": KEY_EPOCH,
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
        "replica_receipt_sha256": REPLICA_RECEIPT,
        "cold_manifest_generation": None,
        "cold_manifest_sha256": None,
    }
    evidence = verify_inbox_archive_projection(
        reader, payload, inbox_binding=inbox_source.binding, inbox_key=inbox_source.key,
        inbox_source_id="source1", inbox_owner="a",
        delivery_destination=delivery.destination,
        scratch_root=tmp_path, max_keys=len(keys),
    )
    assert evidence.projected_keys == len(keys)
    assert evidence.namespace == namespace
    assert evidence.payload_sha256 == hashlib.sha256(_canonical(payload)).hexdigest()
    assert not list(tmp_path.glob("assistx-inbox-archive-proof-*"))


def test_inbox_archive_projection_rejects_wrong_identity_key_destination_and_boundary(tmp_path, queue):
    from assistx.heavy_graph_restore import GraphArchiveReader
    from assistx.heavy_graph_inbox import _FINAL_STATUSES
    from assistx.heavy_tombstone_continuity import verify_inbox_archive_projection

    inbox_source, delivery, sink, archive_root = setup_archive(queue)
    archive = open_archive(sink, archive_root)
    archive.tick()
    anchor = archive.audit()
    reader = GraphArchiveReader(
        archive_root, source_binding=sink.binding, source_key=sink.key,
        key=b"z" * 32, authorize=ALLOW, expected_cursor=anchor["cursor"],
        expected_head=anchor["head"],
    )
    event_keys = [
        inbox_source._retired_event_key(event["event_id"])
        for batches in reader.segments()
        for batch in batches
        for event in batch["payload"]["events"]
    ]
    index = PartitionedExactTombstoneIndex("inbox_retired_event")
    db = sqlite3.connect(":memory:")
    try:
        db.execute("BEGIN")
        index.bind(db, binding=inbox_source.binding)
        index.insert_many(db, event_keys)
        audit = index.audit(db)
    finally:
        db.close()
    payload = {
        "schema": "heavy-tombstone-checkpoint.v3",
        "namespace": "inbox_retired_event",
        "binding": inbox_source.binding,
        "key_epoch": KEY_EPOCH,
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
        "replica_receipt_sha256": REPLICA_RECEIPT,
        "cold_manifest_generation": None,
        "cold_manifest_sha256": None,
    }
    args = dict(
        inbox_binding=inbox_source.binding, inbox_key=inbox_source.key,
        inbox_source_id="source1", inbox_owner="a",
        delivery_destination=delivery.destination, scratch_root=tmp_path,
        max_keys=len(event_keys),
    )
    previous = dict(payload, retention_cursor=0, retention_head_sha256=ZERO)
    evidence = verify_inbox_archive_projection(
        reader, payload, **args, previous_payload=previous
    )
    assert evidence.archive_cursor == anchor["cursor"]
    assert evidence.archive_head_sha256 == anchor["head"]
    assert evidence.archive_segments == 1
    unsealed_previous = dict(
        previous, archive_cursor=1, archive_head_sha256="ab" * 32
    )
    with pytest.raises(QueueUnavailable, match="sealed archive boundary"):
        verify_inbox_archive_projection(
            reader, payload, **args, previous_payload=unsealed_previous
        )
    conflicting_previous = dict(
        previous, archive_head_sha256="ab" * 32
    )
    with pytest.raises(QueueUnavailable, match="conflicting archive boundary"):
        verify_inbox_archive_projection(
            reader, payload, **args, previous_payload=conflicting_previous
        )
    with pytest.raises(QueueUnavailable, match="identity mismatch"):
        verify_inbox_archive_projection(reader, payload, **{**args, "delivery_destination": "wrong-destination"})
    with pytest.raises(QueueUnavailable, match="identity mismatch"):
        verify_inbox_archive_projection(reader, payload, **{**args, "inbox_key": b"q" * 32})
    with pytest.raises(QueueUnavailable, match="identity mismatch"):
        verify_inbox_archive_projection(reader, payload, **{**args, "inbox_source_id": "other-source"})
    with pytest.raises(QueueUnavailable, match="identity mismatch"):
        verify_inbox_archive_projection(reader, payload, **{**args, "inbox_owner": "other-owner"})
    with pytest.raises(QueueUnavailable, match="key limit"):
        verify_inbox_archive_projection(reader, payload, **{**args, "max_keys": len(event_keys) - 1})
    forged = dict(payload)
    forged["partition_roots_sha256"] = dict(payload["partition_roots_sha256"])
    forged_key = bytes([event_keys[0][0]]) + hashlib.sha256(b"coherent-inbox-substitution").digest()[1:]
    forged_index = PartitionedExactTombstoneIndex("inbox_retired_event")
    forged_db = sqlite3.connect(":memory:")
    try:
        forged_db.execute("BEGIN")
        forged_index.bind(forged_db, binding=inbox_source.binding)
        forged_index.insert_many(forged_db, [forged_key, *event_keys[1:]])
        forged_audit = forged_index.audit(forged_db)
    finally:
        forged_db.close()
    forged["partition_roots_sha256"] = forged_audit["partition_roots_sha256"]
    forged["content_root_sha256"] = forged_audit["content_root_sha256"]
    with pytest.raises(QueueUnavailable, match="root mismatch"):
        verify_inbox_archive_projection(reader, forged, **args)
    inside = dict(payload, retention_cursor=1, retention_head_sha256="ab" * 32)
    with pytest.raises(QueueUnavailable, match="sealed archive boundary"):
        verify_inbox_archive_projection(reader, inside, **args)
    assert not list(tmp_path.glob("assistx-inbox-archive-proof-*"))


def test_inbox_archive_projection_supports_empty_retention_prefix(tmp_path, queue):
    from assistx.heavy_graph_restore import GraphArchiveReader
    from assistx.heavy_tombstone_continuity import verify_inbox_archive_projection

    inbox_source, delivery, sink, archive_root = setup_archive(queue)
    archive = open_archive(sink, archive_root)
    archive.tick()
    anchor = archive.audit()
    reader = GraphArchiveReader(
        archive_root, source_binding=sink.binding, source_key=sink.key,
        key=b"z" * 32, authorize=ALLOW, expected_cursor=anchor["cursor"],
        expected_head=anchor["head"],
    )
    index = PartitionedExactTombstoneIndex("inbox_retired_event")
    db = sqlite3.connect(":memory:")
    try:
        db.execute("BEGIN")
        index.bind(db, binding=inbox_source.binding)
        audit = index.audit(db)
    finally:
        db.close()
    payload = {
        "schema": "heavy-tombstone-checkpoint.v3",
        "namespace": "inbox_retired_event",
        "binding": inbox_source.binding,
        "key_epoch": KEY_EPOCH,
        "sequence": 0,
        "previous_receipt_sha256": None,
        "partition_count": 256,
        "tombstone_count": 0,
        "partition_counts": {f"{partition:02x}": 0 for partition in range(256)},
        "partition_roots_sha256": audit["partition_roots_sha256"],
        "content_root_sha256": audit["content_root_sha256"],
        "archive_cursor": anchor["cursor"],
        "archive_head_sha256": anchor["head"],
        "retention_cursor": 0,
        "retention_head_sha256": ZERO,
        "replica_receipt_sha256": REPLICA_RECEIPT,
        "cold_manifest_generation": None,
        "cold_manifest_sha256": None,
    }
    evidence = verify_inbox_archive_projection(
        reader, payload, inbox_binding=inbox_source.binding,
        inbox_key=inbox_source.key, inbox_source_id="source1", inbox_owner="a",
        delivery_destination=delivery.destination, scratch_root=tmp_path, max_keys=0,
    )
    assert evidence.projected_keys == 0


@pytest.mark.parametrize("namespace", ["inbox_retired_event", "inbox_retired_task"])
@pytest.mark.parametrize("case", ["valid", "substitution", "fork", "wrong_key", "wrong_destination", "byte_limit"])
def test_inbox_replica_handoff_restores_and_rederives_archive_projection(
    tmp_path, queue, namespace, case
):
    from assistx.heavy_graph_restore import GraphArchiveReader
    from assistx.heavy_graph_inbox import _FINAL_STATUSES
    from assistx.heavy_tombstone_continuity import verify_inbox_replica_handoff_from_custody
    from assistx.heavy_graph_delivery import _canonical as delivery_canonical

    inbox_source, delivery, sink, archive_root = setup_archive(queue)
    archive = open_archive(sink, archive_root)
    archive.tick()
    anchor = archive.audit()
    reader = GraphArchiveReader(
        archive_root, source_binding=sink.binding, source_key=sink.key,
        key=b"z" * 32, authorize=ALLOW, expected_cursor=anchor["cursor"],
        expected_head=anchor["head"],
    )
    events = [
        event
        for batches in reader.segments()
        for batch in batches
        for event in batch["payload"]["events"]
    ]
    if namespace == "inbox_retired_event":
        keys = [inbox_source._retired_event_key(event["event_id"]) for event in events]
    else:
        keys = [
            inbox_source._task_key(event["task_ref"])
            for event in events if event["status"] in _FINAL_STATUSES
        ]

    def snapshot(root, name, items):
        db = sqlite3.connect(tmp_path / (name + ".sqlite"))
        try:
            index = PartitionedExactTombstoneIndex(namespace)
            db.execute("BEGIN")
            index.bind(db, binding=inbox_source.binding)
            index.insert_many(db, items)
            cold = compact_partitioned_index_to_cold(
                root, index, db, key_epoch=KEY_EPOCH
            )
            db.commit()
            return cold
        finally:
            db.close()

    cold_root = tmp_path / "inbox-cold"
    old = snapshot(cold_root, "inbox-genesis", [])
    private, pinned, _, _, _ = setup()
    old_audit = with_retention_boundary(old.audit(), cursor=0, head=ZERO)
    genesis = payload_from_audit(old_audit, archive_cursor=0)
    genesis.update(
        namespace=namespace,
        binding=inbox_source.binding,
        cold_manifest_generation=old_audit["manifest_generation"],
        cold_manifest_sha256=old_audit["manifest_sha256"],
    )
    previous_raw = signed_receipt(private, pinned.key_id, genesis)
    current = verify_signed_receipt(previous_raw, pinned_key=pinned)

    items = keys
    if case == "substitution":
        items = [
            bytes([keys[0][0]]) + hashlib.sha256(b"forged-inbox-tombstone").digest()[1:],
            *keys[1:],
        ]
    candidate_root = (
        tmp_path / "forked-inbox-cold" if case == "fork" else cold_root
    )
    new = snapshot(candidate_root, "inbox-successor", items)
    replica_root = tmp_path / "inbox-nas-replica"
    replica_root.mkdir()
    replica = replicate_cold_snapshot(
        candidate_root, replica_root, namespace=namespace,
        binding=inbox_source.binding, key_epoch=KEY_EPOCH,
        replica_id="b" * 32,
    )
    audit = with_retention_boundary(
        new.audit(), cursor=anchor["cursor"], head=anchor["head"]
    )
    proposed = build_successor_payload_from_verified_replica(
        current, namespace=namespace, binding=inbox_source.binding,
        key_epoch=KEY_EPOCH, index_audit=audit,
        archive_cursor=anchor["cursor"], archive_head_sha256=anchor["head"],
        replica=replica,
    )

    custody_root = tmp_path / "inbox-source-custody"
    custody_root.mkdir(mode=0o700)
    custody_key = b"q" * 32 if case == "wrong_key" else inbox_source.key
    (custody_root / "inbox.key").write_bytes(custody_key)
    (custody_root / "inbox.key").chmod(0o600)
    identity = {
        "schema": "heavy-inbox-custody.v1",
        "source_id": "source1",
        "owner": "a",
        "binding": inbox_source.binding,
        "key_epoch": KEY_EPOCH,
    }
    (custody_root / "inbox.identity.json").write_bytes(
        delivery_canonical(identity).encode()
    )
    (custody_root / "inbox.identity.json").chmod(0o600)

    def verify():
        return verify_inbox_replica_handoff_from_custody(
            previous_raw, proposed, pinned_key=pinned,
            archive_reader=reader, inbox_custody_root=custody_root,
            authorize_inbox=lambda source_id, owner, binding: (
                source_id == "source1" and owner == "a"
                and binding == inbox_source.binding
            ),
            delivery_destination=(
                "wrong-destination" if case == "wrong_destination"
                else delivery.destination
            ),
            replica_root=replica_root, replica_id=replica.replica_id,
            scratch_root=tmp_path, max_keys=100,
            max_replica_bytes=1 if case == "byte_limit" else 10_000_000,
        )

    if case == "valid":
        result = verify()
        assert result.continuity.previous_rows == 0
        assert result.continuity.candidate_rows == len(keys)
        assert result.projection.projected_keys == len(keys)
        assert result.projection.namespace == namespace
        assert result.projection.payload_sha256 == result.continuity.candidate_payload_sha256
        assert result.replica_receipt_sha256 == replica.receipt_sha256
    else:
        error = {
            "substitution": "root mismatch",
            "fork": "cold manifest generation or digest regressed",
            "wrong_key": "identity differs from signed predecessor",
            "wrong_destination": "identity mismatch",
            "byte_limit": "byte limit",
        }[case]
        with pytest.raises(QueueUnavailable, match=error):
            verify()
    assert not list(tmp_path.glob("assistx-inbox-handoff-*"))
