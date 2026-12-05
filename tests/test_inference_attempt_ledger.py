import multiprocessing as mp
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.executor_security import ExecutorTokenCodec
from assistx.inference_attempt_ledger import AttemptDenied, ClaimGrant, DurableAttemptLedger, SCHEMA


@pytest.fixture
def authority(tmp_path):
    path = tmp_path / "attempts.db"
    tmp_path.chmod(0o700)
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO authority VALUES(1,?,0)", ("lab",))
    path.chmod(0o600)
    signer = ExecutorTokenCodec(private_key=Ed25519PrivateKey.generate(), key_id="lab")
    verifier = ExecutorTokenCodec(public_key=signer.public_key, key_id="lab")
    grant = ClaimGrant("task", "claim", "agent", "issuer", "owner", 4,
                       int(time.time()*1000)+300_000, 3)
    ledger = DurableAttemptLedger(path, "lab", verifier)
    ledger.provision(grant)
    return path, signer, verifier, grant


def token(signer, **overrides):
    now = int(time.time())
    claims = dict(iss="assistx", aud=["auto-router"], iat=now, nbf=now,
                  exp=now+120, jti="token1", task_id="task", claim_id="claim",
                  agent_id="agent", owner_issuer="issuer", owner_subject="owner",
                  projection_generation=4, scopes=["inference"],
                  allowed_model_aliases=["local/model"], max_input_tokens=100,
                  max_output_tokens=20, max_attempts=2)
    claims.update(overrides)
    return signer.encode(claims)


def reserve(ledger, value, request="r1", **overrides):
    kwargs = dict(request_id=request, model="local/model", input_tokens=10, output_tokens=10)
    kwargs.update(overrides)
    return ledger.reserve(value, **kwargs)


def test_restart_renewal_and_duplicate_request(authority):
    path, signer, verifier, grant = authority
    ledger = DurableAttemptLedger(path, "lab", verifier)
    first = token(signer)
    assert reserve(ledger, first) == 1
    reopened = DurableAttemptLedger(path, "lab", verifier)
    with pytest.raises(AttemptDenied):
        reserve(reopened, first)
    assert reserve(reopened, first, "r2") == 2
    with pytest.raises(AttemptDenied):
        reserve(reopened, first, "r3")
    assert reserve(reopened, token(signer, jti="renewed"), "r3") == 3
    with pytest.raises(AttemptDenied):
        reserve(reopened, token(signer, jti="renewed-again"), "r4")
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT spent FROM grants").fetchone() == (3,)
        assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone() == (3,)


def test_concurrent_replicas_share_claim_budget(authority):
    path, signer, verifier, _ = authority
    tokens = [token(signer, jti=f"token-{i}") for i in range(24)]
    def attempt(i):
        try:
            return reserve(DurableAttemptLedger(path, "lab", verifier), tokens[i], f"r{i}")
        except AttemptDenied:
            return None
    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(attempt, range(24)))
    assert sorted(x for x in results if x is not None) == [1, 2, 3]


def _process_reserve(path, public, value, request, queue):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    from pathlib import Path
    verifier = ExecutorTokenCodec(public_key=Ed25519PublicKey.from_public_bytes(public), key_id="lab")
    try:
        queue.put(reserve(DurableAttemptLedger(Path(path), "lab", verifier), value, request))
    except AttemptDenied:
        queue.put(None)


def test_independent_processes_replay_same_request_once(authority):
    path, signer, verifier, _ = authority
    public = verifier.public_key.public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    value = token(signer)
    ctx = mp.get_context("spawn")
    queue = ctx.Queue()
    processes = [ctx.Process(target=_process_reserve, args=(str(path), public, value, "same", queue))
                 for _ in range(5)]
    for p in processes:
        p.start()
    try:
        results = [queue.get(timeout=15) for _ in processes]
        assert results.count(1) == 1 and results.count(None) == 4
    finally:
        for p in processes:
            p.join(timeout=5)
            if p.is_alive():
                p.terminate()
                p.join()
    assert all(p.exitcode == 0 for p in processes)


@pytest.mark.parametrize("overrides", [
    {"owner_subject": "other"}, {"agent_id": "other"}, {"projection_generation": 5},
    {"claim_id": "other"}, {"scopes": ["context"]}, {"allowed_model_aliases": ["other"]},
    {"scopes": "inference"}, {"allowed_model_aliases": "local/model"},
    {"max_attempts": True}, {"exp": 1}, {"max_input_tokens": 1}, {"max_output_tokens": 1},
])
def test_denied_bindings_do_not_spend(authority, overrides):
    path, signer, verifier, _ = authority
    with pytest.raises(AttemptDenied):
        reserve(DurableAttemptLedger(path, "lab", verifier), token(signer, **overrides))
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT spent FROM grants").fetchone() == (0,)


def test_revocation_and_no_reprovision(authority):
    path, signer, verifier, grant = authority
    ledger = DurableAttemptLedger(path, "lab", verifier)
    assert reserve(ledger, token(signer)) == 1
    ledger.revoke(grant)
    with pytest.raises(AttemptDenied):
        reserve(DurableAttemptLedger(path, "lab", verifier), token(signer, jti="new"), "r2")
    with pytest.raises(AttemptDenied):
        ledger.provision(replace(grant, max_attempts=100))


def test_missing_wrong_or_insecure_store_denied(authority, tmp_path):
    path, signer, verifier, _ = authority
    with pytest.raises(AttemptDenied):
        reserve(DurableAttemptLedger(path, "other", verifier), token(signer))
    missing = tmp_path / "missing.db"
    with pytest.raises(AttemptDenied):
        reserve(DurableAttemptLedger(missing, "lab", verifier), token(signer))
    assert not missing.exists()
    path.chmod(0o644)
    with pytest.raises(AttemptDenied):
        reserve(DurableAttemptLedger(path, "lab", verifier), token(signer))


def test_same_jti_different_signed_content_denied(authority):
    path, signer, verifier, _ = authority
    ledger = DurableAttemptLedger(path, "lab", verifier)
    assert reserve(ledger, token(signer)) == 1
    with pytest.raises(AttemptDenied):
        reserve(ledger, token(signer, max_attempts=50), "r2")


def test_rollback_clock_highwater_holds(authority):
    path, signer, verifier, _ = authority
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE authority SET highwater_ms=?", (int(time.time()*1000)+60_000,))
    with pytest.raises(AttemptDenied):
        reserve(DurableAttemptLedger(path, "lab", verifier), token(signer))

def test_wrong_signature_does_not_spend(authority):
    path, _, verifier, _ = authority
    rogue = ExecutorTokenCodec(private_key=Ed25519PrivateKey.generate(), key_id="lab")
    with pytest.raises(AttemptDenied):
        reserve(DurableAttemptLedger(path, "lab", verifier), token(rogue))
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT spent FROM grants").fetchone() == (0,)


def test_request_replay_across_renewed_token_denied(authority):
    path, signer, verifier, _ = authority
    ledger = DurableAttemptLedger(path, "lab", verifier)
    assert reserve(ledger, token(signer)) == 1
    with pytest.raises(AttemptDenied):
        reserve(ledger, token(signer, jti="new"))
    assert reserve(ledger, token(signer, jti="new"), "r2") == 2
