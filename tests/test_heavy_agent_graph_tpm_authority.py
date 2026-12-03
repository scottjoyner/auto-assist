"""Integration tests for the TPM NV-Extend journal as witness authority."""
import hashlib
import shutil
import sqlite3

import pytest

from assistx.heavy_agent_graph_tpm import TPMEventJournal, TPMEventJournalWitnessAuthority, TPMGuardError
from assistx.heavy_agent_graph_witness import SQLiteWitnessAuthority, WitnessBinding


class MemoryTPMExtend:
    def __init__(self):
        self.digest=b"\0"*32
        self.extend_count=0

    def read_digest(self):
        return self.digest

    def extend_digest(self,event_digest):
        self.digest=hashlib.sha256(self.digest+event_digest).digest()
        self.extend_count+=1
        return self.digest


def make(tmp_path):
    root=tmp_path/"authority"
    root.mkdir(mode=0o700)
    guard=MemoryTPMExtend()
    base=SQLiteWitnessAuthority.provision(root)
    journal=TPMEventJournal.provision(root/"graph-checkpoint-tpm-events.sqlite3",guard)
    authority=TPMEventJournalWitnessAuthority(base,journal)
    checkpoint_id="tpm-event-journal-test"
    epoch=1
    identity="a"*64
    binding=WitnessBinding(checkpoint_id,epoch,authority.public_key,authority,
        require_tpm_anchor=True)
    return root,base,journal,guard,authority,binding,identity


def test_tpm_journal_authority_registers_scope_and_advances_signed_head(tmp_path):
    _,_,journal,guard,authority,binding,identity=make(tmp_path)
    assert authority.register_scope(binding.checkpoint_id,binding.epoch,identity)=="registered"
    assert binding.read(identity) is None
    proposed={"sequence":1,"checksum":"b"*64}
    binding.advance(identity,None,proposed)
    assert binding.read(identity)==proposed
    assert journal.verify()["event_sequence"]==2
    assert guard.extend_count==2


def test_tpm_journal_authority_replays_crash_after_anchor_before_sqlite(tmp_path,monkeypatch):
    root,base,journal,guard,authority,binding,identity=make(tmp_path)
    authority.register_scope(binding.checkpoint_id,binding.epoch,identity)
    original=base.compare_and_advance
    def crash_before_materialized_view(*args,**kwargs):
        raise RuntimeError("process died after TPM event")
    monkeypatch.setattr(base,"compare_and_advance",crash_before_materialized_view)
    proposed={"sequence":1,"checksum":"c"*64}
    with pytest.raises(RuntimeError,match="process died"):
        binding.advance(identity,None,proposed)
    assert journal.verify()["event_sequence"]==2
    monkeypatch.setattr(base,"compare_and_advance",original)
    reopened=SQLiteWitnessAuthority(root)
    recovered=TPMEventJournalWitnessAuthority(reopened,journal)
    binding2=WitnessBinding(binding.checkpoint_id,binding.epoch,
        recovered.public_key,recovered,require_tpm_anchor=True)
    assert binding2.read(identity)==proposed
    assert guard.extend_count==2


def test_tpm_journal_authority_does_not_repeat_already_materialized_event(tmp_path,monkeypatch):
    root,base,journal,guard,authority,binding,identity=make(tmp_path)
    authority.register_scope(binding.checkpoint_id,binding.epoch,identity)
    original=base.compare_and_advance
    def commit_then_lose_response(*args,**kwargs):
        original(*args,**kwargs)
        raise RuntimeError("lost response after SQLite commit")
    monkeypatch.setattr(base,"compare_and_advance",commit_then_lose_response)
    proposed={"sequence":1,"checksum":"d"*64}
    with pytest.raises(RuntimeError,match="lost response"):
        binding.advance(identity,None,proposed)
    monkeypatch.setattr(base,"compare_and_advance",original)
    reopened=SQLiteWitnessAuthority(root)
    recovered=TPMEventJournalWitnessAuthority(reopened,journal)
    binding2=WitnessBinding(binding.checkpoint_id,binding.epoch,
        recovered.public_key,recovered,require_tpm_anchor=True)
    assert binding2.read(identity)==proposed
    assert guard.extend_count==2


def test_tpm_journal_authority_rebuilds_rolled_back_materialized_sqlite_view(tmp_path):
    root,base,journal,guard,authority,binding,identity=make(tmp_path)
    authority.register_scope(binding.checkpoint_id,binding.epoch,identity)
    backup=tmp_path/"before-head.sqlite3"
    shutil.copy2(base.db_path,backup)
    proposed={"sequence":1,"checksum":"e"*64}
    binding.advance(identity,None,proposed)
    shutil.copy2(backup,base.db_path)
    reopened=SQLiteWitnessAuthority(root)
    recovered=TPMEventJournalWitnessAuthority(reopened,journal)
    binding2=WitnessBinding(binding.checkpoint_id,binding.epoch,
        recovered.public_key,recovered,require_tpm_anchor=True)
    assert binding2.read(identity)==proposed
    assert guard.extend_count==2


def test_tpm_journal_authority_rejects_rollback_of_hardware_journal(tmp_path):
    _,base,journal,guard,authority,binding,identity=make(tmp_path)
    authority.register_scope(binding.checkpoint_id,binding.epoch,identity)
    backup=tmp_path/"old-tpm-journal.sqlite3"
    shutil.copy2(journal.path,backup)
    binding.advance(identity,None,{"sequence":1,"checksum":"f"*64})
    shutil.copy2(backup,journal.path)
    reopened=SQLiteWitnessAuthority(base.root)
    with pytest.raises(TPMGuardError,match="rollback hold"):
        TPMEventJournalWitnessAuthority(reopened,TPMEventJournal(journal.path,guard))


def test_tpm_journal_authority_rejects_unjournaled_sqlite_head(tmp_path):
    _,base,journal,guard,authority,binding,identity=make(tmp_path)
    authority.register_scope(binding.checkpoint_id,binding.epoch,identity)
    scope={"checkpoint_id":binding.checkpoint_id,"epoch":binding.epoch,
        "key_sha256":__import__("hashlib").sha256(binding.public_key).hexdigest()}
    base.compare_and_advance(scope,identity,None,
        {"sequence":1,"checksum":"1"*64},"2"*64)
    with pytest.raises(TPMGuardError,match="unjournaled or divergent head"):
        TPMEventJournalWitnessAuthority(base,journal)


def test_tpm_journal_authority_rejects_unjournaled_scope(tmp_path):
    _,base,journal,guard,authority,binding,identity=make(tmp_path)
    base.register_scope("rogue-scope",1,"9"*64)
    with pytest.raises(TPMGuardError,match="unjournaled or divergent scope"):
        TPMEventJournalWitnessAuthority(base,journal)


def test_tpm_journal_authority_rejects_non_tpm_binding(tmp_path):
    _,_,_,_,authority,binding,identity=make(tmp_path)
    plain=WitnessBinding(binding.checkpoint_id,binding.epoch,
        authority.public_key,authority,require_tpm_anchor=False)
    with pytest.raises(TPMGuardError,match="hardware anchor is required"):
        plain.read(identity)


def test_tpm_journal_authority_multiple_scopes_share_one_global_anchor(tmp_path):
    _,_,journal,guard,authority,binding,identity=make(tmp_path)
    authority.register_scope(binding.checkpoint_id,binding.epoch,identity)
    second_identity="9"*64
    authority.register_scope("second-checkpoint",2,second_identity)
    binding.advance(identity,None,{"sequence":1,"checksum":"a"*64})
    second=WitnessBinding("second-checkpoint",2,authority.public_key,authority,
        require_tpm_anchor=True)
    second.advance(second_identity,None,{"sequence":1,"checksum":"c"*64})
    assert binding.read(identity)=={"sequence":1,"checksum":"a"*64}
    assert second.read(second_identity)=={"sequence":1,"checksum":"c"*64}
    assert journal.verify()["event_sequence"]==4
    assert guard.extend_count==4


def test_mtls_service_refuses_event_journal_downgrade(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    root = tmp_path / "witness"
    root.mkdir(mode=0o700)
    (root / "graph-checkpoint-tpm-events.sqlite3").write_bytes(b"not a journal")
    script = Path(__file__).resolve().parents[1] / "scripts" / "graph_checkpoint_witness_service.py"
    result = subprocess.run([
        sys.executable, str(script), "--directory", str(root),
        "--host", "127.0.0.1", "--port", "9443",
        "--tls-cert", "/unused/server.crt", "--tls-key", "/unused/server.key",
        "--client-ca", "/unused/ca.crt", "--allowed-client-sha256", "a" * 64,
    ], text=True, capture_output=True, timeout=10)
    assert result.returncode != 0
    assert "refusing startup without NV Extend mode" in result.stderr


def test_scope_registrar_refuses_event_journal_downgrade(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    root = tmp_path / "witness"
    root.mkdir(mode=0o700)
    (root / "graph-checkpoint-tpm-events.sqlite3").write_bytes(b"not a journal")
    script = Path(__file__).resolve().parents[1] / "scripts" / "register_graph_checkpoint_witness_scope.py"
    result = subprocess.run([
        sys.executable, str(script), "--directory", str(root),
        "--checkpoint-id", "scope", "--epoch", "1", "--identity-sha256", "b" * 64,
    ], text=True, capture_output=True, timeout=10)
    assert result.returncode != 0
    assert "refusing startup without NV Extend mode" in result.stderr


def test_mtls_service_rejects_mixed_tpm_counter_and_extend_modes(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    root = tmp_path / "witness"
    root.mkdir(mode=0o700)
    script = Path(__file__).resolve().parents[1] / "scripts" / "graph_checkpoint_witness_service.py"
    result = subprocess.run([
        sys.executable, str(script), "--directory", str(root),
        "--host", "127.0.0.1", "--port", "9443",
        "--tls-cert", "/unused/server.crt", "--tls-key", "/unused/server.key",
        "--client-ca", "/unused/ca.crt", "--allowed-client-sha256", "a" * 64,
        "--tpm-index", "0x01500016", "--tpm-index-auth-file", "/unused/counter.auth",
        "--tpm-extend-index", "0x01500017", "--tpm-extend-auth-file", "/unused/extend.auth",
    ], text=True, capture_output=True, timeout=10)
    assert result.returncode != 0
    assert "choose one TPM guard mode" in result.stderr


def test_tpm_journal_authority_serializes_competing_cas(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    _,_,journal,guard,authority,binding,identity=make(tmp_path)
    authority.register_scope(binding.checkpoint_id,binding.epoch,identity)

    def advance(checksum):
        try:
            binding.advance(identity,None,{"sequence":1,"checksum":checksum*64})
            return "committed"
        except ValueError:
            return "fenced"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes=list(pool.map(advance,("a","b")))
    assert sorted(outcomes)==["committed","fenced"]
    head=binding.read(identity)
    assert head in ({"sequence":1,"checksum":"a"*64},
        {"sequence":1,"checksum":"b"*64})
    assert journal.verify()["event_sequence"]==2
    assert guard.extend_count==2
