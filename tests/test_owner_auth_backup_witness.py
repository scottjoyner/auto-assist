"""Tests for TPM-anchored owner-auth backup-generation witness behavior."""

import pytest

from assistx.owner_auth_backup_witness import (
    OwnerAuthBackupWitness,
    OwnerAuthBackupWitnessHold,
    ZERO_DIGEST,
    build_identity_sha256,
)


IDENTITY = "a" * 64


class FakeBinding:
    def __init__(self, *, tpm_anchor=True):
        self.require_tpm_anchor = tpm_anchor
        self.checkpoint_id = "owner-auth-backup-deathstar"
        self.epoch = 1
        self.head = None
        self.fail_after_commit = False
        self.fail_without_commit = False

    def identity(self):
        return {
            "checkpoint_id": self.checkpoint_id,
            "epoch": self.epoch,
            "key_sha256": "b" * 64,
            "tpm_anchor": self.require_tpm_anchor,
        }

    def read(self, identity_sha256):
        assert identity_sha256 == IDENTITY
        return self.head

    def advance(self, identity_sha256, expected, proposed):
        assert identity_sha256 == IDENTITY
        if self.head != expected:
            raise ValueError("witness CAS expected head mismatch")
        if self.fail_without_commit:
            raise OSError("witness unavailable before commit")
        self.head = proposed
        if self.fail_after_commit:
            raise OSError("response lost after remote commit")


def make_witness(binding=None):
    return OwnerAuthBackupWitness(
        binding=binding or FakeBinding(),
        identity_sha256=IDENTITY,
        scope_id="owner-auth-backup-deathstar",
        epoch=1,
    )


def generation(number, previous, digest):
    return {
        "generation": number,
        "previous_record_sha256": previous,
        "record_sha256": digest,
    }


def test_identity_digest_is_stable_and_binds_scope_and_host():
    args = {
        "host": "deathstar-XPS-8920",
        "generation_schema": "assistx.owner-auth-backup-generation.v1",
        "backup_filename": "deathstar-owner-auth.gpg",
        "credential_bytes": 32,
        "scope_id": "owner-auth-backup-deathstar",
        "epoch": 1,
    }
    first = build_identity_sha256(**args)
    assert first == build_identity_sha256(**args)
    assert first != build_identity_sha256(**{**args, "host": "x1-370"})
    assert first != build_identity_sha256(**{**args, "epoch": 2})


def test_identity_digest_rejects_invalid_scope_and_epoch():
    with pytest.raises(OwnerAuthBackupWitnessHold, match="identity"):
        build_identity_sha256(
            host="deathstar",
            generation_schema="v1",
            backup_filename="backup.gpg",
            credential_bytes=32,
            scope_id="../bad",
            epoch=1,
        )
    with pytest.raises(OwnerAuthBackupWitnessHold, match="identity"):
        build_identity_sha256(
            host="deathstar",
            generation_schema="v1",
            backup_filename="backup.gpg",
            credential_bytes=32,
            scope_id="owner-auth-backup",
            epoch=True,
        )


def test_binding_requires_tpm_anchor_and_exact_scope():
    with pytest.raises(OwnerAuthBackupWitnessHold, match="TPM-anchored"):
        make_witness(FakeBinding(tpm_anchor=False))
    wrong_scope = FakeBinding()
    wrong_scope.checkpoint_id = "different-scope"
    with pytest.raises(OwnerAuthBackupWitnessHold, match="scope"):
        make_witness(wrong_scope)


def test_first_generation_is_anchored_with_genesis_predecessor():
    binding = FakeBinding()
    witness = make_witness(binding)
    record = generation(1, ZERO_DIGEST, "c" * 64)
    assert witness.advance_generation(record) == "anchored"
    assert binding.head == {"sequence": 1, "checksum": "c" * 64}
    assert witness.require_generation(record) == binding.head


def test_second_generation_requires_exact_predecessor_and_advances_contiguously():
    binding = FakeBinding()
    witness = make_witness(binding)
    first = generation(1, ZERO_DIGEST, "c" * 64)
    second = generation(2, "c" * 64, "d" * 64)
    assert witness.advance_generation(first) == "anchored"
    assert witness.advance_generation(second) == "anchored"
    assert binding.head == {"sequence": 2, "checksum": "d" * 64}


def test_generation_advance_is_idempotent_after_lost_response():
    binding = FakeBinding()
    binding.fail_after_commit = True
    witness = make_witness(binding)
    record = generation(1, ZERO_DIGEST, "c" * 64)
    assert witness.advance_generation(record) == "anchored_after_ambiguous_response"
    assert witness.advance_generation(record) == "already_anchored"


def test_generation_advance_holds_when_cas_did_not_commit():
    binding = FakeBinding()
    binding.fail_without_commit = True
    witness = make_witness(binding)
    record = generation(1, ZERO_DIGEST, "c" * 64)
    with pytest.raises(OwnerAuthBackupWitnessHold, match="did not commit"):
        witness.advance_generation(record)
    assert binding.head is None


def test_generation_advance_rejects_remote_rollback_or_wrong_predecessor():
    binding = FakeBinding()
    binding.head = {"sequence": 1, "checksum": "f" * 64}
    witness = make_witness(binding)
    record = generation(2, "c" * 64, "d" * 64)
    with pytest.raises(OwnerAuthBackupWitnessHold, match="predecessor"):
        witness.advance_generation(record)


def test_generation_advance_rejects_invalid_genesis_digest():
    witness = make_witness()
    record = generation(1, "e" * 64, "c" * 64)
    with pytest.raises(OwnerAuthBackupWitnessHold, match="predecessor"):
        witness.advance_generation(record)


def test_local_history_must_match_independent_witness_head():
    binding = FakeBinding()
    witness = make_witness(binding)
    record = generation(1, ZERO_DIGEST, "c" * 64)
    with pytest.raises(OwnerAuthBackupWitnessHold, match="does not match"):
        witness.require_local_head([record])
    assert witness.advance_generation(record) == "anchored"
    assert witness.require_local_head([record]) == binding.head


def test_witness_read_failure_is_fail_closed():
    class Unavailable(FakeBinding):
        def read(self, identity_sha256):
            raise OSError("offline")

    witness = make_witness(Unavailable())
    with pytest.raises(OwnerAuthBackupWitnessHold, match="read failed"):
        witness.require_head(None)
