from __future__ import annotations

import asyncio
import os
import sqlite3
from pathlib import Path
from dataclasses import replace
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI

from assistx.attempt_witness_service import FileBackedAttemptWitness
from assistx.core_remote_witness_bootstrap import (
    RemoteWitnessConfig,
    bootstrap_core_application_with_remote_witness,
    create_remote_witness_runtime,
)
from assistx.core_startup import CoreStartupHold, seal_core_executor
from assistx.core_witnessed_terminal import CORE_TERMINAL_SCHEMA
from assistx.inference_attempt_ledger import ClaimGrant, DurableAttemptLedger, SCHEMA
from assistx.inference_attempt_witness import state_root
from assistx.executor_security import ExecutorTokenCodec
from test_core_native_transport import http_native
from test_core_physical_broker import rig
from test_inference_attempt_witness_http import CLIENT_ID, _start_server, _tls_files

AUTHORITY = "assistx-core-remote-bootstrap-test"


@pytest.fixture
def remote_witness_files(rig, tmp_path):
    os.chmod(tmp_path, 0o700)
    authority_dir = tmp_path / "authority"
    capsule_dir = authority_dir / "capsules"
    witness_dir = tmp_path / "independent-witness"
    for directory in (authority_dir, capsule_dir, witness_dir):
        directory.mkdir(mode=0o700)

    ledger_path = authority_dir / "attempts.sqlite"
    with sqlite3.connect(ledger_path) as conn:
        conn.executescript(SCHEMA + CORE_TERMINAL_SCHEMA)
        conn.execute("INSERT INTO authority VALUES(1, ?, 0)", (AUTHORITY,))
    os.chmod(ledger_path, 0o600)

    claims = rig.claims
    grant = ClaimGrant(
        claims["task_id"], claims["claim_id"], claims["agent_id"],
        claims["owner_issuer"], claims["owner_subject"],
        claims["projection_generation"], claims["exp"] * 1000, 4,
    )
    DurableAttemptLedger(ledger_path, AUTHORITY, rig.verifier).provision(grant)
    with sqlite3.connect(ledger_path) as conn:
        initial_root = state_root(conn)

    witness_db = witness_dir / "witness.sqlite"
    journal_path = witness_dir / "attempts.jsonl"
    signing_key = Ed25519PrivateKey.generate()
    FileBackedAttemptWitness.provision(
        db_path=witness_db,
        journal_path=journal_path,
        authority_id=AUTHORITY,
        initial_root=initial_root,
        private_key=signing_key,
        require_external_journal=False,
    )
    secret = os.urandom(32)
    store = FileBackedAttemptWitness(
        db_path=witness_db,
        journal_path=journal_path,
        authority_id=AUTHORITY,
        private_key=signing_key,
        client_secrets={CLIENT_ID: secret},
        require_external_journal=False,
    )

    ca_file, tls_key = _tls_files(tmp_path)
    server, thread = _start_server(store, secret, ca_file, tls_key)
    secret_file = tmp_path / "client.secret"
    secret_file.write_bytes(secret)
    os.chmod(secret_file, 0o600)
    witness_public_key_file = tmp_path / "witness-ed25519.pub"
    witness_public_key_file.write_bytes(signing_key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ))
    os.chmod(witness_public_key_file, 0o600)
    terminal_key_file = tmp_path / "terminal-aes.key"
    terminal_key_file.write_bytes(os.urandom(32))
    os.chmod(terminal_key_file, 0o600)

    config = RemoteWitnessConfig(
        base_url=f"https://127.0.0.1:{server.server_address[1]}",
        client_id=CLIENT_ID,
        secret_file=secret_file,
        ca_file=ca_file,
        witness_public_key_file=witness_public_key_file,
        ledger_path=ledger_path,
        authority_id=AUTHORITY,
        capsule_directory=capsule_dir,
        terminal_key_file=terminal_key_file,
        timeout_seconds=2.0,
        test_only_allow_loopback=True,
    )
    try:
        yield SimpleNamespace(
            config=config, store=store, signing_key=signing_key,
            server=server, thread=thread, ledger_path=ledger_path,
            witness_public_key_file=witness_public_key_file,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def _core_dependencies(rig, http_native, monkeypatch):
    from assistx import core_service_composition
    monkeypatch.setattr(core_service_composition, "read_claim_state", lambda *_: rig.state)
    alias = rig.claims["allowed_model_aliases"][0]

    def issuer(task, claim, agent, model_alias, generation):
        return rig.signer.encode({**rig.claims, "allowed_model_aliases": [model_alias]})

    return alias, dict(
        transport=http_native.transport,
        resources=rig.broker.resources,
        neo_factory=rig.broker.neo_factory,
        projection_loader=lambda: rig.projection,
        existing_claim_token=issuer,
        resource_guard=lambda *_: True,
        owner_check=lambda *_: True,
        count_tokens=lambda *_: 100,
        evidence_reader=lambda *_: pytest.fail("unexpected evidence read"),
        cancel_upstream=lambda *_: None,
        journal_factory=lambda _: (lambda _event: None),
    )


def test_remote_runtime_constructs_shared_authority_from_owner_files(rig, remote_witness_files):
    runtime = create_remote_witness_runtime(remote_witness_files.config, rig.verifier)
    try:
        assert runtime.authority._witness is runtime.witness_client
        assert runtime.terminal_store.authority is runtime.authority
        statement = runtime.authority._fresh_statement()
        with sqlite3.connect(runtime.authority.path) as conn:
            assert statement.root == state_root(conn)
        assert statement.authority_id == AUTHORITY
        assert statement.generation == 0
    finally:
        runtime.close()


def test_trusted_bootstrap_binds_remote_authority_and_closes_client_on_shutdown(
    rig, http_native, remote_witness_files, monkeypatch
):
    alias, dependencies = _core_dependencies(rig, http_native, monkeypatch)
    app = FastAPI()
    assert bootstrap_core_application_with_remote_witness(
        app,
        required_aliases=[alias],
        witness_config=remote_witness_files.config,
        verifier=rig.verifier,
        **dependencies,
    ) is app
    dispatch = seal_core_executor(app)
    runtime = app.state._assistx_core_remote_witness_runtime
    assert dispatch.broker.consume_attempt.authority is runtime.authority
    assert dispatch.broker.persist_terminal.__self__ is runtime.terminal_store
    assert dispatch.preflight(alias, rig.projection)
    assert not http_native.requests
    assert remote_witness_files.store._generation == 0
    assert runtime.witness_client._client.is_closed is False

    async def run_lifespan():
        async with app.router.lifespan_context(app):
            assert runtime.witness_client._client.is_closed is False
    asyncio.run(run_lifespan())
    assert runtime.witness_client._client.is_closed is True
    assert remote_witness_files.store._generation == 0


def test_remote_runtime_rejects_loopback_without_explicit_test_override(
    rig, remote_witness_files
):
    config = replace(remote_witness_files.config, test_only_allow_loopback=False)
    with pytest.raises(CoreStartupHold, match="loopback remote witness endpoint is test-only"):
        create_remote_witness_runtime(config, rig.verifier)


def test_remote_runtime_rejects_malformed_loopback_policy(rig, remote_witness_files):
    config = replace(remote_witness_files.config, test_only_allow_loopback=1)
    with pytest.raises(CoreStartupHold, match="loopback policy invalid"):
        create_remote_witness_runtime(config, rig.verifier)


def test_remote_runtime_refuses_symlinked_pinned_key(rig, remote_witness_files, tmp_path):
    link = tmp_path / "witness-key-link"
    link.symlink_to(remote_witness_files.witness_public_key_file)
    bad = RemoteWitnessConfig(
        **(remote_witness_files.config.__dict__ | {"witness_public_key_file": link})
    )
    with pytest.raises(CoreStartupHold, match="file unavailable"):
        create_remote_witness_runtime(bad, rig.verifier)


def test_remote_runtime_refuses_wrong_pinned_witness_key(rig, remote_witness_files, tmp_path):
    wrong_key_file = tmp_path / "wrong-witness-key.pub"
    wrong_key_file.write_bytes(Ed25519PrivateKey.generate().public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ))
    os.chmod(wrong_key_file, 0o600)
    bad = replace(remote_witness_files.config, witness_public_key_file=wrong_key_file)
    with pytest.raises(CoreStartupHold, match="authority bootstrap held"):
        create_remote_witness_runtime(bad, rig.verifier)


def test_remote_runtime_has_no_local_fallback_when_service_unavailable(
    rig, remote_witness_files, monkeypatch
):
    from assistx import core_remote_witness_bootstrap as bootstrap_module
    from assistx.inference_attempt_ledger import AttemptDenied

    closed = []
    original_close = bootstrap_module.HttpAttemptWitness.close

    def unavailable(*_args, **_kwargs):
        raise AttemptDenied("witness_service_unavailable")

    def record_close(client):
        closed.append(client)
        original_close(client)

    monkeypatch.setattr(bootstrap_module.HttpAttemptWitness, "_post", unavailable)
    monkeypatch.setattr(bootstrap_module.HttpAttemptWitness, "close", record_close)
    with pytest.raises(CoreStartupHold, match="authority bootstrap held"):
        create_remote_witness_runtime(remote_witness_files.config, rig.verifier)
    assert len(closed) == 1 and closed[0]._client.is_closed


def test_remote_runtime_refuses_private_key_or_non_owner_verifier(remote_witness_files):
    signer = ExecutorTokenCodec(private_key=Ed25519PrivateKey.generate())
    with pytest.raises(CoreStartupHold, match="public-only"):
        create_remote_witness_runtime(remote_witness_files.config, signer)


def test_remote_runtime_refuses_terminal_key_custody_violation(rig, remote_witness_files):
    os.chmod(remote_witness_files.config.terminal_key_file, 0o644)
    with pytest.raises(CoreStartupHold, match="file custody invalid"):
        create_remote_witness_runtime(remote_witness_files.config, rig.verifier)


def test_remote_bootstrap_closes_client_and_never_leaves_partial_binding(
    rig, http_native, remote_witness_files, monkeypatch
):
    from assistx import core_remote_witness_bootstrap as bootstrap_module

    alias, dependencies = _core_dependencies(rig, http_native, monkeypatch)
    closed = []
    original_close = bootstrap_module.HttpAttemptWitness.close
    original_bootstrap = bootstrap_module.bootstrap_core_application

    def record_close(client):
        closed.append(client)
        original_close(client)

    def fail_bootstrap(*args, **kwargs):
        raise CoreStartupHold("synthetic downstream composition hold")

    monkeypatch.setattr(bootstrap_module.HttpAttemptWitness, "close", record_close)
    monkeypatch.setattr(bootstrap_module, "bootstrap_core_application", fail_bootstrap)
    app = FastAPI()

    with pytest.raises(CoreStartupHold, match="remote-witness deployment bootstrap held"):
        bootstrap_core_application_with_remote_witness(
            app,
            required_aliases=[alias],
            witness_config=remote_witness_files.config,
            verifier=rig.verifier,
            **dependencies,
        )
    assert len(closed) == 1
    assert closed[0]._client.is_closed
    assert not hasattr(app.state, "_assistx_core_startup_binding")
    assert not hasattr(app.state, "_assistx_core_remote_witness_runtime")
    assert not http_native.requests
    assert remote_witness_files.store._generation == 0


def test_remote_bootstrap_refuses_caller_supplied_local_authority(
    rig, http_native, remote_witness_files, monkeypatch
):
    alias, dependencies = _core_dependencies(rig, http_native, monkeypatch)
    app = FastAPI()
    with pytest.raises(CoreStartupHold, match="owns authority"):
        bootstrap_core_application_with_remote_witness(
            app,
            required_aliases=[alias],
            witness_config=remote_witness_files.config,
            verifier=rig.verifier,
            authority=object(),
            **dependencies,
        )
    assert not hasattr(app.state, "_assistx_core_startup_binding")