import hashlib
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from assistx.executor_security import ExecutorTokenCodec
from assistx.inference_attempt_ledger import (
    SCHEMA, AttemptDenied, ClaimGrant, DispatchBinding, DurableAttemptLedger,
)


@pytest.fixture
def lab(tmp_path):
    path = tmp_path / "attempts.db"
    tmp_path.chmod(0o700)
    with sqlite3.connect(path) as conn:
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO authority VALUES(1,'lab',0)")
    path.chmod(0o600)
    signer = ExecutorTokenCodec(private_key=Ed25519PrivateKey.generate(), key_id="lab")
    verifier = ExecutorTokenCodec(public_key=signer.public_key, key_id="lab")
    now = int(time.time())
    grant = ClaimGrant("task", "claim", "agent", "issuer", "owner", 4, (now+300)*1000, 3)
    ledger = DurableAttemptLedger(path, "lab", verifier)
    ledger.provision(grant)
    claims = dict(iss="assistx", aud=["auto-router"], iat=now, nbf=now, exp=now+120,
                  jti="first", task_id="task", claim_id="claim", agent_id="agent",
                  owner_issuer="issuer", owner_subject="owner", projection_generation=4,
                  scopes=["inference"], allowed_model_aliases=["local/model"],
                  max_input_tokens=100, max_output_tokens=20, max_attempts=2)
    binding = DispatchBinding("runtime-1", "model.gguf", "a"*64,
                              hashlib.sha256(b'{"prompt":"test"}').hexdigest(), "chat_completions")
    return ledger, signer, claims, grant, binding


def args(binding, **overrides):
    return dict(request_id="r1", model="local/model", input_tokens=10,
                output_tokens=10, dispatch=binding) | overrides


def test_bound_consumption_survives_reopen(lab):
    ledger, signer, claims, _, binding = lab
    token = signer.encode(claims)
    assert ledger.reserve(token, **args(binding)) == 1
    reopened = DurableAttemptLedger(ledger.path, "lab", ledger.verifier)
    assert reopened.consume_dispatch(token, **args(binding)) == 1
    with pytest.raises(AttemptDenied):
        ledger.consume_dispatch(token, **args(binding))
    with sqlite3.connect(ledger.path) as conn:
        assert conn.execute("SELECT spent FROM grants").fetchone() == (1,)
        assert conn.execute("SELECT COUNT(*) FROM dispatch_fences WHERE consumed_at_ms IS NOT NULL").fetchone() == (1,)


@pytest.mark.parametrize("change", [dict(runtime_id="runtime-2"), dict(provider_model="other"),
    dict(artifact_sha256="b"*64), dict(payload_sha256="c"*64), dict(route="responses")])
def test_changed_physical_binding_denied(lab, change):
    ledger, signer, claims, _, binding = lab
    token = signer.encode(claims)
    ledger.reserve(token, **args(binding))
    with pytest.raises(AttemptDenied):
        ledger.consume_dispatch(token, **args(replace(binding, **change)))
    assert ledger.consume_dispatch(token, **args(binding)) == 1


@pytest.mark.parametrize("change", [dict(request_id="r2"), dict(model="other"),
    dict(input_tokens=11), dict(output_tokens=11)])
def test_changed_logical_request_denied(lab, change):
    ledger, signer, claims, _, binding = lab
    token = signer.encode(claims)
    ledger.reserve(token, **args(binding))
    with pytest.raises(AttemptDenied):
        ledger.consume_dispatch(token, **args(binding, **change))
    assert ledger.consume_dispatch(token, **args(binding)) == 1


def test_renewed_token_cannot_consume_original_reservation(lab):
    ledger, signer, claims, _, binding = lab
    token = signer.encode(claims)
    ledger.reserve(token, **args(binding))
    with pytest.raises(AttemptDenied):
        ledger.consume_dispatch(signer.encode(claims | {"jti": "renewed"}), **args(binding))
    assert ledger.consume_dispatch(token, **args(binding)) == 1


def test_revoked_claim_cannot_consume(lab):
    ledger, signer, claims, grant, binding = lab
    token = signer.encode(claims)
    ledger.reserve(token, **args(binding))
    ledger.revoke(grant)
    with pytest.raises(AttemptDenied):
        ledger.consume_dispatch(token, **args(binding))


def test_legacy_reservation_cannot_be_promoted(lab):
    ledger, signer, claims, _, binding = lab
    token = signer.encode(claims)
    ledger.reserve(token, **args(None))
    with pytest.raises(AttemptDenied):
        ledger.consume_dispatch(token, **args(binding))
    with pytest.raises(AttemptDenied):
        ledger.reserve(token, **args(binding))


def test_concurrent_consumers_only_one_wins(lab):
    ledger, signer, claims, _, binding = lab
    token = signer.encode(claims)
    ledger.reserve(token, **args(binding))

    def consume(_):
        try:
            return DurableAttemptLedger(ledger.path, "lab", ledger.verifier).consume_dispatch(token, **args(binding))
        except AttemptDenied:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(consume, range(20)))
    assert results.count(1) == 1 and results.count(None) == 19


def test_invalid_digest_and_missing_schema_do_not_spend(lab):
    ledger, signer, claims, _, binding = lab
    token = signer.encode(claims)
    with pytest.raises(AttemptDenied):
        ledger.reserve(token, **args(replace(binding, payload_sha256="bad")))
    with sqlite3.connect(ledger.path) as conn:
        conn.execute("DROP TABLE dispatch_fences")
    with pytest.raises(AttemptDenied):
        ledger.reserve(token, **args(binding))
    with sqlite3.connect(ledger.path) as conn:
        assert conn.execute("SELECT spent FROM grants").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM reservations").fetchone() == (0,)
