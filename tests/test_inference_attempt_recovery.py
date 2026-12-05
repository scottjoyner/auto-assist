import sqlite3

import pytest

from assistx.inference_attempt_ledger import AttemptDenied
from assistx.inference_attempt_recovery import RecoverableWitnessedAttemptLedger
from assistx.inference_attempt_witness import state_root
from test_inference_attempt_witness import anchored  # noqa: F401
from test_inference_dispatch_fence import args, lab  # noqa: F401


@pytest.fixture
def recoverable(anchored, tmp_path):
    base, token, grant, binding, witness = anchored
    capsules = tmp_path / "capsules"
    capsules.mkdir(mode=0o700)
    ledger = RecoverableWitnessedAttemptLedger(
        base.path, "lab", base.verifier, witness=witness,
        witness_key=witness.key.public_key(), capsule_directory=capsules,
    )
    return ledger, token, grant, binding, witness, capsules


def test_lost_witness_ack_recovers_exact_spent_state(recoverable, tmp_path):
    ledger, token, _, binding, witness, _ = recoverable
    witness.mode = "lost"
    with pytest.raises(AttemptDenied, match="witness_advance_uncertain"):
        ledger.reserve(token, **args(binding))
    original = ledger.path.read_bytes()
    witness.mode = None
    target = tmp_path / "recovered.sqlite"
    assert ledger.export_candidate(target) == (1, witness.root)
    assert ledger.path.read_bytes() == original
    with sqlite3.connect(target) as conn:
        assert state_root(conn) == witness.root
        assert conn.execute("SELECT spent FROM grants").fetchone() == (1,)
    reopened = RecoverableWitnessedAttemptLedger(
        target, "lab", ledger.verifier, witness=witness,
        witness_key=witness.key.public_key(), capsule_directory=ledger._capsules,
    )
    with pytest.raises(AttemptDenied, match="request_already_reserved"):
        reopened.reserve(token, **args(binding))
    assert reopened.reserve(token, **args(binding, request_id="r2")) == 2


def test_lost_consumption_ack_remains_consumed(recoverable, tmp_path):
    ledger, token, _, binding, witness, _ = recoverable
    ledger.reserve(token, **args(binding))
    witness.mode = "lost"
    with pytest.raises(AttemptDenied):
        ledger.consume_dispatch(token, **args(binding))
    witness.mode = None
    target = tmp_path / "recovered.sqlite"
    assert ledger.export_candidate(target)[0] == 2
    reopened = RecoverableWitnessedAttemptLedger(
        target, "lab", ledger.verifier, witness=witness,
        witness_key=witness.key.public_key(), capsule_directory=ledger._capsules,
    )
    with pytest.raises(AttemptDenied, match="dispatch_fence_denied"):
        reopened.consume_dispatch(token, **args(binding))


def test_refused_cas_never_exports_unwitnessed_successor(recoverable, tmp_path):
    ledger, token, _, binding, witness, capsules = recoverable
    witness.mode = "refuse"
    with pytest.raises(AttemptDenied):
        ledger.reserve(token, **args(binding))
    assert len(list(capsules.glob("*.sqlite"))) == 1
    witness.mode = None
    with pytest.raises(AttemptDenied):
        ledger.export_candidate(tmp_path / "recovered.sqlite")
    assert witness.generation == 0


def test_staging_failure_does_not_advance_witness(recoverable):
    ledger, token, _, binding, witness, capsules = recoverable
    capsules.chmod(0o755)
    with pytest.raises(AttemptDenied):
        ledger.reserve(token, **args(binding))
    assert witness.generation == 0
    with sqlite3.connect(ledger.path) as conn:
        assert conn.execute("SELECT spent FROM grants").fetchone() == (0,)


def test_tampered_capsule_refused(recoverable, tmp_path):
    ledger, token, _, binding, witness, capsules = recoverable
    ledger.reserve(token, **args(binding))
    capsule = capsules / ledger._name(witness.generation, witness.root)
    with sqlite3.connect(capsule) as conn:
        conn.execute("UPDATE grants SET spent=0")
    target = tmp_path / "recovered.sqlite"
    with pytest.raises(AttemptDenied, match="recovery_capsule_root_mismatch"):
        ledger.export_candidate(target)
    assert not target.exists()


def test_existing_destination_never_overwritten(recoverable, tmp_path):
    ledger, token, _, binding, _, _ = recoverable
    ledger.reserve(token, **args(binding))
    target = tmp_path / "recovered.sqlite"
    target.write_bytes(b"preserve")
    with pytest.raises(AttemptDenied):
        ledger.export_candidate(target)
    assert target.read_bytes() == b"preserve"
    with pytest.raises(AttemptDenied):
        ledger.export_candidate(ledger.path)


def test_symlink_capsule_denied(recoverable, tmp_path):
    ledger, token, _, binding, witness, capsules = recoverable
    ledger.reserve(token, **args(binding))
    capsule = capsules / ledger._name(witness.generation, witness.root)
    capsule.unlink()
    capsule.symlink_to(ledger.path)
    with pytest.raises(AttemptDenied):
        ledger.export_candidate(tmp_path / "recovered.sqlite")


def test_witness_changes_during_export(recoverable, tmp_path, monkeypatch):
    ledger, token, _, binding, witness, _ = recoverable
    ledger.reserve(token, **args(binding))
    original = witness.read
    count = 0

    def changed(authority, nonce):
        nonlocal count
        count += 1
        if count == 2:
            witness.generation += 1
        return original(authority, nonce)

    monkeypatch.setattr(witness, "read", changed)
    target = tmp_path / "recovered.sqlite"
    with pytest.raises(AttemptDenied, match="recovery_witness_changed"):
        ledger.export_candidate(target)
    assert not target.exists()
