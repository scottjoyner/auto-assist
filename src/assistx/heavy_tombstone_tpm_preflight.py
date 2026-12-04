"""Read-only TPM NV enrollment preflight for the external tombstone anchor.

This module derives a transient standard EK public key and inventories public
NV metadata. It never defines, undefines, clears, writes, increments, or extends
an NV index. A successful report is not provisioning authorization or proof of
physical EK-certificate authenticity; the fingerprint must be independently
verified and pinned out of band.
"""

from __future__ import annotations

import hmac
import re
from dataclasses import asdict, dataclass
from typing import Literal

from assistx.heavy_task_queue import QueueUnavailable
from assistx.heavy_tombstone_tpm_nv_anchor import (
    TPM2ToolsEKIdentityReader,
    TPMCommandRunner,
    TPMNVExtendAccumulator,
    TPMNVMonotonicCounter,
    validate_owner_auth_file,
)

_SCHEMA = "assistx-tpm-nv-enrollment-preflight/v1"
_MAX_INVENTORY_BYTES = 1024 * 1024
_HANDLE_MIN = 0x01000000
_HANDLE_MAX = 0x01FFFFFF


class TPMPreflightInputError(ValueError):
    """Invalid operator-supplied enrollment plan."""


@dataclass(frozen=True, slots=True)
class TPMNVPublicEntry:
    handle: int
    name_algorithm: str
    name_algorithm_id: int
    attributes: tuple[str, ...]
    attributes_value: int
    size: int


def _parse_integer(value: str, *, field: str) -> int:
    try:
        return int(value, 0)
    except (TypeError, ValueError):
        raise QueueUnavailable(f"TPM NV inventory has invalid {field}") from None


def _child_value(lines: list[str], section: str, child: str) -> str:
    matches = [index for index, line in enumerate(lines) if line.strip() == f"{section}:"]
    if len(matches) != 1:
        raise QueueUnavailable(f"TPM NV inventory has missing or duplicate {section}")
    start = matches[0]
    parent_indent = len(lines[start]) - len(lines[start].lstrip())
    values: list[str] = []
    for line in lines[start + 1 :]:
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        if indent <= parent_indent:
            break
        key, separator, value = line.strip().partition(":")
        if separator and key == child:
            values.append(value.strip())
    if len(values) != 1 or not values[0]:
        raise QueueUnavailable(f"TPM NV inventory has missing or duplicate {section}.{child}")
    return values[0]


def parse_nv_public_inventory(raw: bytes) -> tuple[TPMNVPublicEntry, ...]:
    """Parse tpm2_nvreadpublic YAML-like output without a YAML dependency."""
    if type(raw) is not bytes or len(raw) > _MAX_INVENTORY_BYTES:
        raise QueueUnavailable("TPM NV inventory exceeds its bounded input contract")
    try:
        source = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise QueueUnavailable("TPM NV inventory encoding invalid") from None
    if "\x00" in source:
        raise QueueUnavailable("TPM NV inventory contains NUL")
    headers = list(re.finditer(r"(?m)^(0x[0-9a-fA-F]{1,8}):[ \t]*$", source))
    if not headers:
        if source.strip():
            raise QueueUnavailable("TPM NV inventory has no parseable index headers")
        return ()

    entries: list[TPMNVPublicEntry] = []
    seen: set[int] = set()
    for position, header in enumerate(headers):
        handle = int(header.group(1), 16)
        if not _HANDLE_MIN <= handle <= _HANDLE_MAX or handle in seen:
            raise QueueUnavailable("TPM NV inventory contains an invalid or duplicate handle")
        seen.add(handle)
        end = headers[position + 1].start() if position + 1 < len(headers) else len(source)
        lines = source[header.end() : end].splitlines()
        algorithm = _child_value(lines, "hash algorithm", "friendly").lower()
        algorithm_id = _parse_integer(_child_value(lines, "hash algorithm", "value"), field="name algorithm id")
        attributes_text = _child_value(lines, "attributes", "friendly").lower()
        attributes_value = _parse_integer(_child_value(lines, "attributes", "value"), field="attributes value")
        size_line = [line.strip().partition(":")[2].strip() for line in lines if line.strip().startswith("size:")]
        if len(size_line) != 1:
            raise QueueUnavailable("TPM NV inventory has missing or duplicate size")
        size = _parse_integer(size_line[0], field="size")
        attributes = tuple(part.strip() for part in attributes_text.split("|") if part.strip())
        if (
            not algorithm
            or not attributes
            or len(attributes) != len(set(attributes))
            or size < 1
            or size > 4096
            or attributes_value < 0
        ):
            raise QueueUnavailable("TPM NV inventory contains noncanonical public metadata")
        entries.append(
            TPMNVPublicEntry(
                handle=handle,
                name_algorithm=algorithm,
                name_algorithm_id=algorithm_id,
                attributes=attributes,
                attributes_value=attributes_value,
                size=size,
            )
        )
    return tuple(sorted(entries, key=lambda entry: entry.handle))


def _validate_handles(counter_index: int, extend_index: int) -> None:
    for label, handle in (("counter", counter_index), ("extend", extend_index)):
        if type(handle) is not int or not _HANDLE_MIN <= handle <= _HANDLE_MAX:
            raise TPMPreflightInputError(f"{label}_index_must_be_owner_nv_handle")
    if counter_index == extend_index:
        raise TPMPreflightInputError("counter_and_extend_indices_must_be_distinct")


def _entry_report(entry: TPMNVPublicEntry | None) -> dict[str, object]:
    if entry is None:
        return {"present": False, "metadata_match": False}
    return {
        "present": True,
        "metadata_match": False,
        **asdict(entry),
        "attributes": list(entry.attributes),
    }


def inspect_tpm_ek_identity(
    runner: TPMCommandRunner,
    *,
    algorithm: Literal["rsa", "ecc"] = "rsa",
) -> dict[str, object]:
    """Derive the transient EK public key; return a fingerprint for out-of-band pin review."""
    fingerprint = TPM2ToolsEKIdentityReader(runner=runner, algorithm=algorithm).read_public_key_sha256()
    return {
        "schema": "assistx-tpm-ek-identity-preflight/v1",
        "decision": "EK_PUBLIC_KEY_DERIVED_REQUIRES_INDEPENDENT_PIN_REVIEW",
        "algorithm": algorithm,
        "ek_public_spki_sha256": fingerprint,
        "persistent_tpm_state_modified": False,
        "persistent_handles_modified": False,
        "nv_indices_modified": False,
        "transient_object_created": True,
        "transient_object_autoflush_enabled": True,
        "production_enablement_authorized": False,
    }


def inspect_enrollment_plan(
    runner: TPMCommandRunner,
    *,
    counter_index: int,
    extend_index: int,
    mode: Literal["reserve", "verify"] = "reserve",
    owner_auth_file: str | None = None,
    expected_extend_genesis_sha256: str | None = None,
    expected_ek_public_sha256: str | None = None,
    ek_algorithm: Literal["rsa", "ecc"] = "rsa",
) -> dict[str, object]:
    """Inspect proposed NV handles; always returns a non-authorizing report."""
    _validate_handles(counter_index, extend_index)
    if mode not in {"reserve", "verify"}:
        raise TPMPreflightInputError("mode_must_be_reserve_or_verify")

    ek_fingerprint = TPM2ToolsEKIdentityReader(runner=runner, algorithm=ek_algorithm).read_public_key_sha256()
    ek_pin_valid = (
        isinstance(expected_ek_public_sha256, str)
        and re.fullmatch(r"[0-9a-f]{64}", expected_ek_public_sha256) is not None
        and expected_ek_public_sha256 != "0" * 64
        and hmac.compare_digest(ek_fingerprint, expected_ek_public_sha256)
    )
    inventory_raw = runner.run("tpm2_nvreadpublic", [])
    inventory = parse_nv_public_inventory(inventory_raw)
    by_handle = {entry.handle: entry for entry in inventory}
    counter = by_handle.get(counter_index)
    extend = by_handle.get(extend_index)

    counter_report = _entry_report(counter)
    extend_report = _entry_report(extend)
    auth_file_valid = False
    auth_file_reason = "owner_auth_file_not_supplied"
    authenticated_readback_performed = False
    counter_initial_value_zero: bool | None = None
    extend_initial_value_matches: bool | None = None
    if owner_auth_file is not None:
        try:
            validate_owner_auth_file(owner_auth_file)
        except (QueueUnavailable, ValueError):
            auth_file_reason = "owner_auth_file_custody_invalid"
        else:
            auth_file_valid = True
            auth_file_reason = "owner_auth_file_custody_valid"

    if not ek_pin_valid:
        decision = "HOLD"
        reason = (
            "pinned_tpm_ek_fingerprint_required"
            if expected_ek_public_sha256 is None
            else "tpm_ek_public_key_fingerprint_mismatch"
        )
    elif mode == "reserve" and (counter is not None or extend is not None):
        decision = "HOLD"
        reason = "candidate_handle_already_defined_never_overwrite_or_redefine"
    elif mode == "reserve" and expected_extend_genesis_sha256 is not None:
        decision = "HOLD"
        reason = "existing_genesis_pin_detected_requires_explicit_reenrollment_review"
    elif mode == "reserve" and not auth_file_valid:
        decision = "HOLD"
        reason = auth_file_reason
    elif mode == "reserve":
        decision = "READY_FOR_EXPLICIT_OPERATOR_PROVISIONING"
        reason = "both_candidate_handles_are_free_and_auth_file_custody_valid"
    else:
        counter_ok = bool(
            counter
            and counter.size == 8
            and counter.name_algorithm in {"sha256", "0xb"}
            and counter.name_algorithm_id == 0xB
            and {"ownerread", "ownerwrite", "nt=counter"}.issubset(counter.attributes)
            and len([item for item in counter.attributes if item.startswith("nt=")]) == 1
            and not {"authread", "authwrite", "policyread", "policywrite", "ppread", "ppwrite"}.intersection(
                counter.attributes
            )
        )
        extend_ok = bool(
            extend
            and extend.size == 32
            and extend.name_algorithm in {"sha256", "0xb"}
            and extend.name_algorithm_id == 0xB
            and {"ownerread", "ownerwrite", "nt=extend"}.issubset(extend.attributes)
            and len([item for item in extend.attributes if item.startswith("nt=")]) == 1
            and not {"authread", "authwrite", "policyread", "policywrite", "ppread", "ppwrite"}.intersection(
                extend.attributes
            )
        )
        counter_report["metadata_match"] = counter_ok
        extend_report["metadata_match"] = extend_ok
        if not counter_ok or not extend_ok:
            decision = "HOLD"
            reason = "missing_or_mismatched_nv_public_definition"
        elif not auth_file_valid:
            decision = "HOLD"
            reason = auth_file_reason
        elif owner_auth_file is None:
            decision = "HOLD"
            reason = "owner_auth_file_not_supplied"
        elif (
            not isinstance(expected_extend_genesis_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", expected_extend_genesis_sha256) is None
            or expected_extend_genesis_sha256 == "0" * 64
        ):
            decision = "HOLD"
            reason = "pinned_extend_genesis_digest_required"
        else:
            try:
                counter_value = TPMNVMonotonicCounter(
                    nv_index=counter_index,
                    owner_auth_file=owner_auth_file,
                    runner=runner,
                ).read()
                extend_value = TPMNVExtendAccumulator(
                    nv_index=extend_index,
                    owner_auth_file=owner_auth_file,
                    runner=runner,
                ).read()
            except (QueueUnavailable, ValueError):
                decision = "HOLD"
                reason = "authenticated_nv_readback_unavailable"
            else:
                authenticated_readback_performed = True
                counter_initial_value_zero = counter_value == 0
                extend_initial_value_matches = extend_value.hex() == expected_extend_genesis_sha256
                if not counter_initial_value_zero or not extend_initial_value_matches:
                    decision = "HOLD"
                    reason = "initial_tpm_values_do_not_match_pinned_genesis"
                else:
                    decision = "READY_FOR_EXPLICIT_ANCHOR_GENESIS_ENROLLMENT"
                    reason = "public_metadata_auth_file_and_initial_tpm_values_match_pinned_genesis"

    return {
        "schema": _SCHEMA,
        "decision": decision,
        "reason": reason,
        "mode": mode,
        "persistent_tpm_state_modified": False,
        "persistent_handles_modified": False,
        "transient_ek_object_created": True,
        "transient_ek_object_autoflush_enabled": True,
        "provisioning_performed": False,
        "nv_indices_modified": False,
        "production_enablement_authorized": False,
        "tpm_identity": {
            "ek_algorithm": ek_algorithm,
            "ek_public_spki_sha256": ek_fingerprint,
            "matches_independent_pin": ek_pin_valid,
            "transient_object_created": True,
            "transient_object_autoflush_enabled": True,
        },
        "authenticated_nv_readback_performed": authenticated_readback_performed,
        "authenticated_nv_readback": {
            "counter_initial_value_zero": counter_initial_value_zero,
            "extend_initial_value_matches_pinned_genesis": extend_initial_value_matches,
        },
        "owner_auth_file": {
            "supplied": owner_auth_file is not None,
            "custody_checked": owner_auth_file is not None,
            "custody_valid": auth_file_valid,
            "reason": auth_file_reason,
        },
        "inventory_count": len(inventory),
        "inventory": [
            {
                "handle": entry.handle,
                "name_algorithm": entry.name_algorithm,
                "name_algorithm_id": entry.name_algorithm_id,
                "attributes": list(entry.attributes),
                "attributes_value": entry.attributes_value,
                "size": entry.size,
            }
            for entry in inventory
        ],
        "counter": counter_report,
        "extend": extend_report,
    }
