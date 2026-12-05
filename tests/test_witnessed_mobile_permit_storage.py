"""Synthetic witness only; real SQLite transactions and recovery capsules."""
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from assistx.inference_attempt_ledger import AttemptDenied
from assistx.inference_attempt_recovery import RecoverableWitnessedAttemptLedger
from assistx.inference_attempt_witness import state_root
from assistx.witnessed_mobile_permit_storage import (
    MOBILE_WITNESSED_SCHEMA, WitnessedMobilePermitStorage,
)
from assistx.mobile_broker_admission import MobileAdmissionDenied
from test_inference_dispatch_fence import lab, args  # noqa: F401
from test_inference_attempt_witness import SyntheticWitness, anchored  # noqa: F401
from test_inference_attempt_recovery import recoverable  # noqa: F401
from test_mobile_broker_admission import harness  # noqa: F401


@pytest.fixture
def witnessed(lab, tmp_path):
    base, signer, claims, grant, binding = lab
    with sqlite3.connect(base.path) as conn:
        conn.executescript(MOBILE_WITNESSED_SCHEMA)
        witness = SyntheticWitness(state_root(conn))
    capsules = tmp_path / "mobile-capsules"
    capsules.mkdir(mode=0o700)
    authority = RecoverableWitnessedAttemptLedger(
        base.path, "lab", base.verifier, witness=witness,
        witness_key=witness.key.public_key(), capsule_directory=capsules,
    )
    return authority, witness, WitnessedMobilePermitStorage(authority)


@pytest.fixture
def ledger(witnessed):
    # Existing signed mobile admission harness, with the real storage port.
    return witnessed[2]


def reserve(port, **changes):
    fields = dict(attempt_id="a"*32, request_sha256="b"*64, plan_sha256="c"*64,
                  preflight_permit_id="d"*32, now_ms=int(time.time()*1000))
    port.reserve(**(fields | changes))


def dispatch(port, **changes):
    fields = dict(attempt_id="a"*32, request_sha256="b"*64, plan_sha256="c"*64,
                  dispatch_permit_id="e"*32, now_ms=int(time.time()*1000))
    port.mark_dispatch_bound(**(fields | changes))


def rows(authority):
    with sqlite3.connect(authority.path) as conn:
        return (conn.execute("SELECT COUNT(*) FROM mobile_reservations").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM mobile_reservations WHERE dispatched_at_ms IS NOT NULL").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM mobile_phase_permits").fetchone()[0])


def test_real_signed_mobile_admission_reuses_shared_witness(harness, witnessed):
    issue, token, payload, target, permit, consume, allow, now, port, verifier = harness
    authority, witness, _ = witnessed
    attempt = uuid4().hex
    ident = consume("preflight", attempt)
    assert rows(authority) == (1, 0, 1) and witness.generation == 1
    with pytest.raises(MobileAdmissionDenied):
        consume("preflight", uuid4().hex, t=issue(claim="claim-reissued"))
    assert consume("dispatch", attempt, t=issue()).reservation_sha256 == ident.reservation_sha256
    with pytest.raises(MobileAdmissionDenied):
        consume("dispatch", attempt)
    assert rows(authority) == (1, 1, 2) and witness.generation == 2
    with sqlite3.connect(authority.path) as conn:
        assert state_root(conn) == witness.root


def test_permit_reuse_and_wrong_binding_rollback(witnessed):
    authority, witness, port = witnessed
    reserve(port)
    with pytest.raises(AttemptDenied):
        reserve(port, request_sha256="f"*64, attempt_id="f"*32)
    with pytest.raises(AttemptDenied):
        dispatch(port, plan_sha256="f"*64)
    with pytest.raises(AttemptDenied):
        dispatch(port, dispatch_permit_id="d"*32)
    assert rows(authority) == (1, 0, 1) and witness.generation == 1
    dispatch(port)
    with pytest.raises(AttemptDenied):
        dispatch(port)
    assert rows(authority) == (1, 1, 2) and witness.generation == 2


def test_generic_and_mobile_share_one_monotonic_root(witnessed, lab):
    authority, witness, port = witnessed
    _, signer, claims, _, binding = lab
    reserve(port)
    assert authority.reserve(signer.encode(claims), **args(binding)) == 1
    dispatch(port)
    assert authority.consume_dispatch(signer.encode(claims), **args(binding)) == 1
    assert witness.generation == 4 and rows(authority) == (1, 1, 2)
    with sqlite3.connect(authority.path) as conn:
        assert state_root(conn) == witness.root


def test_lost_dispatch_ack_recovers_consumed_state_without_replay(witnessed, tmp_path):
    authority, witness, port = witnessed
    reserve(port)
    witness.mode = "lost"
    with pytest.raises(AttemptDenied):
        dispatch(port)
    assert rows(authority) == (1, 0, 1) and witness.generation == 2
    witness.mode = None
    with pytest.raises(AttemptDenied):
        dispatch(port)
    target = tmp_path / "mobile-recovered.sqlite"
    assert authority.export_candidate(target) == (2, witness.root)
    reopened = RecoverableWitnessedAttemptLedger(
        target, authority.authority_id, authority.verifier, witness=witness,
        witness_key=witness.key.public_key(), capsule_directory=authority._capsules,
    )
    assert rows(reopened) == (1, 1, 2)
    with pytest.raises(AttemptDenied):
        dispatch(WitnessedMobilePermitStorage(reopened))
    assert witness.generation == 2


@pytest.mark.parametrize("table,sql", [
    ("mobile_reservations", "UPDATE mobile_reservations SET plan_sha256='tampered'"),
    ("mobile_phase_permits", "UPDATE mobile_phase_permits SET permit_id='tampered'"),
])
def test_mobile_rows_are_committed_not_just_schema(witnessed, table, sql):
    authority, witness, port = witnessed
    reserve(port)
    with sqlite3.connect(authority.path) as conn:
        conn.execute(sql)
    with pytest.raises(AttemptDenied, match="witness_state_mismatch"):
        dispatch(port)
    assert witness.generation == 1


def test_legacy_authority_does_not_auto_install_mobile_schema(recoverable):
    authority, _, _, _, witness, _ = recoverable
    with pytest.raises(AttemptDenied):
        reserve(WitnessedMobilePermitStorage(authority))
    assert witness.generation == 0
    with sqlite3.connect(authority.path) as conn:
        assert not conn.execute("SELECT name FROM sqlite_schema WHERE name LIKE 'mobile_%'").fetchall()


def test_concurrent_reservations_only_one_spend(witnessed):
    authority, witness, port = witnessed
    def try_reserve(i):
        try:
            reserve(port, attempt_id=f"{i:032x}", preflight_permit_id=f"{i+100:032x}")
            return True
        except AttemptDenied:
            return False
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(try_reserve, range(12)))
    assert results.count(True) == 1
    assert rows(authority) == (1, 0, 1) and witness.generation == 1


def test_signed_v2_slot_identity_and_no_version_downgrade(harness, witnessed):
    from dataclasses import replace
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from assistx.mobile_broker_admission import (
        MobileBrokerAdmission, MobileSlotBinding, MobilePermit, permit_payload,
        canonical, identity_from_claim, _DOMAIN,
    )
    issue, token, payload, target, _, _, _, _, port, verifier = harness
    authority, witness, _ = witnessed
    owner = Ed25519PrivateKey.generate()
    attempt = uuid4().hex
    slot = MobileSlotBinding(target.runtime_id, target.runtime_generation, 0, 1, "f"*64)
    checks = []
    allowed = [True]
    def check(t, ident, r, binding):
        checks.append(binding)
        return allowed[0] and binding == slot
    common = dict(ledger=port, claim_verifier=verifier, owner_public_key=owner.public_key(),
                  authority_id="fixture-owner", authority_generation=1,
                  broker_id="fixture-broker", broker_generation=1, live_check=lambda *_: True)
    broker = MobileBrokerAdmission(**common, physical_slot_check=check)
    legacy = MobileBrokerAdmission(**common)
    def proof(phase, binding=None, version=2):
        now = int(time.time()*1000)
        ident = identity_from_claim(token=token, verifier=verifier, payload=payload, target=target, now_ms=now)
        doc = permit_payload(identity=ident, attempt_id=attempt, phase=phase,
            authority_id="fixture-owner", authority_generation=1, broker_id="fixture-broker",
            broker_generation=1, permit_id=uuid4().hex, issued_at_ms=now, expires_at_ms=now+10000,
            slot_binding=binding, version=version)
        raw = canonical(doc)
        return MobilePermit(raw.decode(), owner.sign(_DOMAIN+raw).hex())
    def consume(phase, permit, binding=None, selected=broker):
        return selected.consume(token=token, payload=payload, target=target, attempt_id=attempt,
                                permit=permit, phase=phase, slot_binding=binding)
    with pytest.raises(MobileAdmissionDenied):
        consume("preflight", proof("preflight", version=1))
    consume("preflight", proof("preflight"))
    assert rows(authority) == (1, 0, 1)
    with pytest.raises(MobileAdmissionDenied):
        consume("dispatch", proof("dispatch", version=1), selected=legacy)
    for changed in (replace(slot, slot=1), replace(slot, epoch=2),
                    replace(slot, lease_token_sha256="e"*64),
                    replace(slot, runtime_generation=target.runtime_generation+1)):
        with pytest.raises(MobileAdmissionDenied):
            consume("dispatch", proof("dispatch", slot), changed)
        with pytest.raises(MobileAdmissionDenied):
            consume("dispatch", proof("dispatch", changed), changed)
    allowed[0] = False
    with pytest.raises(MobileAdmissionDenied):
        consume("dispatch", proof("dispatch", slot), slot)
    assert rows(authority) == (1, 0, 1) and witness.generation == 1
    allowed[0] = True
    consume("dispatch", proof("dispatch", slot), slot)
    assert checks[-2:] == [slot, slot]
    with sqlite3.connect(authority.path) as conn:
        assert conn.execute("SELECT permit_version,slot_binding_sha256 FROM mobile_reservations").fetchone() == (2, slot.sha256)
        assert state_root(conn) == witness.root
    with pytest.raises(MobileAdmissionDenied):
        consume("dispatch", proof("dispatch", slot), slot)
    assert rows(authority) == (1, 1, 2) and witness.generation == 2


def test_v2_slot_binding_is_recovered_after_lost_witness_ack(witnessed, tmp_path):
    authority, witness, port = witnessed
    now = int(time.time()*1000)
    common = dict(attempt_id="a"*32, request_sha256="b"*64, plan_sha256="c"*64)
    port.reserve_slot_bound(**common, preflight_permit_id="d"*32, now_ms=now)
    witness.mode = "lost"
    with pytest.raises(AttemptDenied):
        port.mark_dispatch_slot_bound(**common, dispatch_permit_id="e"*32,
                                      now_ms=int(time.time()*1000), slot_binding_sha256="f"*64)
    witness.mode = None
    target = tmp_path / "v2-recovered.sqlite"
    assert authority.export_candidate(target) == (2, witness.root)
    with sqlite3.connect(target) as conn:
        assert conn.execute("SELECT permit_version,slot_binding_sha256 FROM mobile_reservations").fetchone() == (2, "f"*64)
        assert state_root(conn) == witness.root
