import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.inference_attempt_ledger import AttemptDenied
from assistx.inference_attempt_witness import (
    WitnessStatement, WitnessedAttemptLedger, state_root,
)
from test_inference_dispatch_fence import args, lab  # noqa: F401


class SyntheticWitness:
    """Test double only; not an independent durable witness implementation."""

    def __init__(self, root):
        self.key = Ed25519PrivateKey.generate()
        self.root = root
        self.generation = 0
        self.lock = threading.Lock()
        self.mode = None
        self.last = None

    def statement(self, authority_id, nonce):
        value = WitnessStatement(authority_id, self.generation, self.root, nonce, b"")
        return replace(value, signature=self.key.sign(value.message()))

    def read(self, authority_id, nonce):
        if self.mode == "offline":
            raise OSError("private diagnostic")
        if self.mode == "replay":
            return self.last
        value = self.statement(authority_id, nonce)
        self.last = value
        if self.mode == "forged":
            return replace(value, signature=b"x" * 64)
        return value

    def advance(self, authority_id, expected_generation, expected_root, next_root, nonce):
        with self.lock:
            if self.mode == "refuse" or (expected_generation, expected_root) != (self.generation, self.root):
                raise RuntimeError("CAS refused")
            self.generation += 1
            self.root = next_root
            if self.mode == "lost":
                raise TimeoutError("advanced but response lost")
            return self.statement(authority_id, nonce)


@pytest.fixture
def anchored(lab):
    base, signer, claims, grant, binding = lab
    with sqlite3.connect(base.path) as conn:
        witness = SyntheticWitness(state_root(conn))
    ledger = WitnessedAttemptLedger(base.path, "lab", base.verifier,
                                     witness=witness, witness_key=witness.key.public_key())
    return ledger, signer.encode(claims), grant, binding, witness


def test_spend_consume_reopen_and_revoke_advance_witness(anchored):
    ledger, token, grant, binding, witness = anchored
    assert ledger.reserve(token, **args(binding)) == 1
    reopened = WitnessedAttemptLedger(ledger.path, "lab", ledger.verifier,
                                       witness=witness, witness_key=witness.key.public_key())
    assert reopened.consume_dispatch(token, **args(binding)) == 1
    reopened.revoke(grant)
    assert witness.generation == 3
    with sqlite3.connect(ledger.path) as conn:
        assert state_root(conn) == witness.root
    with pytest.raises(AttemptDenied):
        reopened.reserve(token, **args(binding, request_id="r2"))
    assert witness.generation == 3


def test_older_database_snapshot_cannot_replenish_budget(anchored):
    ledger, token, _, binding, witness = anchored
    snapshot = ledger.path.read_bytes()
    ledger.reserve(token, **args(binding))
    ledger.path.write_bytes(snapshot)
    with pytest.raises(AttemptDenied, match="witness_state_mismatch"):
        ledger.reserve(token, **args(binding))
    assert witness.generation == 1


def test_consumed_reservation_cannot_be_resurrected(anchored):
    ledger, token, _, binding, witness = anchored
    ledger.reserve(token, **args(binding))
    snapshot = ledger.path.read_bytes()
    ledger.consume_dispatch(token, **args(binding))
    ledger.path.write_bytes(snapshot)
    with pytest.raises(AttemptDenied, match="witness_state_mismatch"):
        ledger.consume_dispatch(token, **args(binding))
    assert witness.generation == 2


@pytest.mark.parametrize("mode", ["offline", "forged", "refuse", "replay"])
def test_witness_failure_does_not_spend(anchored, mode):
    ledger, token, _, binding, witness = anchored
    witness.last = witness.statement("lab", "old-nonce")
    witness.mode = mode
    with pytest.raises(AttemptDenied):
        ledger.reserve(token, **args(binding))
    assert witness.generation == 0
    with sqlite3.connect(ledger.path) as conn:
        assert conn.execute("SELECT spent FROM grants").fetchone() == (0,)
        assert state_root(conn) == witness.root


def test_lost_advance_response_rolls_back_local_write_and_holds(anchored):
    ledger, token, _, binding, witness = anchored
    witness.mode = "lost"
    with pytest.raises(AttemptDenied, match="witness_advance_uncertain"):
        ledger.reserve(token, **args(binding))
    assert witness.generation == 1
    witness.mode = None
    with sqlite3.connect(ledger.path) as conn:
        assert conn.execute("SELECT spent FROM grants").fetchone() == (0,)
        assert state_root(conn) != witness.root
    with pytest.raises(AttemptDenied, match="witness_state_mismatch"):
        ledger.reserve(token, **args(binding))


def test_schema_and_counter_tamper_holds(anchored):
    ledger, token, _, binding, witness = anchored
    ledger.reserve(token, **args(binding))
    with sqlite3.connect(ledger.path) as conn:
        conn.execute("UPDATE grants SET spent=0")
    with pytest.raises(AttemptDenied, match="witness_state_mismatch"):
        ledger.reserve(token, **args(binding, request_id="r2"))
    assert witness.generation == 1


def test_concurrent_witnessed_consumers_only_one_wins(anchored):
    ledger, token, _, binding, witness = anchored
    ledger.reserve(token, **args(binding))

    def consume(_):
        try:
            return ledger.consume_dispatch(token, **args(binding))
        except AttemptDenied:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(consume, range(16)))
    assert results.count(1) == 1 and results.count(None) == 15
    assert witness.generation == 2
