"""TPM-anchored anti-rollback witness for owner-auth backup generations."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path

from .heavy_agent_graph_witness import HTTPSWitnessAuthority, WitnessBinding

CONFIG_SCHEMA = "assistx.owner-auth-backup-witness-config.v1"
IDENTITY_SCHEMA = "assistx.owner-auth-backup-witness-identity.v1"
ZERO_DIGEST = "0" * 64
_SCOPE_RE = re.compile(r"[A-Za-z0-9_.:-]{1,256}")
_SHA_RE = re.compile(r"[0-9a-f]{64}")


class OwnerAuthBackupWitnessHold(RuntimeError):
    """The independent owner-auth backup witness cannot safely qualify a generation."""


def _canonical(value: dict) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("witness configuration contains duplicate JSON keys")
        result[key] = value
    return result


def build_identity_sha256(
    *,
    host: str,
    generation_schema: str,
    backup_filename: str,
    credential_bytes: int,
    scope_id: str,
    epoch: int,
) -> str:
    """Return the immutable identity digest registered on the witness host."""
    if (
        not isinstance(host, str)
        or not host
        or not isinstance(generation_schema, str)
        or not generation_schema
        or not isinstance(backup_filename, str)
        or not backup_filename
        or type(credential_bytes) is not int
        or credential_bytes < 1
        or not isinstance(scope_id, str)
        or not _SCOPE_RE.fullmatch(scope_id)
        or type(epoch) is not int
        or not 0 < epoch < 2**63
    ):
        raise OwnerAuthBackupWitnessHold("invalid immutable owner-auth witness identity")
    identity = {
        "schema": IDENTITY_SCHEMA,
        "host": host,
        "generation_schema": generation_schema,
        "backup_filename": backup_filename,
        "credential_bytes": credential_bytes,
        "scope_id": scope_id,
        "epoch": epoch,
        "tpm_anchor": True,
    }
    return hashlib.sha256(_canonical(identity)).hexdigest()


def _validate_root_directory_chain(parent: Path, *, label: str) -> None:
    """Require a root-controlled path from / to the containing directory.

    Sticky world-writable ancestors such as /tmp are acceptable: the sticky
    bit prevents an unprivileged user from replacing a root-owned child.
    Group/world-writable non-sticky directories are never trusted.
    """
    current = Path("/")
    for component in parent.parts[1:]:
        current = current / component
        try:
            info = current.lstat()
        except OSError as exc:
            raise OwnerAuthBackupWitnessHold(
                f"{label} parent directory cannot be inspected safely"
            ) from exc
        writable = bool(info.st_mode & 0o022)
        sticky = bool(info.st_mode & stat.S_ISVTX)
        sticky_public_ancestor = writable and sticky
        if (
            not stat.S_ISDIR(info.st_mode)
            or (writable and not sticky)
            or (
                not sticky_public_ancestor
                and (info.st_uid != 0 or info.st_gid != 0)
            )
        ):
            raise OwnerAuthBackupWitnessHold(
                f"{label} parent directory custody is unsafe"
            )


def _read_root_file(
    path: Path,
    *,
    label: str,
    maximum_bytes: int,
    exact_bytes: int | None = None,
    required_mode: int | None = None,
) -> bytes:
    if not path.is_absolute() or path == Path("/") or path.is_symlink():
        raise OwnerAuthBackupWitnessHold(f"{label} path must be absolute and symlink-free")
    try:
        if path.parent.resolve(strict=True) != path.parent:
            raise OwnerAuthBackupWitnessHold(f"{label} parent path is not canonical")
        _validate_root_directory_chain(path.parent, label=label)
        fd = os.open(
            path,
            os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK,
        )
    except OwnerAuthBackupWitnessHold:
        raise
    except (OSError, RuntimeError) as exc:
        raise OwnerAuthBackupWitnessHold(f"{label} cannot be opened safely") from exc
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_gid != 0
            or info.st_nlink != 1
            or info.st_mode & 0o022
            or (required_mode is not None and stat.S_IMODE(info.st_mode) != required_mode)
            or info.st_size < 1
            or info.st_size > maximum_bytes
            or (exact_bytes is not None and info.st_size != exact_bytes)
        ):
            raise OwnerAuthBackupWitnessHold(f"{label} metadata is unsafe")
        chunks = []
        remaining = maximum_bytes + 1
        while remaining:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) != info.st_size or len(data) > maximum_bytes:
            raise OwnerAuthBackupWitnessHold(f"{label} changed while being read")
        return data
    finally:
        os.close(fd)


@dataclass(frozen=True)
class OwnerAuthBackupWitness:
    """A TPM-anchored remote CAS head for the local backup-generation chain."""

    binding: WitnessBinding
    identity_sha256: str
    scope_id: str
    epoch: int

    def __post_init__(self):
        if (
            getattr(self.binding, "require_tpm_anchor", None) is not True
            or not _SHA_RE.fullmatch(self.identity_sha256)
            or not isinstance(self.scope_id, str)
            or not _SCOPE_RE.fullmatch(self.scope_id)
            or type(self.epoch) is not int
            or not 0 < self.epoch < 2**63
        ):
            raise OwnerAuthBackupWitnessHold(
                "owner-auth backup witness must require a TPM-anchored immutable scope"
            )
        try:
            identity = self.binding.identity()
        except Exception as exc:
            raise OwnerAuthBackupWitnessHold("owner-auth witness binding is invalid") from exc
        if (
            not isinstance(identity, dict)
            or identity.get("checkpoint_id") != self.scope_id
            or identity.get("epoch") != self.epoch
        ):
            raise OwnerAuthBackupWitnessHold("owner-auth witness scope does not match its binding")

    @staticmethod
    def head_for_record(record: dict) -> dict:
        if (
            not isinstance(record, dict)
            or type(record.get("generation")) is not int
            or not 0 < record["generation"] < 2**63
            or not isinstance(record.get("record_sha256"), str)
            or not _SHA_RE.fullmatch(record["record_sha256"])
        ):
            raise OwnerAuthBackupWitnessHold("local backup-generation record is invalid")
        return {
            "sequence": record["generation"],
            "checksum": record["record_sha256"],
        }

    def read_head(self) -> dict | None:
        try:
            return self.binding.read(self.identity_sha256)
        except Exception as exc:
            raise OwnerAuthBackupWitnessHold(
                "independent TPM-anchored witness read failed"
            ) from exc

    def require_head(self, expected: dict | None) -> dict | None:
        observed = self.read_head()
        if observed != expected:
            raise OwnerAuthBackupWitnessHold(
                "local backup-generation head does not match the TPM-anchored witness"
            )
        return observed

    def require_generation(self, record: dict) -> dict | None:
        return self.require_head(self.head_for_record(record))

    def require_local_head(self, records: list[dict]) -> dict | None:
        expected = None if not records else self.head_for_record(records[-1])
        return self.require_head(expected)

    def advance_generation(self, record: dict) -> str:
        proposed = self.head_for_record(record)
        generation = proposed["sequence"]
        previous_digest = record.get("previous_record_sha256")
        if not isinstance(previous_digest, str) or not _SHA_RE.fullmatch(previous_digest):
            raise OwnerAuthBackupWitnessHold(
                "local backup-generation predecessor digest is invalid"
            )
        if generation == 1:
            if previous_digest != ZERO_DIGEST:
                raise OwnerAuthBackupWitnessHold(
                    "first backup generation has an invalid predecessor digest"
                )
            expected = None
        else:
            expected = {
                "sequence": generation - 1,
                "checksum": previous_digest,
            }

        observed = self.read_head()
        if observed == proposed:
            return "already_anchored"
        if observed != expected:
            raise OwnerAuthBackupWitnessHold(
                "witness head does not match the local generation predecessor; refusing advance"
            )

        try:
            self.binding.advance(self.identity_sha256, observed, proposed)
        except Exception as exc:
            # A lost response may follow a successful remote CAS. Resolve only
            # by a fresh signed read; never guess whether the CAS committed.
            try:
                after = self.read_head()
            except OwnerAuthBackupWitnessHold as read_exc:
                raise OwnerAuthBackupWitnessHold(
                    "witness CAS outcome is ambiguous; preserve the local journal and HOLD"
                ) from read_exc
            if after == proposed:
                return "anchored_after_ambiguous_response"
            raise OwnerAuthBackupWitnessHold(
                "witness CAS did not commit the proposed generation"
            ) from exc
        return "anchored"


def load_owner_auth_backup_witness(
    config_path: Path,
    *,
    host: str,
    generation_schema: str,
    backup_filename: str,
    credential_bytes: int,
) -> OwnerAuthBackupWitness:
    """Load a root-only mTLS client config pinned to a TPM-anchored witness."""
    raw = _read_root_file(
        config_path,
        label="owner-auth witness configuration",
        maximum_bytes=8192,
        required_mode=0o600,
    )
    try:
        config = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_unique_pairs,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise OwnerAuthBackupWitnessHold("owner-auth witness configuration is invalid JSON") from exc

    required = {
        "schema",
        "base_url",
        "ca_file",
        "client_cert",
        "client_key",
        "public_key_file",
        "scope_id",
        "epoch",
        "tpm_anchor",
    }
    if not isinstance(config, dict) or set(config) != required:
        raise OwnerAuthBackupWitnessHold("owner-auth witness configuration schema is invalid")
    if (
        config["schema"] != CONFIG_SCHEMA
        or config["tpm_anchor"] is not True
        or not isinstance(config["base_url"], str)
        or not isinstance(config["scope_id"], str)
        or not _SCOPE_RE.fullmatch(config["scope_id"])
        or type(config["epoch"]) is not int
        or not 0 < config["epoch"] < 2**63
    ):
        raise OwnerAuthBackupWitnessHold(
            "owner-auth witness must identify a TPM-anchored registered scope"
        )

    paths = {}
    for key in ("ca_file", "client_cert", "client_key", "public_key_file"):
        value = config[key]
        if not isinstance(value, str) or not value:
            raise OwnerAuthBackupWitnessHold(f"owner-auth witness {key} is invalid")
        paths[key] = Path(value)
        if not paths[key].is_absolute():
            raise OwnerAuthBackupWitnessHold(f"owner-auth witness {key} must be absolute")

    _read_root_file(
        paths["ca_file"], label="witness CA certificate", maximum_bytes=1024 * 1024
    )
    _read_root_file(
        paths["client_cert"], label="witness client certificate", maximum_bytes=1024 * 1024
    )
    _read_root_file(
        paths["client_key"],
        label="witness client private key",
        maximum_bytes=1024 * 1024,
        required_mode=0o600,
    )
    public_key = _read_root_file(
        paths["public_key_file"],
        label="witness pinned public key",
        maximum_bytes=32,
        exact_bytes=32,
    )

    try:
        authority = HTTPSWitnessAuthority(
            config["base_url"],
            ca_file=paths["ca_file"],
            client_cert=paths["client_cert"],
            client_key=paths["client_key"],
        )
        binding = WitnessBinding(
            config["scope_id"],
            config["epoch"],
            public_key,
            authority,
            require_tpm_anchor=True,
        )
        identity_sha256 = build_identity_sha256(
            host=host,
            generation_schema=generation_schema,
            backup_filename=backup_filename,
            credential_bytes=credential_bytes,
            scope_id=config["scope_id"],
            epoch=config["epoch"],
        )
        return OwnerAuthBackupWitness(
            binding=binding,
            identity_sha256=identity_sha256,
            scope_id=config["scope_id"],
            epoch=config["epoch"],
        )
    except OwnerAuthBackupWitnessHold:
        raise
    except Exception as exc:
        raise OwnerAuthBackupWitnessHold(
            "owner-auth TPM-anchored witness client could not be initialized"
        ) from exc
