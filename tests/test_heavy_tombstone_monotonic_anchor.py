import hashlib
import io
import os
import shutil
import sqlite3
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.heavy_task_queue import QueueUnavailable
from assistx.heavy_tombstone_monotonic_anchor import (
    ExternallyAnchoredMonotonicWitness,
    HTTPSMonotonicAnchorClient,
    SQLiteMonotonicAnchorStore,
    create_anchor_app,
    verify_anchor_receipt,
)
from assistx.heavy_tombstone_witness import publish_successor, verify_signed_receipt
from assistx.heavy_tombstone_witness_sqlite import SQLiteMonotonicCheckpointWitness
from test_heavy_task_queue import queue
from test_heavy_tombstone_witness import candidate, setup


def allow_all(*_args):
    return True


def stores(tmp_path):
    witness_key, pinned_witness, _, genesis_raw, current = setup()
    witness_path = tmp_path / "witness.sqlite3"
    witness = SQLiteMonotonicCheckpointWitness.create(
        witness_path,
        key_id=pinned_witness.key_id,
        private_key=witness_key,
        genesis_payload=current.payload,
        authorize=allow_all,
    )
    anchor_key = Ed25519PrivateKey.generate()
    anchor_path = tmp_path / "anchor.sqlite3"
    anchor = SQLiteMonotonicAnchorStore.create(
        anchor_path,
        anchor_id="assistx-tombstone-prod",
        key_id="anchor-key-01",
        private_key=anchor_key,
        pinned_witness_key=pinned_witness,
        genesis_witness_receipt=genesis_raw,
        authorize=allow_all,
    )
    wrapper = ExternallyAnchoredMonotonicWitness(
        witness,
        anchor=anchor,
        pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
    )
    return witness_path, witness, anchor, wrapper, pinned_witness, current


def test_anchor_genesis_and_successor_are_signed_and_chain_linked(tmp_path):
    _, witness, anchor, wrapper, pinned_witness, current = stores(tmp_path)
    genesis_raw = anchor.read_latest()
    genesis = verify_anchor_receipt(
        genesis_raw,
        pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
        expected_anchor_id=anchor.anchor_id,
    )
    assert genesis.sequence == 0
    assert genesis.witness.digest_sha256 == current.digest_sha256

    committed = publish_successor(
        wrapper,
        candidate(current, [b"\x01" + b"a" * 31]),
        pinned_key=pinned_witness,
    )
    latest_raw = anchor.read_latest()
    latest = verify_anchor_receipt(
        latest_raw,
        pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
        expected_anchor_id=anchor.anchor_id,
    )
    assert latest.sequence == 1
    assert latest.previous_anchor_sha256 == genesis.digest_sha256
    assert latest.witness.digest_sha256 == committed.digest_sha256
    assert verify_signed_receipt(witness.read_latest(), pinned_key=pinned_witness).digest_sha256 == committed.digest_sha256


def test_restoring_old_local_witness_backup_recovers_from_external_high_water(tmp_path):
    witness_path, witness, anchor, wrapper, pinned_witness, current = stores(tmp_path)
    backup = tmp_path / "witness-genesis-backup.sqlite3"
    shutil.copy2(witness_path, backup)

    first = publish_successor(
        wrapper,
        candidate(current, [b"\x11" + b"x" * 31]),
        pinned_key=pinned_witness,
    )
    second = publish_successor(
        wrapper,
        candidate(first, [b"\x11" + b"x" * 31, b"\x22" + b"y" * 31], archive_cursor=20),
        pinned_key=pinned_witness,
    )

    # Simulate disaster recovery restoring a perfectly valid but stale SQLite backup.
    os.replace(backup, witness_path)
    recovered = verify_signed_receipt(wrapper.read_latest(), pinned_key=pinned_witness)

    assert recovered.digest_sha256 == second.digest_sha256
    assert recovered.payload["sequence"] == 2
    assert verify_signed_receipt(witness.read_latest(), pinned_key=pinned_witness).digest_sha256 == second.digest_sha256
    assert anchor.read_latest() is not None


def test_anchor_first_commit_with_lost_local_append_is_replayed_on_restart(tmp_path):
    _, witness, anchor, wrapper, pinned_witness, current = stores(tmp_path)
    original = witness._append_anchored_receipt
    calls = {"count": 0}

    def fail_once(**kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            raise OSError("simulated process failure after anchor commit")
        return original(**kwargs)

    witness._append_anchored_receipt = fail_once
    next_payload = candidate(current, [b"\x31" + b"z" * 31])
    with pytest.raises(OSError, match="after anchor commit"):
        wrapper.compare_and_swap(
            expected_sequence=0,
            expected_receipt_sha256=current.digest_sha256,
            payload=next_payload,
        )

    # The external anchor is already ahead. A fresh read replays the signed receipt.
    witness._append_anchored_receipt = original
    recovered = verify_signed_receipt(wrapper.read_latest(), pinned_key=pinned_witness)
    assert recovered.payload["sequence"] == 1
    assert recovered.payload["tombstone_count"] == 1
    assert calls["count"] == 1


def test_anchor_rejects_stale_and_competing_cas(tmp_path):
    _, _, anchor, wrapper, pinned_witness, current = stores(tmp_path)
    head = verify_anchor_receipt(
        anchor.read_latest(), pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness, expected_anchor_id=anchor.anchor_id,
    )
    candidate_a = candidate(current, [b"\x41" + b"a" * 31])
    candidate_b = candidate(current, [b"\x42" + b"b" * 31])
    # The store's witness key is the one used to sign genesis; use its backend helper.
    witness_raw_a = wrapper._backend._prepare_successor_receipt(
        expected_sequence=0, expected_receipt_sha256=current.digest_sha256, payload=candidate_a
    )
    witness_raw_b = wrapper._backend._prepare_successor_receipt(
        expected_sequence=0, expected_receipt_sha256=current.digest_sha256, payload=candidate_b
    )
    barrier = Barrier(2)

    def attempt(raw):
        barrier.wait()
        return anchor.compare_and_swap(
            expected_sequence=0,
            expected_anchor_sha256=head.digest_sha256,
            witness_receipt=raw,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt, witness_raw_a), pool.submit(attempt, witness_raw_b)]
        results = []
        for future in futures:
            try:
                results.append(future.result())
            except QueueUnavailable as exc:
                results.append(exc)
    assert sum(isinstance(item, bytes) for item in results) == 1
    assert sum(isinstance(item, QueueUnavailable) for item in results) == 1

    with pytest.raises(QueueUnavailable, match="CAS conflict"):
        anchor.compare_and_swap(
            expected_sequence=0,
            expected_anchor_sha256=head.digest_sha256,
            witness_receipt=witness_raw_a,
        )


def test_anchor_history_rejects_wrong_local_ancestor(tmp_path):
    _, _, anchor, wrapper, pinned_witness, current = stores(tmp_path)
    first = publish_successor(wrapper, candidate(current, [b"\x51" + b"c" * 31]), pinned_key=pinned_witness)
    with pytest.raises(QueueUnavailable, match="not an ancestor"):
        anchor.read_history_after(
            expected_sequence=0,
            expected_witness_receipt_sha256="00" * 32,
        )
    records = anchor.read_history_after(
        expected_sequence=0,
        expected_witness_receipt_sha256=current.digest_sha256,
    )
    assert len(records) == 2
    assert verify_anchor_receipt(
        records[-1], pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness, expected_anchor_id=anchor.anchor_id,
    ).witness.digest_sha256 == first.digest_sha256


class _Response:
    def __init__(self, response):
        self._response = response
        self.status = response.status_code
        self.headers = response.headers

    def getcode(self):
        return self.status

    def read(self, limit=-1):
        return self._response.content if limit < 0 else self._response.content[:limit]

    def close(self):
        self._response.close()


class _ASGIOpener:
    def __init__(self, client):
        self.client = client

    def open(self, request, timeout):
        response = self.client.request(
            request.method,
            request.full_url,
            content=request.data,
            headers={**dict(request.header_items()), "X-Test-Anchor-Identity": "test-client"},
        )
        if response.status_code >= 400:
            raise urllib.error.HTTPError(
                request.full_url,
                response.status_code,
                "test anchor error",
                response.headers,
                io.BytesIO(response.content),
            )
        return _Response(response)


def test_https_anchor_client_contract_through_authenticated_service_api(tmp_path):
    _, witness, anchor, _, pinned_witness, current = stores(tmp_path)
    app = create_anchor_app(
        anchor,
        authorize_request=lambda request: request.headers.get("x-test-anchor-identity") == "test-client",
    )
    test_client = TestClient(app)
    client = HTTPSMonotonicAnchorClient(
        "https://anchor.example.test",
        anchor_id=anchor.anchor_id,
        pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
        ca_file="unused-injected-test-opener",
        client_cert="unused-injected-test-opener",
        client_key="unused-injected-test-opener",
        opener=_ASGIOpener(test_client),
    )

    genesis_raw = client.read_latest()
    genesis = verify_anchor_receipt(
        genesis_raw, pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness, expected_anchor_id=anchor.anchor_id,
    )
    candidate_payload = candidate(current, [b"\x61" + b"d" * 31])
    witness_raw = witness._prepare_successor_receipt(
        expected_sequence=0,
        expected_receipt_sha256=current.digest_sha256,
        payload=candidate_payload,
    )
    next_raw = client.compare_and_swap(
        expected_sequence=0,
        expected_anchor_sha256=genesis.digest_sha256,
        witness_receipt=witness_raw,
    )
    history = client.read_history_after(
        expected_sequence=0,
        expected_witness_receipt_sha256=current.digest_sha256,
    )
    assert len(history) == 2
    assert verify_anchor_receipt(
        next_raw, pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness, expected_anchor_id=anchor.anchor_id,
    ).sequence == 1
    test_client.close()


def test_anchor_api_rejects_unauthorized_clients(tmp_path):
    _, _, anchor, _, _, _ = stores(tmp_path)
    app = create_anchor_app(anchor, authorize_request=lambda request: False)
    response = TestClient(app).get(f"/v1/anchors/{anchor.anchor_id}/head")
    assert response.status_code == 403


def test_anchor_receipt_rejects_wrong_pinned_anchor_key(tmp_path):
    _, _, anchor, _, pinned_witness, _ = stores(tmp_path)
    raw = anchor.read_latest()
    wrong_private = Ed25519PrivateKey.generate()
    wrong_public = wrong_private.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    from assistx.heavy_tombstone_monotonic_anchor import PinnedAnchorKey
    wrong_pin = PinnedAnchorKey("anchor-key-01", wrong_public, hashlib.sha256(wrong_public).hexdigest())
    with pytest.raises(QueueUnavailable, match="signature invalid"):
        verify_anchor_receipt(
            raw, pinned_anchor_key=wrong_pin, pinned_witness_key=pinned_witness,
            expected_anchor_id=anchor.anchor_id,
        )


def test_restoring_old_external_anchor_backup_is_detected_when_local_is_ahead(tmp_path):
    _, witness, anchor, wrapper, pinned_witness, current = stores(tmp_path)
    backup = tmp_path / "anchor-genesis-backup.sqlite3"
    shutil.copy2(anchor.path, backup)
    publish_successor(
        wrapper,
        candidate(current, [b"\x71" + b"e" * 31]),
        pinned_key=pinned_witness,
    )

    os.replace(backup, anchor.path)
    with pytest.raises(QueueUnavailable, match="local witness is ahead"):
        wrapper.read_latest()
    assert verify_signed_receipt(witness.read_latest(), pinned_key=pinned_witness).payload["sequence"] == 1


def test_anchor_receipt_tampering_is_detected_on_read(tmp_path):
    _, _, anchor, _, _, _ = stores(tmp_path)
    connection = sqlite3.connect(anchor.path)
    try:
        connection.execute("DROP TRIGGER anchor_receipt_no_update")
        connection.execute("UPDATE anchor_receipt SET digest_sha256=? WHERE sequence=0", ("00" * 32,))
        connection.execute(
            "CREATE TRIGGER anchor_receipt_no_update BEFORE UPDATE ON anchor_receipt "
            "BEGIN SELECT RAISE(ABORT,'append-only anchor'); END"
        )
        connection.commit()
    finally:
        connection.close()
    with pytest.raises(QueueUnavailable, match="digest or sequence mismatch"):
        anchor.read_latest()


def test_anchor_private_key_file_loading_requires_private_custody(tmp_path):
    witness_key, pinned_witness, _, genesis_raw, _ = setup()
    anchor_key = Ed25519PrivateKey.generate()
    key_path = tmp_path / "anchor-ed25519.pem"
    key_path.write_bytes(anchor_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ))
    key_path.chmod(0o600)
    anchor_path = tmp_path / "anchor.sqlite3"
    anchor = SQLiteMonotonicAnchorStore.create(
        anchor_path,
        anchor_id="assistx-tombstone-prod",
        key_id="anchor-key-01",
        private_key=anchor_key,
        pinned_witness_key=pinned_witness,
        genesis_witness_receipt=genesis_raw,
        authorize=allow_all,
    )
    loaded = SQLiteMonotonicAnchorStore.from_private_key_file(
        anchor_path,
        anchor_id=anchor.anchor_id,
        private_key_path=key_path,
        pinned_witness_key=pinned_witness,
        authorize=allow_all,
    )
    assert loaded.read_latest() == anchor.read_latest()


def test_https_anchor_client_rejects_plain_http_and_unsafe_client_key(tmp_path):
    _, _, anchor, _, pinned_witness, _ = stores(tmp_path)
    with pytest.raises(ValueError, match="HTTPS"):
        HTTPSMonotonicAnchorClient(
            "http://anchor.example.test",
            anchor_id=anchor.anchor_id,
            pinned_anchor_key=anchor.pinned_anchor_key,
            pinned_witness_key=pinned_witness,
            ca_file=tmp_path / "ca.pem",
            client_cert=tmp_path / "client.pem",
            client_key=tmp_path / "client.key",
        )
    ca = tmp_path / "ca.pem"
    cert = tmp_path / "client.pem"
    key = tmp_path / "client.key"
    for path in (ca, cert, key):
        path.write_text("placeholder")
        path.chmod(0o600)
    key.chmod(0o644)
    with pytest.raises(QueueUnavailable, match="TLS credential custody invalid"):
        HTTPSMonotonicAnchorClient(
            "https://anchor.example.test",
            anchor_id=anchor.anchor_id,
            pinned_anchor_key=anchor.pinned_anchor_key,
            pinned_witness_key=pinned_witness,
            ca_file=ca,
            client_cert=cert,
            client_key=key,
        )


def test_https_anchor_client_paginates_history_without_losing_chain_links(tmp_path):
    _, witness, anchor, _, pinned_witness, current = stores(tmp_path)
    app = create_anchor_app(
        anchor,
        authorize_request=lambda request: request.headers.get("x-test-anchor-identity") == "test-client",
    )
    test_client = TestClient(app)
    client = HTTPSMonotonicAnchorClient(
        "https://anchor.example.test",
        anchor_id=anchor.anchor_id,
        pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
        ca_file="unused-injected-test-opener",
        client_cert="unused-injected-test-opener",
        client_key="unused-injected-test-opener",
        opener=_ASGIOpener(test_client),
    )
    wrapped = ExternallyAnchoredMonotonicWitness(
        witness,
        anchor=client,
        pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
    )
    previous = current
    keys = []
    for sequence in range(1, 5):
        keys.append(bytes([sequence]) + bytes([sequence + 10]) * 31)
        next_payload = candidate(previous, keys, archive_cursor=10)
        previous = publish_successor(wrapped, next_payload, pinned_key=pinned_witness)

    history = client.read_history_after(
        expected_sequence=0,
        expected_witness_receipt_sha256=current.digest_sha256,
    )
    verified = [
        verify_anchor_receipt(
            raw,
            pinned_anchor_key=anchor.pinned_anchor_key,
            pinned_witness_key=pinned_witness,
            expected_anchor_id=anchor.anchor_id,
        )
        for raw in history
    ]
    assert [item.sequence for item in verified] == [0, 1, 2, 3, 4]
    assert verified[-1].witness.digest_sha256 == previous.digest_sha256
    test_client.close()


def test_source_completeness_policy_is_anchored_before_local_witness_publication(tmp_path, queue):
    from assistx.heavy_tombstone_witness_source import (
        SourceCompletenessEnforcingWitness,
        WitnessSourceCompletenessGate,
    )
    from test_heavy_tombstone_witness_source import candidate_for, staging_fixture, witness_for

    sink, source, report, _ = staging_fixture(tmp_path, queue)
    pinned_witness, fake_backend, current = witness_for("staging_retired_node", sink.binding)
    witness_path = tmp_path / "source-gated-witness.sqlite3"
    witness = SQLiteMonotonicCheckpointWitness.create(
        witness_path,
        key_id=pinned_witness.key_id,
        private_key=fake_backend.private_key,
        genesis_payload=current.payload,
        authorize=allow_all,
    )
    anchor_key = Ed25519PrivateKey.generate()
    anchor = SQLiteMonotonicAnchorStore.create(
        tmp_path / "source-gated-anchor.sqlite3",
        anchor_id="assistx-tombstone-source-gate",
        key_id="anchor-source-gate-01",
        private_key=anchor_key,
        pinned_witness_key=pinned_witness,
        genesis_witness_receipt=fake_backend.latest,
        authorize=allow_all,
    )
    external = ExternallyAnchoredMonotonicWitness(
        witness,
        anchor=anchor,
        pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
    )
    service = SourceCompletenessEnforcingWitness(
        external,
        pinned_key=pinned_witness,
        gate=WitnessSourceCompletenessGate(staging=source),
    )
    payload = candidate_for("staging_retired_node", sink.binding, report, current)

    committed = publish_successor(service, payload, pinned_key=pinned_witness)
    anchored = verify_anchor_receipt(
        anchor.read_latest(), pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness, expected_anchor_id=anchor.anchor_id,
    )
    assert committed.digest_sha256 == anchored.witness.digest_sha256
    assert anchored.sequence == 1


def test_source_completeness_rejection_does_not_advance_external_anchor(tmp_path, queue):
    from assistx.heavy_tombstone_witness_source import (
        SourceCompletenessEnforcingWitness,
        WitnessSourceCompletenessGate,
    )
    from test_heavy_tombstone_source_completeness import substitute_one_index_key
    from test_heavy_tombstone_witness_source import candidate_for, staging_fixture, witness_for

    sink, source, report, index = staging_fixture(tmp_path, queue)
    pinned_witness, fake_backend, current = witness_for("staging_retired_node", sink.binding)
    witness = SQLiteMonotonicCheckpointWitness.create(
        tmp_path / "rejected-witness.sqlite3",
        key_id=pinned_witness.key_id,
        private_key=fake_backend.private_key,
        genesis_payload=current.payload,
        authorize=allow_all,
    )
    anchor = SQLiteMonotonicAnchorStore.create(
        tmp_path / "rejected-anchor.sqlite3",
        anchor_id="assistx-tombstone-reject-gate",
        key_id="anchor-reject-01",
        private_key=Ed25519PrivateKey.generate(),
        pinned_witness_key=pinned_witness,
        genesis_witness_receipt=fake_backend.latest,
        authorize=allow_all,
    )
    external = ExternallyAnchoredMonotonicWitness(
        witness,
        anchor=anchor,
        pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
    )
    service = SourceCompletenessEnforcingWitness(
        external,
        pinned_key=pinned_witness,
        gate=WitnessSourceCompletenessGate(staging=source),
    )
    payload = candidate_for("staging_retired_node", sink.binding, report, current)
    anchor_before = anchor.read_latest()
    witness_before = witness.read_latest()
    substitute_one_index_key(sink.path, index)

    with pytest.raises(QueueUnavailable, match="source-completeness preflight rejected"):
        publish_successor(service, payload, pinned_key=pinned_witness)

    assert anchor.read_latest() == anchor_before
    assert witness.read_latest() == witness_before


def test_anchor_genesis_publication_never_overwrites_existing_path(tmp_path):
    witness_key, pinned_witness, _, genesis_raw, _ = setup()
    target = tmp_path / "existing-anchor.sqlite3"
    original = b"existing protected file"
    target.write_bytes(original)
    target.chmod(0o600)
    with pytest.raises(QueueUnavailable, match="already exists"):
        SQLiteMonotonicAnchorStore.create(
            target,
            anchor_id="assistx-tombstone-prod",
            key_id="anchor-key-01",
            private_key=Ed25519PrivateKey.generate(),
            pinned_witness_key=pinned_witness,
            genesis_witness_receipt=genesis_raw,
            authorize=allow_all,
        )
    assert target.read_bytes() == original
    assert not list(tmp_path.glob(".existing-anchor.sqlite3.*.staging"))
