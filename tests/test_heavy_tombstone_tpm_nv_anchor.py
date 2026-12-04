import hashlib
import os
import shutil
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from test_heavy_tombstone_monotonic_anchor import stores
from test_heavy_tombstone_witness import candidate

from assistx.heavy_task_queue import QueueUnavailable
from assistx.heavy_tombstone_monotonic_anchor import (
    ExternallyAnchoredMonotonicWitness,
    create_anchor_app,
    verify_anchor_receipt,
)
from assistx.heavy_tombstone_tpm_nv_anchor import (
    TPM2ToolsCommandRunner,
    TPM2ToolsEKIdentityReader,
    TPMGuardedMonotonicAnchor,
    TPMNVExtendAccumulator,
    TPMNVMonotonicCounter,
)

NV_INDEX = 0x01500042
NV_EXTEND_INDEX = 0x01500043
GENESIS_NONCE = b"assistx-tpm-genesis-nonce-2026-12-04".ljust(32, b"\x00")
GENESIS_EXTEND_VALUE = hashlib.sha256(bytes(32) + GENESIS_NONCE).digest()
_EK_RSA_PRIVATE = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_EK_RSA_PEM = _EK_RSA_PRIVATE.public_key().public_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PublicFormat.SubjectPublicKeyInfo,
)
_EK_RSA_DER = _EK_RSA_PRIVATE.public_key().public_bytes(
    encoding=serialization.Encoding.DER,
    format=serialization.PublicFormat.SubjectPublicKeyInfo,
)
_EK_RSA_SHA256 = hashlib.sha256(_EK_RSA_DER).hexdigest()
_EK_ECC_PRIVATE = ec.generate_private_key(ec.SECP256R1())
_EK_ECC_PEM = _EK_ECC_PRIVATE.public_key().public_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PublicFormat.SubjectPublicKeyInfo,
)
_EK_ECC_DER = _EK_ECC_PRIVATE.public_key().public_bytes(
    encoding=serialization.Encoding.DER,
    format=serialization.PublicFormat.SubjectPublicKeyInfo,
)
_EK_ECC_SHA256 = hashlib.sha256(_EK_ECC_DER).hexdigest()


class FakeTPMTools:
    def __init__(
        self,
        *,
        index=NV_INDEX,
        attributes="ownerread|ownerwrite|nt=counter",
        size=8,
        hash_algorithm_id="0xb",
    ):
        self.index = index
        self.attributes = attributes
        self.size = size
        self.hash_algorithm_id = hash_algorithm_id
        self.value = 0
        self.increment_error_before = False
        self.increment_error_after = False
        self.read_width = 8
        self.calls = []

    def run(self, executable, arguments):
        arguments = list(arguments)
        self.calls.append((executable, arguments))
        if executable == "tpm2_nvreadpublic":
            return (
                f"0x{self.index:08x}:\n"
                "  hash algorithm:\n"
                "    friendly: sha256\n"
                f"    value: {self.hash_algorithm_id}\n"
                "  attributes:\n"
                f"    friendly: {self.attributes}\n"
                "    value: 0x2000200\n"
                f"  size: {self.size}\n"
                "  authorization policy:\n"
            ).encode()
        if executable == "tpm2_nvread":
            output = arguments[arguments.index("--output") + 1]
            Path(output).write_bytes(self.value.to_bytes(self.read_width, "big"))
            return b""
        if executable == "tpm2_nvincrement":
            if self.increment_error_before:
                self.increment_error_before = False
                raise QueueUnavailable("simulated TPM increment timeout before dispatch")
            self.value += 1
            if self.increment_error_after:
                self.increment_error_after = False
                raise QueueUnavailable("simulated lost response after TPM increment")
            return b""
        raise AssertionError(f"unexpected TPM command: {executable}")


class FakeCounter:
    def __init__(self, value=0):
        self.value = value
        self.fail_before = False
        self.fail_after = False

    def read(self):
        return self.value

    def increment(self):
        if self.fail_before:
            self.fail_before = False
            raise OSError("counter unavailable before increment")
        self.value += 1
        if self.fail_after:
            self.fail_after = False
            raise OSError("lost increment response")


class FakeExtendAccumulator:
    def __init__(self, value=None):
        self.value = GENESIS_EXTEND_VALUE if value is None else value
        self.fail_before = False
        self.fail_after = False

    def read(self):
        return self.value

    def extend(self, data):
        if self.fail_before:
            self.fail_before = False
            raise OSError("NV extend unavailable before dispatch")
        self.value = hashlib.sha256(self.value + data).digest()
        if self.fail_after:
            self.fail_after = False
            raise OSError("lost NV extend response")


class FakeExtendTools:
    def __init__(
        self,
        *,
        index=NV_EXTEND_INDEX,
        attributes="ownerread|ownerwrite|nt=extend",
        size=32,
        hash_algorithm="sha256",
        hash_algorithm_id="0xb",
        initial_value=None,
    ):
        self.index = index
        self.attributes = attributes
        self.size = size
        self.hash_algorithm = hash_algorithm
        self.hash_algorithm_id = hash_algorithm_id
        self.value = bytes(32) if initial_value is None else initial_value
        self.read_width = 32
        self.extend_error_after = False
        self.calls = []

    def run(self, executable, arguments):
        arguments = list(arguments)
        self.calls.append((executable, arguments))
        if executable == "tpm2_nvreadpublic":
            return (
                f"0x{self.index:08x}:\n"
                "  hash algorithm:\n"
                f"    friendly: {self.hash_algorithm}\n"
                f"    value: {self.hash_algorithm_id}\n"
                "  attributes:\n"
                f"    friendly: {self.attributes}\n"
                "    value: 0x2000200\n"
                f"  size: {self.size}\n"
                "  authorization policy:\n"
            ).encode()
        if executable == "tpm2_nvread":
            output = arguments[arguments.index("--output") + 1]
            Path(output).write_bytes(self.value[: self.read_width])
            return b""
        if executable == "tpm2_nvextend":
            input_path = arguments[arguments.index("--input") + 1]
            data = Path(input_path).read_bytes()
            self.value = hashlib.sha256(self.value + data).digest()
            if self.extend_error_after:
                self.extend_error_after = False
                raise QueueUnavailable("simulated lost NV extend response")
            return b""
        raise AssertionError(f"unexpected TPM command: {executable}")


def make_auth_file(tmp_path):
    path = tmp_path / "tpm-owner.auth"
    path.write_bytes(b"test-owner-auth-secret")
    path.chmod(0o600)
    return path


def make_adapter(tmp_path, runner=None):
    return TPMNVMonotonicCounter(
        nv_index=NV_INDEX,
        owner_auth_file=make_auth_file(tmp_path),
        runner=runner or FakeTPMTools(),
    )


def make_extend_adapter(tmp_path, runner=None):
    return TPMNVExtendAccumulator(
        nv_index=NV_EXTEND_INDEX,
        owner_auth_file=make_auth_file(tmp_path),
        runner=runner or FakeExtendTools(),
    )


def test_tpm_nv_extend_adapter_verifies_sha256_index_and_extends_digest(tmp_path):
    runner = FakeExtendTools()
    adapter = make_extend_adapter(tmp_path, runner)
    first_digest = b"a" * 32
    adapter.extend(first_digest)
    expected = hashlib.sha256(bytes(32) + first_digest).digest()
    assert adapter.read() == expected
    call = next(args for name, args in runner.calls if name == "tpm2_nvextend")
    assert "file:" + str(tmp_path / "tpm-owner.auth") in call
    assert Path(call[call.index("--input") + 1]).exists() is False


@pytest.mark.parametrize(
    "attributes,size,hash_algorithm",
    [
        ("ownerread|ownerwrite|nt=ordinary", 32, "sha256"),
        ("ownerread|nt=extend", 32, "sha256"),
        ("ownerread|ownerwrite|nt=extend", 8, "sha256"),
        ("ownerread|ownerwrite|nt=extend", 32, "sha1"),
        ("ownerread|ownerwrite|nt=extend|nt=counter", 32, "sha256"),
    ],
)
def test_tpm_nv_extend_adapter_rejects_wrong_type_width_or_hash(tmp_path, attributes, size, hash_algorithm):
    adapter = make_extend_adapter(
        tmp_path,
        FakeExtendTools(attributes=attributes, size=size, hash_algorithm=hash_algorithm),
    )
    with pytest.raises(QueueUnavailable):
        adapter.read()


def test_tpm_nv_extend_adapter_rejects_sha256_name_algorithm_with_wrong_numeric_id(tmp_path):
    adapter = make_extend_adapter(tmp_path, FakeExtendTools(hash_algorithm_id="0xC"))
    with pytest.raises(QueueUnavailable, match="public definition"):
        adapter.read()


def test_tpm_nv_extend_adapter_rejects_wrong_input_or_read_width(tmp_path):
    runner = FakeExtendTools()
    adapter = make_extend_adapter(tmp_path, runner)
    with pytest.raises(ValueError, match="exactly 32 bytes"):
        adapter.extend(b"short")
    runner.read_width = 31
    with pytest.raises(QueueUnavailable, match="noncanonical width"):
        adapter.read()


def test_tpm_nv_adapter_reads_exact_eight_byte_counter_and_increments(tmp_path):
    runner = FakeTPMTools()
    adapter = make_adapter(tmp_path, runner)
    assert adapter.read() == 0
    adapter.increment()
    assert adapter.read() == 1
    assert [call[0] for call in runner.calls].count("tpm2_nvreadpublic") == 3
    increment_call = next(args for name, args in runner.calls if name == "tpm2_nvincrement")
    assert "file:" + str(tmp_path / "tpm-owner.auth") in increment_call
    assert b"test-owner-auth-secret" not in repr(increment_call).encode()


def test_tpm_nv_adapter_accepts_documented_numeric_counter_type(tmp_path):
    adapter = make_adapter(tmp_path, FakeTPMTools(attributes="ownerread|ownerwrite|nt=1"))
    assert adapter.read() == 0


@pytest.mark.parametrize(
    "attributes,size",
    [
        ("ownerread|ownerwrite|nt=ordinary", 8),
        ("ownerread|ownerwrite|authread|nt=counter", 8),
        ("ownerread|nt=counter", 8),
        ("ownerwrite|nt=counter", 8),
        ("ownerread|ownerwrite|nt=counter|nt=ordinary", 8),
        ("ownerread|ownerwrite|nt=counter", 4),
    ],
)
def test_tpm_nv_adapter_rejects_wrong_index_attributes_or_size(tmp_path, attributes, size):
    adapter = make_adapter(tmp_path, FakeTPMTools(attributes=attributes, size=size))
    with pytest.raises(QueueUnavailable):
        adapter.read()


def test_tpm_nv_counter_rejects_sha256_friendly_name_with_wrong_numeric_id(tmp_path):
    adapter = make_adapter(tmp_path, FakeTPMTools(hash_algorithm_id="0xC"))
    with pytest.raises(QueueUnavailable, match="public definition"):
        adapter.read()


def test_tpm_nv_adapter_rejects_missing_index_and_noncanonical_read_width(tmp_path):
    runner = FakeTPMTools(index=NV_INDEX + 1)
    adapter = make_adapter(tmp_path, runner)
    with pytest.raises(QueueUnavailable, match="not defined"):
        adapter.read()

    runner.index = NV_INDEX
    runner.read_width = 7
    with pytest.raises(QueueUnavailable, match="noncanonical width"):
        adapter.read()


def test_tpm_nv_adapter_rejects_unsafe_auth_file_custody(tmp_path):
    auth = make_auth_file(tmp_path)
    auth.chmod(0o644)
    with pytest.raises(QueueUnavailable, match="custody invalid"):
        TPMNVMonotonicCounter(nv_index=NV_INDEX, owner_auth_file=auth, runner=FakeTPMTools())


def test_tpm_nv_adapter_rejects_invalid_index_and_non_device_tcti(tmp_path):
    with pytest.raises(ValueError, match="owner NV handle"):
        TPMNVMonotonicCounter(nv_index=0x00000001, owner_auth_file=make_auth_file(tmp_path), runner=FakeTPMTools())
    with pytest.raises(ValueError, match="device TCTI"):
        TPM2ToolsCommandRunner(tcti="swtpm:host=127.0.0.1,port=2321")


def test_tpm_tools_runner_pins_transient_ek_command_and_autoflush(monkeypatch, tmp_path):
    import subprocess
    from types import SimpleNamespace

    output_dir = tmp_path / "private"
    output_dir.mkdir(mode=0o700)
    output_dir.chmod(0o700)
    output_path = output_dir / "ek-public.pem"
    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured.update(kwargs)
        output_path.write_bytes(_EK_RSA_PEM)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    runner = TPM2ToolsCommandRunner(tcti="device:/dev/tpmrm0", executable_dir=tmp_path)
    result = runner.run("tpm2_createek", ["-G", "rsa", "-R", "-u", str(output_path), "-f", "pem"])
    assert result == b""
    assert captured["argv"] == [str(tmp_path / "tpm2_createek"), "-G", "rsa", "-R", "-u", str(output_path), "-f", "pem"]
    assert captured["env"]["TPM2TOOLS_AUTOFLUSH"] == "yes"
    assert captured["stdin"] == subprocess.DEVNULL
    assert "shell" not in captured


def test_tpm_tools_runner_never_uses_shell_or_exposes_auth_contents(monkeypatch):
    import subprocess
    from types import SimpleNamespace

    captured = {}

    def fake_run(argv, **kwargs):
        captured["argv"] = argv
        captured.update(kwargs)
        return SimpleNamespace(returncode=0, stdout=b"ok", stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run)
    import shutil

    lookup = {}

    def fake_which(name, path=None):
        lookup["path"] = path
        return f"/usr/bin/{name}"

    monkeypatch.setenv("PATH", "/tmp/untrusted-bin")
    monkeypatch.setattr(shutil, "which", fake_which)
    runner = TPM2ToolsCommandRunner(tcti="device:/dev/tpmrm0")
    assert runner.run("tpm2_nvincrement", ["--auth", "file:/secure/auth", "0x01500042"]) == b"ok"
    assert captured["argv"][0].endswith("tpm2_nvincrement")
    assert captured["stdin"] == subprocess.DEVNULL
    assert captured["env"]["TPM2TOOLS_TCTI"] == "device:/dev/tpmrm0"
    assert captured["env"]["PATH"] == "/usr/sbin:/usr/bin:/sbin:/bin"
    assert captured["env"]["TPM2TOOLS_AUTOFLUSH"] == "yes"
    assert lookup["path"] == "/usr/sbin:/usr/bin:/sbin:/bin"
    assert "shell" not in captured


class FakeEKRunner:
    def __init__(self, pem=_EK_RSA_PEM):
        self.pem = pem
        self.calls = []

    def run(self, executable, arguments):
        self.calls.append((executable, list(arguments)))
        if executable != "tpm2_createek":
            raise AssertionError("unexpected TPM identity command")
        output_path = Path(arguments[arguments.index("-u") + 1])
        output_path.write_bytes(self.pem)
        return b""


def test_tpm_ek_identity_reader_returns_spki_fingerprint_and_uses_transient_profile():
    runner = FakeEKRunner()
    assert TPM2ToolsEKIdentityReader(runner=runner, algorithm="rsa").read_public_key_sha256() == _EK_RSA_SHA256
    executable, arguments = runner.calls[0]
    assert executable == "tpm2_createek"
    assert arguments[:3] == ["-G", "rsa", "-R"]
    assert arguments[3] == "-u"
    assert arguments[5:] == ["-f", "pem"]
    assert "-c" not in arguments


def test_tpm_ek_identity_reader_supports_ecc_and_rejects_profile_mismatch():
    assert (
        TPM2ToolsEKIdentityReader(runner=FakeEKRunner(_EK_ECC_PEM), algorithm="ecc").read_public_key_sha256()
        == _EK_ECC_SHA256
    )
    with pytest.raises(QueueUnavailable, match="RSA EK public key profile"):
        TPM2ToolsEKIdentityReader(runner=FakeEKRunner(_EK_ECC_PEM), algorithm="rsa").read_public_key_sha256()
    with pytest.raises(ValueError, match="algorithm must be rsa or ecc"):
        TPM2ToolsEKIdentityReader(runner=FakeEKRunner(), algorithm="ed25519")


def test_tpm_ek_identity_reader_rejects_invalid_or_missing_public_output():
    class MissingOutput:
        def run(self, executable, arguments):
            return b""

    class InvalidPem:
        def run(self, executable, arguments):
            Path(arguments[arguments.index("-u") + 1]).write_bytes(b"not a public key")
            return b""

    with pytest.raises(QueueUnavailable, match="output unavailable"):
        TPM2ToolsEKIdentityReader(runner=MissingOutput()).read_public_key_sha256()
    with pytest.raises(QueueUnavailable, match="PEM invalid"):
        TPM2ToolsEKIdentityReader(runner=InvalidPem()).read_public_key_sha256()


def test_tpm_tools_runner_rejects_persistent_ek_handles_and_unsafe_output_paths(tmp_path):
    runner = TPM2ToolsCommandRunner(tcti="device:/dev/tpmrm0", executable_dir=tmp_path)
    with pytest.raises(ValueError, match="arguments are not allowlisted"):
        runner.run("tpm2_createek", ["-G", "rsa", "-c", "0x81010001", "-u", str(tmp_path / "ek.pem"), "-f", "pem"])
    unsafe = tmp_path / "unsafe"
    unsafe.mkdir()
    unsafe.chmod(0o755)
    with pytest.raises(ValueError, match="output path custody invalid"):
        runner.run("tpm2_createek", ["-G", "rsa", "-R", "-u", str(unsafe / "ek.pem"), "-f", "pem"])


def test_tpm_guarded_anchor_advances_counter_before_acknowledging_cas(tmp_path):
    _, witness, anchor, _, pinned_witness, current = stores(tmp_path)
    counter = FakeCounter()
    guarded = TPMGuardedMonotonicAnchor(
        anchor,
        counter=counter,
        digest_accumulator=FakeExtendAccumulator(),
        genesis_extend_value=GENESIS_EXTEND_VALUE,
        authorize_tpm_advance=lambda: True,
    )
    wrapped = ExternallyAnchoredMonotonicWitness(
        witness,
        anchor=guarded,
        pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
    )
    committed = wrapped.compare_and_swap(
        expected_sequence=0,
        expected_receipt_sha256=current.digest_sha256,
        payload=candidate(current, [b"\x81" + b"a" * 31]),
    )
    assert counter.value == 1
    expected_extend = hashlib.sha256(
        GENESIS_EXTEND_VALUE + bytes.fromhex(guarded._verify_head().digest_sha256)
    ).digest()
    assert guarded.digest_accumulator.read() == expected_extend
    assert guarded.read_latest() == anchor.read_latest()
    from assistx.heavy_tombstone_witness import verify_signed_receipt

    assert verify_signed_receipt(committed, pinned_key=pinned_witness).payload["sequence"] == 1


def test_tpm_ahead_of_restored_anchor_database_is_a_hard_hold(tmp_path):
    _, witness, anchor, _, pinned_witness, current = stores(tmp_path)
    backup = tmp_path / "anchor-genesis.sqlite3"
    shutil.copy2(anchor.path, backup)
    counter = FakeCounter()
    guarded = TPMGuardedMonotonicAnchor(
        anchor,
        counter=counter,
        digest_accumulator=FakeExtendAccumulator(),
        genesis_extend_value=GENESIS_EXTEND_VALUE,
        authorize_tpm_advance=lambda: True,
    )
    wrapped = ExternallyAnchoredMonotonicWitness(
        witness,
        anchor=guarded,
        pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
    )
    wrapped.compare_and_swap(
        expected_sequence=0,
        expected_receipt_sha256=current.digest_sha256,
        payload=candidate(current, [b"\x82" + b"b" * 31]),
    )
    assert counter.value == 1
    os.replace(backup, anchor.path)
    with pytest.raises(QueueUnavailable, match="digest accumulator does not match"):
        guarded.read_latest()


def test_crash_after_anchor_commit_before_tpm_increment_recovers_forward(tmp_path):
    _, witness, anchor, _, pinned_witness, current = stores(tmp_path)
    counter = FakeCounter()
    counter.fail_before = True
    guarded = TPMGuardedMonotonicAnchor(
        anchor,
        counter=counter,
        digest_accumulator=FakeExtendAccumulator(),
        genesis_extend_value=GENESIS_EXTEND_VALUE,
        authorize_tpm_advance=lambda: True,
    )
    payload = candidate(current, [b"\x83" + b"c" * 31])
    receipt = witness._prepare_successor_receipt(
        expected_sequence=0,
        expected_receipt_sha256=current.digest_sha256,
        payload=payload,
    )
    head = guarded._verify_head()
    with pytest.raises(QueueUnavailable, match="did not reach expected high-water"):
        guarded.compare_and_swap(
            expected_sequence=0,
            expected_anchor_sha256=head.digest_sha256,
            witness_receipt=receipt,
        )
    assert counter.value == 0
    assert guarded._verify_head().sequence == 1
    assert guarded.read_latest() == anchor.read_latest()
    assert counter.value == 1


def test_lost_tpm_increment_response_is_resolved_by_readback(tmp_path):
    _, witness, anchor, _, pinned_witness, current = stores(tmp_path)
    counter = FakeCounter()
    counter.fail_after = True
    guarded = TPMGuardedMonotonicAnchor(
        anchor,
        counter=counter,
        digest_accumulator=FakeExtendAccumulator(),
        genesis_extend_value=GENESIS_EXTEND_VALUE,
        authorize_tpm_advance=lambda: True,
    )
    assert guarded.read_latest() == anchor.read_latest()
    payload = candidate(current, [b"\x84" + b"d" * 31])
    receipt = witness._prepare_successor_receipt(
        expected_sequence=0,
        expected_receipt_sha256=current.digest_sha256,
        payload=payload,
    )
    head = guarded._verify_head()
    anchor.compare_and_swap(
        expected_sequence=head.sequence,
        expected_anchor_sha256=head.digest_sha256,
        witness_receipt=receipt,
    )
    # The increment lands but its response is lost; readback proves exactly +1.
    assert guarded.read_latest() == anchor.read_latest()
    assert counter.value == 1


def test_signed_anchor_too_far_ahead_of_tpm_fails_closed(tmp_path):
    _, witness, anchor, _, pinned_witness, current = stores(tmp_path)
    from assistx.heavy_tombstone_witness import verify_signed_receipt
    from assistx.heavy_tombstone_witness_sqlite import _signed_receipt

    previous = current
    keys = []
    for sequence in range(1, 4):
        keys.append(bytes([0x90 + sequence]) + bytes([sequence]) * 31)
        payload = candidate(previous, keys)
        receipt = _signed_receipt(witness.private_key, witness.key_id, payload)
        anchor.compare_and_swap(
            expected_sequence=sequence - 1,
            expected_anchor_sha256=verify_anchor_receipt(
                anchor.read_latest(),
                pinned_anchor_key=anchor.pinned_anchor_key,
                pinned_witness_key=pinned_witness,
                expected_anchor_id=anchor.anchor_id,
            ).digest_sha256,
            witness_receipt=receipt,
        )
        previous = verify_signed_receipt(receipt, pinned_key=pinned_witness)
    guarded = TPMGuardedMonotonicAnchor(
        anchor,
        counter=FakeCounter(),
        digest_accumulator=FakeExtendAccumulator(),
        genesis_extend_value=GENESIS_EXTEND_VALUE,
        max_recovery_gap=2,
        authorize_tpm_advance=lambda: True,
    )
    with pytest.raises(QueueUnavailable, match="too far ahead"):
        guarded.read_latest()


def test_tpm_guard_can_back_the_standalone_anchor_http_service(tmp_path):
    _, _, anchor, _, _, _ = stores(tmp_path)
    guarded = TPMGuardedMonotonicAnchor(
        anchor,
        counter=FakeCounter(),
        digest_accumulator=FakeExtendAccumulator(),
        genesis_extend_value=GENESIS_EXTEND_VALUE,
        authorize_tpm_advance=lambda: True,
    )
    app = create_anchor_app(guarded, authorize_request=lambda request: True)
    from fastapi.testclient import TestClient

    with TestClient(app) as client:
        response = client.get(f"/v1/anchors/{anchor.anchor_id}/head")
    assert response.status_code == 200
    assert "receipt_b64" in response.json()


def test_tpm_digest_extend_detects_same_sequence_anchor_fork(tmp_path):
    _, witness, anchor, _, pinned_witness, current = stores(tmp_path)
    counter = FakeCounter()
    accumulator = FakeExtendAccumulator()
    guarded = TPMGuardedMonotonicAnchor(
        anchor,
        counter=counter,
        digest_accumulator=accumulator,
        genesis_extend_value=GENESIS_EXTEND_VALUE,
        authorize_tpm_advance=lambda: True,
    )
    canonical_payload = candidate(current, [b"\xa1" + b"f" * 31])
    canonical_receipt = witness._prepare_successor_receipt(
        expected_sequence=0,
        expected_receipt_sha256=current.digest_sha256,
        payload=canonical_payload,
    )
    anchor.compare_and_swap(
        expected_sequence=0,
        expected_anchor_sha256=guarded._verify_head().digest_sha256,
        witness_receipt=canonical_receipt,
    )
    assert guarded.read_latest() == anchor.read_latest()
    assert counter.value == 1

    # Build a different, correctly signed sequence-1 history with the same
    # anchor key. The TPM's digest chain must reject this same-sequence fork.
    from assistx.heavy_tombstone_monotonic_anchor import verify_anchor_receipt

    genesis_anchor_raw = anchor.read_all_history()[0]
    genesis_witness_raw = verify_anchor_receipt(
        genesis_anchor_raw,
        pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
        expected_anchor_id=anchor.anchor_id,
    ).witness.raw
    alternate_path = tmp_path / "alternate-anchor.sqlite3"
    alternate = type(anchor).create(
        alternate_path,
        anchor_id=anchor.anchor_id,
        key_id=anchor.key_id,
        private_key=anchor.private_key,
        pinned_witness_key=pinned_witness,
        genesis_witness_receipt=genesis_witness_raw,
        authorize=lambda _key_id: True,
    )
    alternate_payload = candidate(current, [b"\xa2" + b"g" * 31])
    alternate_receipt = witness._prepare_successor_receipt(
        expected_sequence=0,
        expected_receipt_sha256=current.digest_sha256,
        payload=alternate_payload,
    )
    alternate_head = verify_anchor_receipt(
        alternate.read_latest(),
        pinned_anchor_key=alternate.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
        expected_anchor_id=alternate.anchor_id,
    )
    alternate.compare_and_swap(
        expected_sequence=0,
        expected_anchor_sha256=alternate_head.digest_sha256,
        witness_receipt=alternate_receipt,
    )
    os.replace(alternate_path, anchor.path)
    with pytest.raises(QueueUnavailable, match="digest accumulator does not match"):
        guarded.read_latest()


def test_crash_after_anchor_commit_before_tpm_extend_recovers_forward(tmp_path):
    _, witness, anchor, _, _, current = stores(tmp_path)
    counter = FakeCounter()
    accumulator = FakeExtendAccumulator()
    accumulator.fail_before = True
    guarded = TPMGuardedMonotonicAnchor(
        anchor,
        counter=counter,
        digest_accumulator=accumulator,
        genesis_extend_value=GENESIS_EXTEND_VALUE,
        authorize_tpm_advance=lambda: True,
    )
    receipt = witness._prepare_successor_receipt(
        expected_sequence=0,
        expected_receipt_sha256=current.digest_sha256,
        payload=candidate(current, [b"\xb1" + b"h" * 31]),
    )
    with pytest.raises(QueueUnavailable, match="did not reach expected chain state"):
        guarded.compare_and_swap(
            expected_sequence=0,
            expected_anchor_sha256=guarded._verify_head().digest_sha256,
            witness_receipt=receipt,
        )
    assert counter.value == 0
    assert accumulator.value == GENESIS_EXTEND_VALUE
    assert guarded.read_latest() == anchor.read_latest()
    assert counter.value == 1
    assert accumulator.value != GENESIS_EXTEND_VALUE


def test_lost_tpm_extend_response_is_resolved_by_digest_readback(tmp_path):
    _, witness, anchor, _, _, current = stores(tmp_path)
    counter = FakeCounter()
    accumulator = FakeExtendAccumulator()
    accumulator.fail_after = True
    guarded = TPMGuardedMonotonicAnchor(
        anchor,
        counter=counter,
        digest_accumulator=accumulator,
        genesis_extend_value=GENESIS_EXTEND_VALUE,
        authorize_tpm_advance=lambda: True,
    )
    receipt = witness._prepare_successor_receipt(
        expected_sequence=0,
        expected_receipt_sha256=current.digest_sha256,
        payload=candidate(current, [b"\xb2" + b"i" * 31]),
    )
    # The first extend lands despite its lost response. Readback proves the
    # exact digest prefix, allowing the guarded CAS to finish without retrying.
    guarded.compare_and_swap(
        expected_sequence=0,
        expected_anchor_sha256=guarded._verify_head().digest_sha256,
        witness_receipt=receipt,
    )
    assert guarded.read_latest() == anchor.read_latest()
    assert counter.value == 1
    assert accumulator.value != GENESIS_EXTEND_VALUE


def test_tpm_guard_rejects_different_devices_and_reused_nv_index(tmp_path):
    _, _, anchor, _, _, _ = stores(tmp_path)
    auth = make_auth_file(tmp_path)
    counter = TPMNVMonotonicCounter(
        nv_index=NV_INDEX,
        owner_auth_file=auth,
        runner=TPM2ToolsCommandRunner(tcti="device:/dev/tpm0"),
    )
    other_device_extend = TPMNVExtendAccumulator(
        nv_index=NV_EXTEND_INDEX,
        owner_auth_file=auth,
        runner=TPM2ToolsCommandRunner(tcti="device:/dev/tpmrm0"),
    )
    with pytest.raises(ValueError, match="same TPM TCTI"):
        TPMGuardedMonotonicAnchor(
            anchor,
            counter=counter,
            digest_accumulator=other_device_extend,
            genesis_extend_value=GENESIS_EXTEND_VALUE,
            authorize_tpm_advance=lambda: True,
        )
    same_index_extend = TPMNVExtendAccumulator(
        nv_index=NV_INDEX,
        owner_auth_file=auth,
        runner=TPM2ToolsCommandRunner(tcti="device:/dev/tpm0"),
    )
    with pytest.raises(ValueError, match="distinct NV indices"):
        TPMGuardedMonotonicAnchor(
            anchor,
            counter=counter,
            digest_accumulator=same_index_extend,
            genesis_extend_value=GENESIS_EXTEND_VALUE,
            authorize_tpm_advance=lambda: True,
        )


def test_real_tpm_extend_adapter_resolves_lost_response_by_readback(tmp_path):
    _, witness, anchor, _, _, current = stores(tmp_path)
    counter = FakeCounter()
    runner = FakeExtendTools(initial_value=GENESIS_EXTEND_VALUE)
    accumulator = make_extend_adapter(tmp_path, runner)
    guarded = TPMGuardedMonotonicAnchor(
        anchor,
        counter=counter,
        digest_accumulator=accumulator,
        genesis_extend_value=GENESIS_EXTEND_VALUE,
        authorize_tpm_advance=lambda: True,
    )
    receipt = witness._prepare_successor_receipt(
        expected_sequence=0,
        expected_receipt_sha256=current.digest_sha256,
        payload=candidate(current, [b"\xc1" + b"j" * 31]),
    )
    anchor.compare_and_swap(
        expected_sequence=0,
        expected_anchor_sha256=guarded._verify_head().digest_sha256,
        witness_receipt=receipt,
    )
    runner.extend_error_after = True
    assert guarded.read_latest() == anchor.read_latest()
    assert counter.value == 1
    assert runner.value != GENESIS_EXTEND_VALUE


def test_empty_replacement_tpm_cannot_silently_reenroll_from_signed_history(tmp_path):
    _, _, anchor, _, _, _ = stores(tmp_path)
    replacement = FakeExtendAccumulator(value=bytes(32))
    guarded = TPMGuardedMonotonicAnchor(
        anchor,
        counter=FakeCounter(value=0),
        digest_accumulator=replacement,
        genesis_extend_value=GENESIS_EXTEND_VALUE,
        authorize_tpm_advance=lambda: True,
    )
    with pytest.raises(QueueUnavailable, match="digest accumulator does not match"):
        guarded.read_latest()
    assert replacement.value == bytes(32)


def test_tpm_guard_rejects_zero_or_wrong_width_genesis_pin(tmp_path):
    _, _, anchor, _, _, _ = stores(tmp_path)
    with pytest.raises(ValueError, match="nonzero pinned 32-byte genesis"):
        TPMGuardedMonotonicAnchor(
            anchor,
            counter=FakeCounter(),
            digest_accumulator=FakeExtendAccumulator(),
            genesis_extend_value=bytes(32),
            authorize_tpm_advance=lambda: True,
        )
    with pytest.raises(ValueError, match="nonzero pinned 32-byte genesis"):
        TPMGuardedMonotonicAnchor(
            anchor,
            counter=FakeCounter(),
            digest_accumulator=FakeExtendAccumulator(),
            genesis_extend_value=b"short",
            authorize_tpm_advance=lambda: True,
        )


def test_tpm_guard_refuses_interrupted_recovery_without_explicit_operator_authorization(tmp_path):
    _, witness, anchor, _, pinned_witness, current = stores(tmp_path)
    witness_receipt = witness._prepare_successor_receipt(
        expected_sequence=0,
        expected_receipt_sha256=current.digest_sha256,
        payload=candidate(current, [b"\xd1" + b"k" * 31]),
    )
    anchor_head = verify_anchor_receipt(
        anchor.read_latest(),
        pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
        expected_anchor_id=anchor.anchor_id,
    )
    anchor.compare_and_swap(
        expected_sequence=0,
        expected_anchor_sha256=anchor_head.digest_sha256,
        witness_receipt=witness_receipt,
    )

    counter = FakeCounter(value=0)
    accumulator = FakeExtendAccumulator()
    guarded = TPMGuardedMonotonicAnchor(
        anchor,
        counter=counter,
        digest_accumulator=accumulator,
        genesis_extend_value=GENESIS_EXTEND_VALUE,
        authorize_tpm_advance=lambda: False,
    )
    with pytest.raises(QueueUnavailable, match="explicit operator authorization"):
        guarded.read_latest()
    assert counter.value == 0
    assert accumulator.value == GENESIS_EXTEND_VALUE


def test_tpm_guard_refuses_anchor_cas_before_sqlite_commit_without_operator_authorization(tmp_path):
    _, _, anchor, _, pinned_witness, _ = stores(tmp_path)
    anchor_head = verify_anchor_receipt(
        anchor.read_latest(),
        pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
        expected_anchor_id=anchor.anchor_id,
    )
    counter = FakeCounter(value=0)
    accumulator = FakeExtendAccumulator()
    guarded = TPMGuardedMonotonicAnchor(
        anchor,
        counter=counter,
        digest_accumulator=accumulator,
        genesis_extend_value=GENESIS_EXTEND_VALUE,
        authorize_tpm_advance=lambda: False,
    )
    with pytest.raises(QueueUnavailable, match="explicit operator authorization"):
        guarded.compare_and_swap(
            expected_sequence=0,
            expected_anchor_sha256=anchor_head.digest_sha256,
            witness_receipt=b"not-read-because-authorization-is-checked-first",
        )
    after = verify_anchor_receipt(
        anchor.read_latest(),
        pinned_anchor_key=anchor.pinned_anchor_key,
        pinned_witness_key=pinned_witness,
        expected_anchor_id=anchor.anchor_id,
    )
    assert after.digest_sha256 == anchor_head.digest_sha256
    assert counter.value == 0
    assert accumulator.value == GENESIS_EXTEND_VALUE
