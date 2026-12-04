from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from assistx.heavy_task_queue import QueueUnavailable
from assistx.heavy_tombstone_tpm_preflight import (
    TPMPreflightInputError,
    inspect_enrollment_plan,
    parse_nv_public_inventory,
)

COUNTER = 0x01500042
EXTEND = 0x01500043
GENESIS_NONCE = b"assistx-tpm-genesis-nonce-2026-12-04".ljust(32, b"\x00")
GENESIS_EXTEND_VALUE = hashlib.sha256(bytes(32) + GENESIS_NONCE).digest()
GENESIS_EXTEND_HEX = GENESIS_EXTEND_VALUE.hex()


def auth_file(tmp_path: Path) -> Path:
    path = tmp_path / "tpm-owner.auth"
    path.write_bytes(b"test-only-owner-auth")
    path.chmod(0o600)
    return path


def entry(
    handle: int,
    *,
    algorithm: str = "sha256",
    attrs: str = "ownerread|ownerwrite|nt=counter",
    size: int = 8,
    algorithm_id: str = "0xB",
) -> str:
    return (
        f"0x{handle:08x}:\n"
        "  hash algorithm:\n"
        f"    friendly: {algorithm}\n"
        f"    value: {algorithm_id}\n"
        "  attributes:\n"
        f"    friendly: {attrs}\n"
        "    value: 0x2000200\n"
        f"  size: {size}\n"
        "  authorization policy:\n"
    )


class FakeRunner:
    def __init__(self, raw: bytes, *, counter_value: int = 0, extend_value: bytes | None = None):
        self.raw = raw
        self.counter_value = counter_value
        self.extend_value = GENESIS_EXTEND_VALUE if extend_value is None else extend_value
        self.calls = []

    def run(self, executable, arguments):
        arguments = list(arguments)
        self.calls.append((executable, arguments))
        if executable == "tpm2_nvreadpublic" and not arguments:
            return self.raw
        if executable == "tpm2_nvread":
            handle = int(arguments[-1], 0)
            output = Path(arguments[arguments.index("--output") + 1])
            if handle == COUNTER:
                output.write_bytes(self.counter_value.to_bytes(8, "big"))
            elif handle == EXTEND:
                output.write_bytes(self.extend_value)
            else:
                raise AssertionError("preflight read an unplanned NV handle")
            return b""
        raise AssertionError("preflight attempted a TPM mutation or unsupported command")


def test_inventory_parser_reads_multiple_entries_and_sorts_handles():
    raw = (entry(EXTEND, attrs="ownerread|ownerwrite|nt=extend", size=32) + entry(COUNTER)).encode()
    parsed = parse_nv_public_inventory(raw)
    assert [item.handle for item in parsed] == [COUNTER, EXTEND]
    assert parsed[0].size == 8
    assert parsed[0].name_algorithm == "sha256"
    assert parsed[0].attributes == ("ownerread", "ownerwrite", "nt=counter")
    assert parsed[1].size == 32
    assert "nt=extend" in parsed[1].attributes


def test_empty_inventory_is_a_valid_read_only_reservation_candidate(tmp_path):
    report = inspect_enrollment_plan(
        FakeRunner(b""),
        counter_index=COUNTER,
        extend_index=EXTEND,
        mode="reserve",
        owner_auth_file=str(auth_file(tmp_path)),
    )
    assert report["decision"] == "READY_FOR_EXPLICIT_OPERATOR_PROVISIONING"
    assert report["reason"] == "both_candidate_handles_are_free_and_auth_file_custody_valid"
    assert report["read_only"] is True
    assert report["provisioning_performed"] is False
    assert report["nv_indices_modified"] is False
    assert report["production_enablement_authorized"] is False
    assert report["inventory_count"] == 0
    assert report["owner_auth_file"]["custody_valid"] is True


def test_reservation_refuses_to_overwrite_either_existing_candidate_handle(tmp_path):
    runner = FakeRunner((entry(COUNTER) + entry(0x01500099, attrs="ownerread|ownerwrite|nt=extend", size=32)).encode())
    report = inspect_enrollment_plan(
        runner,
        counter_index=COUNTER,
        extend_index=EXTEND,
        mode="reserve",
        owner_auth_file=str(auth_file(tmp_path)),
        expected_extend_genesis_sha256=GENESIS_EXTEND_HEX,
    )
    assert report["decision"] == "HOLD"
    assert report["reason"] == "candidate_handle_already_defined_never_overwrite_or_redefine"
    assert report["counter"]["present"] is True
    assert report["extend"]["present"] is False
    assert runner.calls == [("tpm2_nvreadpublic", [])]


def test_verify_mode_requires_both_public_definitions_and_auth_file_custody(tmp_path):
    raw = (entry(COUNTER) + entry(EXTEND, attrs="ownerread|ownerwrite|nt=extend", size=32)).encode()
    report = inspect_enrollment_plan(
        FakeRunner(raw),
        counter_index=COUNTER,
        extend_index=EXTEND,
        mode="verify",
        owner_auth_file=str(auth_file(tmp_path)),
        expected_extend_genesis_sha256=GENESIS_EXTEND_HEX,
    )
    assert report["decision"] == "READY_FOR_EXPLICIT_ANCHOR_GENESIS_ENROLLMENT"
    assert report["counter"]["metadata_match"] is True
    assert report["extend"]["metadata_match"] is True
    assert report["authenticated_nv_readback_performed"] is True
    assert report["authenticated_nv_readback"]["counter_initial_value_zero"] is True
    assert report["authenticated_nv_readback"]["extend_initial_value_matches_pinned_genesis"] is True
    assert report["production_enablement_authorized"] is False


@pytest.mark.parametrize(
    "raw",
    [
        (entry(COUNTER) + entry(EXTEND, attrs="ownerread|ownerwrite|nt=extend", size=8)).encode(),
        (
            entry(COUNTER, attrs="ownerread|ownerwrite|authread|nt=counter")
            + entry(EXTEND, attrs="ownerread|ownerwrite|nt=extend", size=32)
        ).encode(),
        (entry(COUNTER, algorithm="sha1") + entry(EXTEND, attrs="ownerread|ownerwrite|nt=extend", size=32)).encode(),
        (entry(COUNTER, algorithm_id="0xC") + entry(EXTEND, attrs="ownerread|ownerwrite|nt=extend", size=32)).encode(),
        (entry(COUNTER) + entry(EXTEND, attrs="ownerread|ownerwrite|authwrite|nt=extend", size=32)).encode(),
        (
            entry(COUNTER, attrs="ownerread|ownerwrite|nt=counter|nt=extend")
            + entry(EXTEND, attrs="ownerread|ownerwrite|nt=extend", size=32)
        ).encode(),
    ],
)
def test_verify_mode_holds_on_wrong_size_hash_or_non_owner_auth_path(raw, tmp_path):
    report = inspect_enrollment_plan(
        FakeRunner(raw),
        counter_index=COUNTER,
        extend_index=EXTEND,
        mode="verify",
        owner_auth_file=str(auth_file(tmp_path)),
        expected_extend_genesis_sha256=GENESIS_EXTEND_HEX,
    )
    assert report["decision"] == "HOLD"
    assert report["production_enablement_authorized"] is False


def test_inventory_parser_rejects_duplicate_handles_and_malformed_metadata():
    with pytest.raises(QueueUnavailable, match="duplicate handle"):
        parse_nv_public_inventory((entry(COUNTER) + entry(COUNTER)).encode())
    with pytest.raises(QueueUnavailable, match="missing or duplicate hash algorithm"):
        parse_nv_public_inventory(
            f"0x{COUNTER:08x}:\n  attributes:\n    friendly: ownerread|ownerwrite|nt=counter\n  size: 8\n".encode()
        )
    with pytest.raises(QueueUnavailable, match="no parseable index headers"):
        parse_nv_public_inventory(b"not an NV inventory")
    with pytest.raises(QueueUnavailable, match="NUL"):
        parse_nv_public_inventory(b"\x00")


@pytest.mark.parametrize(
    "counter,extend",
    [
        (COUNTER, COUNTER),
        (0x00000001, EXTEND),
        (0x02000001, EXTEND),
        (True, EXTEND),
    ],
)
def test_preflight_rejects_bad_or_reused_owner_nv_handles(counter, extend):
    with pytest.raises(TPMPreflightInputError):
        inspect_enrollment_plan(FakeRunner(b""), counter_index=counter, extend_index=extend)


def test_reservation_holds_without_private_owner_auth_file(tmp_path):
    report = inspect_enrollment_plan(FakeRunner(b""), counter_index=COUNTER, extend_index=EXTEND, mode="reserve")
    assert report["decision"] == "HOLD"
    assert report["reason"] == "owner_auth_file_not_supplied"
    assert report["owner_auth_file"]["custody_valid"] is False


def test_reservation_holds_when_owner_auth_file_is_group_readable(tmp_path):
    path = auth_file(tmp_path)
    path.chmod(0o640)
    report = inspect_enrollment_plan(
        FakeRunner(b""),
        counter_index=COUNTER,
        extend_index=EXTEND,
        mode="reserve",
        owner_auth_file=str(path),
    )
    assert report["decision"] == "HOLD"
    assert report["reason"] == "owner_auth_file_custody_invalid"


def test_cli_reports_hold_without_tpm_access_and_never_attempts_provisioning(monkeypatch, capsys, tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/heavy-tombstone-tpm-enrollment-preflight.py"
    spec = importlib.util.spec_from_file_location("tpm_enrollment_preflight", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    class DeniedRunner:
        def __init__(self, **_kwargs):
            pass

        def run(self, executable, arguments):
            raise QueueUnavailable("simulated device permission denied")

    monkeypatch.setattr(module, "TPM2ToolsCommandRunner", DeniedRunner)
    monkeypatch.setattr(
        "sys.argv",
        [
            str(script),
            "--counter-index",
            hex(COUNTER),
            "--extend-index",
            hex(EXTEND),
            "--owner-auth-file",
            str(auth_file(tmp_path)),
        ],
    )
    assert module.main() == 2
    report = json.loads(capsys.readouterr().out)
    assert report["decision"] == "HOLD"
    assert report["reason"] == "tpm_inventory_or_configuration_unavailable"
    assert report["nv_indices_modified"] is False
    assert report["production_enablement_authorized"] is False


def test_verify_mode_holds_without_pinned_genesis_digest(tmp_path):
    raw = (entry(COUNTER) + entry(EXTEND, attrs="ownerread|ownerwrite|nt=extend", size=32)).encode()
    report = inspect_enrollment_plan(
        FakeRunner(raw),
        counter_index=COUNTER,
        extend_index=EXTEND,
        mode="verify",
        owner_auth_file=str(auth_file(tmp_path)),
    )
    assert report["decision"] == "HOLD"
    assert report["reason"] == "pinned_extend_genesis_digest_required"
    assert report["authenticated_nv_readback_performed"] is False


@pytest.mark.parametrize(
    "counter_value,extend_value",
    [
        (1, GENESIS_EXTEND_VALUE),
        (0, bytes(32)),
        (1, bytes(32)),
    ],
)
def test_verify_mode_holds_when_tpm_values_do_not_match_enrollment(counter_value, extend_value, tmp_path):
    raw = (entry(COUNTER) + entry(EXTEND, attrs="ownerread|ownerwrite|nt=extend", size=32)).encode()
    report = inspect_enrollment_plan(
        FakeRunner(raw, counter_value=counter_value, extend_value=extend_value),
        counter_index=COUNTER,
        extend_index=EXTEND,
        mode="verify",
        owner_auth_file=str(auth_file(tmp_path)),
        expected_extend_genesis_sha256=GENESIS_EXTEND_HEX,
    )
    assert report["decision"] == "HOLD"
    assert report["reason"] == "initial_tpm_values_do_not_match_pinned_genesis"
    assert report["authenticated_nv_readback_performed"] is True
    assert report["production_enablement_authorized"] is False


def test_reserve_mode_holds_if_a_genesis_pin_already_exists(tmp_path):
    report = inspect_enrollment_plan(
        FakeRunner(b""),
        counter_index=COUNTER,
        extend_index=EXTEND,
        mode="reserve",
        owner_auth_file=str(auth_file(tmp_path)),
        expected_extend_genesis_sha256=GENESIS_EXTEND_HEX,
    )
    assert report["decision"] == "HOLD"
    assert report["reason"] == "existing_genesis_pin_detected_requires_explicit_reenrollment_review"
    assert report["nv_indices_modified"] is False
