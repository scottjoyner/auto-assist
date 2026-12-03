"""TPM-anchored witness state-machine tests with a deterministic counter double."""
import base64
import shutil
import sqlite3

import pytest

from assistx.heavy_agent_graph_witness import (
    SQLiteWitnessAuthority,
    TPMAnchoredSQLiteWitnessAuthority,
    WitnessBinding,
    WitnessCounterError,
)


class CounterDouble:
    def __init__(self, value=1):
        self.value=value
        self.fail_before=False
        self.fail_after=False

    def read(self):
        return self.value

    def increment_if(self, expected):
        if self.value!=expected:
            raise WitnessCounterError("counter compare mismatch")
        if self.fail_before:
            raise WitnessCounterError("injected failure before increment")
        self.value+=1
        if self.fail_after:
            raise WitnessCounterError("injected lost acknowledgement")
        return self.value


def make(tmp_path, *, value=1):
    root=tmp_path/"authority"
    counter=CounterDouble(value)
    base=SQLiteWitnessAuthority.provision(root)
    authority=TPMAnchoredSQLiteWitnessAuthority(
        base,counter,counter_baseline=value)
    checkpoint_id="tpm-anchored-test"
    epoch=1
    identity="a"*64
    authority.register_scope(checkpoint_id,epoch,identity)
    binding=WitnessBinding(checkpoint_id,epoch,authority.public_key,
        authority,require_tpm_anchor=True)
    return root,base,counter,authority,binding,identity


def test_tpm_anchored_authority_advances_global_counter_and_signs_head(tmp_path):
    _,_,counter,authority,binding,identity=make(tmp_path)
    assert binding.read(identity) is None
    proposed={"sequence":1,"checksum":"b"*64}
    binding.advance(identity,None,proposed)
    assert counter.value==2
    assert binding.read(identity)==proposed
    assert authority.public_key==binding.public_key


def test_tpm_anchored_authority_recovers_lost_increment_ack(tmp_path):
    _,_,counter,_,binding,identity=make(tmp_path)
    proposed={"sequence":1,"checksum":"c"*64}
    counter.fail_after=True
    with pytest.raises(ValueError,match="pending intent retained"):
        binding.advance(identity,None,proposed)
    assert counter.value==2
    counter.fail_after=False
    assert binding.read(identity)==proposed
    assert counter.value==2


def test_tpm_anchored_authority_completes_durable_intent_if_increment_never_started(tmp_path):
    _,_,counter,_,binding,identity=make(tmp_path)
    proposed={"sequence":1,"checksum":"d"*64}
    counter.fail_before=True
    with pytest.raises(ValueError,match="pending intent retained"):
        binding.advance(identity,None,proposed)
    assert counter.value==1
    counter.fail_before=False
    assert binding.read(identity)==proposed
    assert counter.value==2


def test_tpm_anchored_authority_detects_database_rollback(tmp_path):
    root,base,counter,_,binding,identity=make(tmp_path)
    backup=tmp_path/"before-advance.sqlite3"
    shutil.copyfile(base.db_path,backup)
    binding.advance(identity,None,{"sequence":1,"checksum":"e"*64})
    assert counter.value==2
    shutil.copyfile(backup,base.db_path)
    reopened=SQLiteWitnessAuthority(root, allow_tpm_guard=True)
    with pytest.raises(ValueError,match="counter/database mismatch"):
        TPMAnchoredSQLiteWitnessAuthority(reopened,counter)


def test_tpm_anchored_authority_rejects_tampered_pending_intent(tmp_path):
    root,base,counter,_,binding,identity=make(tmp_path)
    counter.fail_before=True
    with pytest.raises(ValueError,match="pending intent retained"):
        binding.advance(identity,None,{"sequence":1,"checksum":"f"*64})
    counter.fail_before=False
    db=sqlite3.connect(base.db_path)
    try:
        db.execute("UPDATE witness_tpm_counter_pending SET signature=? WHERE singleton=1",
            (b"x"*64,))
        db.commit()
    finally:
        db.close()
    reopened=SQLiteWitnessAuthority(root, allow_tpm_guard=True)
    with pytest.raises(ValueError,match="pending intent signature invalid"):
        TPMAnchoredSQLiteWitnessAuthority(reopened,counter)


def test_tpm_counter_ahead_without_pending_intent_is_rollback_hold(tmp_path):
    _,_,counter,authority,binding,identity=make(tmp_path)
    counter.value+=1
    with pytest.raises(ValueError,match="counter/database mismatch"):
        binding.read(identity)


def test_software_witness_refuses_tpm_capability_claim(tmp_path):
    base=SQLiteWitnessAuthority.provision(tmp_path/"plain")
    base.register_scope("plain-checkpoint",1,"1"*64)
    binding=WitnessBinding("plain-checkpoint",1,base.public_key,base,
        require_tpm_anchor=True)
    with pytest.raises(ValueError,match="TPM hardware anchor is required"):
        binding.read("1"*64)


def test_tpm_witness_refuses_unanchored_scope_claim(tmp_path):
    _,_,_,authority,_,identity=make(tmp_path)
    scope={"checkpoint_id":"tpm-anchored-test","epoch":1,
        "key_sha256":__import__("hashlib").sha256(authority.public_key).hexdigest(),
        "tpm_anchor":False}
    with pytest.raises(ValueError,match="TPM hardware anchor is required"):
        authority.read(scope,identity,"1"*64)