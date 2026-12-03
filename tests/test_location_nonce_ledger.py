from concurrent.futures import ThreadPoolExecutor
import sqlite3
from uuid import uuid4

import pytest

from assistx.location_nonce_ledger import LocationNonceLedger, WINDOW_MS
from assistx import location_nonce_ledger as module


def consume(ledger, nonce="a"*32, *, now=100000, ts=100000, owner="fixture"):
    return ledger.consume(owner, "device:v1:"+"b"*32, nonce, timestamp_ms=ts, clock_ms=lambda: now)


def test_restart_and_concurrent_instances_only_one_commit(tmp_path):
    path = tmp_path / "nonces.sqlite"
    first = LocationNonceLedger.provision(path)
    replicas = [LocationNonceLedger(path, first.expected_id) for _ in range(16)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(consume, replicas))
    assert results.count(True) == 1
    assert not consume(LocationNonceLedger(path, first.expected_id))
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM consumed").fetchone() == (1,)
    assert b"fixture" not in path.read_bytes()
    with pytest.raises(FileExistsError):
        LocationNonceLedger.provision(path)


def test_missing_wrong_corrupt_and_replaced_ledgers_deny(tmp_path):
    path = tmp_path / "nonces.sqlite"
    missing = LocationNonceLedger(path, uuid4())
    assert not consume(missing)
    assert not path.exists()
    first = LocationNonceLedger.provision(path)
    assert not consume(LocationNonceLedger(path, uuid4()))
    path.unlink()
    other = LocationNonceLedger.provision(path)
    assert other.expected_id != first.expected_id
    assert not consume(first)
    path.write_bytes(b"corrupt")
    assert not consume(other)
    assert path.read_bytes() == b"corrupt"


def test_clock_rollback_expiry_boundary_and_capacity(tmp_path, monkeypatch):
    ledger = LocationNonceLedger.provision(tmp_path / "nonces.sqlite")
    monkeypatch.setattr(module, "MAX_NONCES", 2)
    assert consume(ledger)
    assert not consume(ledger, "b"*32, now=99999, ts=99999)
    assert consume(ledger, "b"*32)
    assert not consume(ledger, "c"*32, now=100001, ts=100001)
    assert not consume(ledger, now=100000+WINDOW_MS)
    assert not consume(ledger, "c"*32, now=100000+WINDOW_MS, ts=100000+WINDOW_MS)
    assert consume(ledger, "c"*32, now=100001+WINDOW_MS, ts=100001+WINDOW_MS)
    assert not consume(ledger, now=100000, ts=100000)
    assert not consume(ledger, "d"*32, now=200000, ts=200001)


def test_lock_contention_or_nonprivate_file_denies(tmp_path):
    path = tmp_path / "nonces.sqlite"
    ledger = LocationNonceLedger.provision(path)
    with sqlite3.connect(path, isolation_level=None) as conn:
        conn.execute("BEGIN IMMEDIATE")
        assert not consume(ledger)
        conn.rollback()
    assert consume(ledger)
    path.chmod(0o644)
    assert not consume(ledger, "b"*32)
    path.chmod(0o600)
    alias = tmp_path / "alias.sqlite"
    alias.symlink_to(path)
    assert not consume(LocationNonceLedger(alias, ledger.expected_id))
