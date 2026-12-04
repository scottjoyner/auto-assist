import hashlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.heavy_task_queue import QueueUnavailable
from assistx.heavy_tombstone_witness import publish_successor, verify_signed_receipt
from assistx.heavy_tombstone_witness_sqlite import SQLiteMonotonicCheckpointWitness
from test_heavy_tombstone_witness import candidate, setup
from test_heavy_tombstone_witness_source import (
    candidate_for,
    staging_fixture,
    witness_for,
)
from assistx.heavy_tombstone_witness_source import (
    SourceCompletenessEnforcingWitness,
    WitnessSourceCompletenessGate,
)
from test_heavy_task_queue import queue


def allow_all(*_args):
    return True


def new_store(tmp_path):
    private_key, pinned, _, _, current = setup()
    path = tmp_path / "witness.sqlite3"
    store = SQLiteMonotonicCheckpointWitness.create(
        path,
        key_id=pinned.key_id,
        private_key=private_key,
        genesis_payload=current.payload,
        authorize=allow_all,
    )
    return path, private_key, pinned, current, store


def test_sqlite_witness_genesis_and_successor_survive_reopen(tmp_path):
    path, private_key, pinned, current, store = new_store(tmp_path)
    genesis = verify_signed_receipt(store.read_latest(), pinned_key=pinned)
    assert genesis.digest_sha256 == current.digest_sha256
    next_payload = candidate(current, [b"\x01" + b"a" * 31, b"\xff" + b"b" * 31])

    committed = publish_successor(store, next_payload, pinned_key=pinned)
    reopened = SQLiteMonotonicCheckpointWitness(
        path, private_key=private_key, authorize=allow_all
    )
    recovered = verify_signed_receipt(reopened.read_latest(), pinned_key=pinned)

    assert committed.payload["sequence"] == 1
    assert recovered.digest_sha256 == committed.digest_sha256
    assert recovered.payload["tombstone_count"] == 2


def test_sqlite_witness_serializes_competing_cas_requests(tmp_path):
    _, _, pinned, current, store = new_store(tmp_path)
    first = candidate(current, [b"\x11" + b"x" * 31])
    second = candidate(current, [b"\x22" + b"y" * 31])
    barrier = Barrier(2)

    def attempt(payload):
        barrier.wait()
        return store.compare_and_swap(
            expected_sequence=0,
            expected_receipt_sha256=current.digest_sha256,
            payload=payload,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt, first), pool.submit(attempt, second)]
        results = []
        for future in futures:
            try:
                results.append(future.result())
            except QueueUnavailable as exc:
                results.append(exc)

    assert sum(isinstance(value, bytes) for value in results) == 1
    assert sum(isinstance(value, QueueUnavailable) for value in results) == 1
    latest = verify_signed_receipt(store.read_latest(), pinned_key=pinned)
    assert latest.payload["sequence"] == 1


def test_sqlite_witness_rejects_stale_predecessor_without_appending(tmp_path):
    _, _, pinned, current, store = new_store(tmp_path)
    next_payload = candidate(current, [b"\x31" + b"z" * 31])
    publish_successor(store, next_payload, pinned_key=pinned)

    with pytest.raises(QueueUnavailable, match="CAS conflict"):
        store.compare_and_swap(
            expected_sequence=0,
            expected_receipt_sha256=current.digest_sha256,
            payload=candidate(current, [b"\x32" + b"q" * 31]),
        )

    assert verify_signed_receipt(store.read_latest(), pinned_key=pinned).payload["sequence"] == 1


def test_sqlite_witness_receipt_log_is_append_only(tmp_path):
    path, _, _, _, _ = new_store(tmp_path)
    connection = sqlite3.connect(path)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute("DELETE FROM witness_receipt")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            connection.execute("UPDATE witness_receipt SET created_ns=created_ns+1")
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            connection.execute("UPDATE witness_meta SET key_id='changed'")
    finally:
        connection.close()


def test_sqlite_witness_fails_closed_when_trigger_inventory_is_tampered(tmp_path):
    path, private_key, _, _, store = new_store(tmp_path)
    connection = sqlite3.connect(path)
    try:
        connection.execute("DROP TRIGGER witness_receipt_no_delete")
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(QueueUnavailable, match="trigger inventory"):
        SQLiteMonotonicCheckpointWitness(
            path, private_key=private_key, authorize=allow_all
        )


def test_sqlite_witness_recovers_committed_receipt_after_lost_response(tmp_path):
    path, private_key, pinned, current, store = new_store(tmp_path)
    next_payload = candidate(current, [b"\x41" + b"r" * 31])

    # The caller discards the successful response, simulating a lost reply after commit.
    store.compare_and_swap(
        expected_sequence=0,
        expected_receipt_sha256=current.digest_sha256,
        payload=next_payload,
    )
    restarted = SQLiteMonotonicCheckpointWitness(
        path, private_key=private_key, authorize=allow_all
    )
    latest = verify_signed_receipt(restarted.read_latest(), pinned_key=pinned)
    assert latest.payload["sequence"] == 1
    assert latest.payload["previous_receipt_sha256"] == current.digest_sha256


def test_sqlite_witness_can_load_private_key_from_custodied_pem(tmp_path):
    private_key, pinned, _, _, current = setup()
    key_path = tmp_path / "witness-ed25519.pem"
    key_path.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    key_path.chmod(0o600)
    path = tmp_path / "witness.sqlite3"
    SQLiteMonotonicCheckpointWitness.create(
        path,
        key_id=pinned.key_id,
        private_key=private_key,
        genesis_payload=current.payload,
        authorize=allow_all,
    )

    loaded = SQLiteMonotonicCheckpointWitness.from_private_key_file(
        path, private_key_path=key_path, authorize=allow_all
    )
    assert verify_signed_receipt(loaded.read_latest(), pinned_key=pinned).payload["sequence"] == 0


def test_source_completeness_gate_commits_through_durable_sqlite_witness(tmp_path, queue):
    sink, source, report, _ = staging_fixture(tmp_path, queue)
    pinned, fake_backend, current = witness_for("staging_retired_node", sink.binding)
    path = tmp_path / "durable-witness.sqlite3"
    backend = SQLiteMonotonicCheckpointWitness.create(
        path,
        key_id=pinned.key_id,
        private_key=fake_backend.private_key,
        genesis_payload=current.payload,
        authorize=allow_all,
    )
    payload = candidate_for("staging_retired_node", sink.binding, report, current)
    service = SourceCompletenessEnforcingWitness(
        backend,
        pinned_key=pinned,
        gate=WitnessSourceCompletenessGate(staging=source),
    )

    committed = publish_successor(service, payload, pinned_key=pinned)
    restarted = SQLiteMonotonicCheckpointWitness(
        path, private_key=fake_backend.private_key, authorize=allow_all
    )
    recovered = verify_signed_receipt(restarted.read_latest(), pinned_key=pinned)

    assert committed.payload["sequence"] == 1
    assert recovered.digest_sha256 == committed.digest_sha256
    assert recovered.payload["tombstone_count"] == report["partitioned_index_rows"]
