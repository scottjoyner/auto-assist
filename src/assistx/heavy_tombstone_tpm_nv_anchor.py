"""TPM 2.0 NV counter and digest guard for the external tombstone anchor.

The signed SQLite anchor is committed first, then its receipt digest is
irreversibly extended into a TPM SHA-256 NV index, then the TPM sequence counter
is incremented. Readback reconciles interrupted operations and rejects stale or
forked anchor histories. This module never defines, undefines, or clears NV.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Protocol

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from assistx.heavy_task_queue import QueueUnavailable
from assistx.heavy_tombstone_monotonic_anchor import (
    PinnedAnchorKey,
    PinnedWitnessKey,
    SQLiteMonotonicAnchorStore,
    VerifiedAnchorReceipt,
    verify_anchor_receipt,
)

_HANDLE_MIN = 0x01000000
_HANDLE_MAX = 0x01FFFFFF
_COUNTER_SIZE = 8
_SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
_PUBLIC_HEADER = re.compile(r"(?m)^(0x[0-9a-fA-F]{1,8}):[ \t]*$")


class TPMCommandRunner(Protocol):
    def run(self, executable: str, arguments: Sequence[str]) -> bytes: ...


class TPM2ToolsCommandRunner:
    """Subprocess adapter using the device TCTI; never invokes a shell."""

    def __init__(
        self,
        *,
        tcti: str = "device:/dev/tpmrm0",
        timeout_seconds: float = 5.0,
        executable_dir: str | Path | None = None,
    ) -> None:
        if not isinstance(tcti, str) or not tcti.startswith("device:/dev/") or "\x00" in tcti:
            raise ValueError("TPM device TCTI must identify a /dev device")
        if type(timeout_seconds) not in (int, float) or not 0 < timeout_seconds <= 30:
            raise ValueError("invalid TPM command timeout")
        self.tcti = tcti
        self.timeout_seconds = float(timeout_seconds)
        self.executable_dir = Path(executable_dir) if executable_dir is not None else None

    def run(self, executable: str, arguments: Sequence[str]) -> bytes:
        if executable not in {
            "tpm2_nvreadpublic",
            "tpm2_nvread",
            "tpm2_nvincrement",
            "tpm2_nvextend",
            "tpm2_createek",
        }:
            raise ValueError("TPM command is not allowlisted")
        if any(not isinstance(item, str) or "\x00" in item for item in arguments):
            raise ValueError("invalid TPM command argument")
        if executable == "tpm2_createek":
            args = list(arguments)
            if (
                len(args) != 7
                or args[0] != "-G"
                or args[1] not in {"rsa", "ecc"}
                or args[2] != "-R"
                or args[3] != "-u"
                or args[5:] != ["-f", "pem"]
                or not Path(args[4]).is_absolute()
            ):
                raise ValueError("TPM EK identity command arguments are not allowlisted")
            output_path = Path(args[4])
            try:
                parent = output_path.parent.lstat()
            except OSError as exc:
                raise ValueError("TPM EK public output directory unavailable") from exc
            if (
                not stat.S_ISDIR(parent.st_mode)
                or parent.st_uid != os.geteuid()
                or parent.st_mode & 0o077
                or output_path.parent.resolve(strict=True) != output_path.parent
                or output_path.exists()
                or output_path.is_symlink()
            ):
                raise ValueError("TPM EK public output path custody invalid")
        binary = (
            str(self.executable_dir / executable)
            if self.executable_dir is not None
            else shutil.which(executable, path=_SYSTEM_PATH)
        )
        if not binary:
            raise QueueUnavailable(f"required TPM utility unavailable: {executable}")
        env = {
            "PATH": _SYSTEM_PATH,
            "HOME": os.environ.get("HOME", "/nonexistent"),
            "TPM2TOOLS_TCTI": self.tcti,
            "TPM2TOOLS_AUTOFLUSH": "yes",
        }
        try:
            completed = subprocess.run(
                [binary, *arguments],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
                close_fds=True,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise QueueUnavailable(f"TPM command unavailable or timed out: {executable}") from exc
        if completed.returncode != 0:
            # Do not include stderr: TPM tooling may echo sensitive auth context.
            raise QueueUnavailable(f"TPM command failed: {executable} rc={completed.returncode}")
        return completed.stdout


class TPM2ToolsEKIdentityReader:
    """Derive the standard transient EK public key and return its SPKI SHA-256.

    `tpm2_createek` creates only a transient primary object. The command uses
    `-R` and the runner pins TPM2TOOLS_AUTOFLUSH=yes, so the object is flushed
    when the utility exits;
    no persistent handle, NV index, or hierarchy authorization is modified.
    """

    def __init__(self, *, runner: TPMCommandRunner, algorithm: str = "rsa") -> None:
        if algorithm not in {"rsa", "ecc"}:
            raise ValueError("TPM EK algorithm must be rsa or ecc")
        self.runner = runner
        self.algorithm = algorithm

    def read_public_key_sha256(self) -> str:
        with tempfile.TemporaryDirectory(prefix="assistx-tpm-ek-") as directory:
            os.chmod(directory, 0o700)
            output_path = Path(directory) / "ek-public.pem"
            self.runner.run(
                "tpm2_createek",
                ["-G", self.algorithm, "-R", "-u", str(output_path), "-f", "pem"],
            )
            try:
                before = output_path.lstat()
                if (
                    not stat.S_ISREG(before.st_mode)
                    or before.st_uid != os.geteuid()
                    or before.st_nlink != 1
                    or not 1 <= before.st_size <= 8192
                ):
                    raise QueueUnavailable("TPM EK public output file custody invalid")
                fd = os.open(
                    output_path,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                )
            except OSError as exc:
                raise QueueUnavailable("TPM EK public output unavailable") from exc
            try:
                after = os.fstat(fd)
                if (
                    not stat.S_ISREG(after.st_mode)
                    or after.st_dev != before.st_dev
                    or after.st_ino != before.st_ino
                    or after.st_uid != os.geteuid()
                    or after.st_nlink != 1
                    or not 1 <= after.st_size <= 8192
                ):
                    raise QueueUnavailable("TPM EK public output changed during read")
                raw = os.read(fd, 8193)
            finally:
                os.close(fd)
        if len(raw) != before.st_size or len(raw) > 8192:
            raise QueueUnavailable("TPM EK public output size invalid")
        try:
            public_key = serialization.load_pem_public_key(raw)
        except (ValueError, TypeError):
            raise QueueUnavailable("TPM EK public key PEM invalid") from None
        if self.algorithm == "rsa":
            if not isinstance(public_key, rsa.RSAPublicKey) or public_key.key_size != 2048:
                raise QueueUnavailable("TPM RSA EK public key profile mismatch")
        elif not isinstance(public_key, ec.EllipticCurvePublicKey) or public_key.curve.name != "secp256r1":
            raise QueueUnavailable("TPM ECC EK public key profile mismatch")
        der = public_key.public_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        return hashlib.sha256(der).hexdigest()


def _read_nv_public_entry(runner: TPMCommandRunner, nv_index: int) -> tuple[set[str], int, str, int]:
    raw = runner.run("tpm2_nvreadpublic", [])
    try:
        text = raw.decode("utf-8", errors="strict")
    except (AttributeError, UnicodeDecodeError) as exc:
        raise QueueUnavailable("TPM NV public inventory encoding invalid") from exc
    matches = list(_PUBLIC_HEADER.finditer(text))
    selected = None
    for position, match in enumerate(matches):
        if int(match.group(1), 16) != nv_index:
            continue
        end = matches[position + 1].start() if position + 1 < len(matches) else len(text)
        selected = text[match.end() : end]
        break
    if selected is None:
        raise QueueUnavailable("configured TPM NV index is not defined")
    attributes_section = re.search(
        r"(?ms)^\s*attributes:\s*\n(?P<section>(?:^[ \t]+[^\n]*\n?)+)",
        selected,
    )
    hash_section = re.search(
        r"(?ms)^\s*hash algorithm:\s*\n(?P<section>(?:^[ \t]+[^\n]*\n?)+)",
        selected,
    )
    size_match = re.search(r"(?m)^\s*size:\s*(\d+)\s*$", selected)
    attributes_friendly = (
        re.search(r"(?m)^\s*friendly:\s*([^\n]+)\s*$", attributes_section.group("section"))
        if attributes_section
        else None
    )
    hash_friendly = (
        re.search(r"(?m)^\s*friendly:\s*([^\n]+)\s*$", hash_section.group("section")) if hash_section else None
    )
    hash_value = (
        re.search(r"(?m)^\s*value:\s*(0x[0-9a-fA-F]+|[0-9]+)\s*$", hash_section.group("section"))
        if hash_section
        else None
    )
    if size_match is None or attributes_friendly is None or hash_friendly is None or hash_value is None:
        raise QueueUnavailable("TPM NV index public definition invalid")
    attributes = {part.strip().lower() for part in attributes_friendly.group(1).split("|")}
    try:
        hash_algorithm_id = int(hash_value.group(1), 0)
    except ValueError:
        raise QueueUnavailable("TPM NV index hash algorithm identifier invalid") from None
    return attributes, int(size_match.group(1)), hash_friendly.group(1).strip().lower(), hash_algorithm_id


def _require_nv_public(
    runner: TPMCommandRunner,
    nv_index: int,
    *,
    size: int,
    type_aliases: set[str],
    require_sha256: bool = False,
) -> None:
    attributes, actual_size, hash_algorithm, hash_algorithm_id = _read_nv_public_entry(runner, nv_index)
    nv_types = {item for item in attributes if item.startswith("nt=")}
    alternate_authorizers = {"authread", "authwrite", "policyread", "policywrite", "ppread", "ppwrite"}
    if (
        actual_size != size
        or not {"ownerread", "ownerwrite"}.issubset(attributes)
        or bool(alternate_authorizers.intersection(attributes))
        or len(nv_types) != 1
        or not nv_types.issubset(type_aliases)
        or (require_sha256 and (hash_algorithm not in {"sha256", "0xb"} or hash_algorithm_id != 0xB))
    ):
        raise QueueUnavailable("TPM NV index public definition does not match pinned type/size/authority")


def validate_owner_auth_file(path: str | Path) -> Path:
    """Validate owner-only authorization-file custody without reading its secret."""
    value = Path(path)
    if not value.is_absolute():
        raise ValueError("absolute TPM owner-auth file path required")
    try:
        parent = value.parent.lstat()
        info = value.lstat()
    except OSError as exc:
        raise QueueUnavailable("TPM owner-auth file unavailable") from exc
    if (
        not stat.S_ISDIR(parent.st_mode)
        or parent.st_uid != os.geteuid()
        or parent.st_mode & 0o077
        or value.parent.resolve(strict=True) != value.parent
        or not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or info.st_nlink != 1
        or not 1 <= info.st_size <= 4096
    ):
        raise QueueUnavailable("TPM owner-auth file custody invalid")
    return value


class TPMNVMonotonicCounter:
    """Read/increment a pre-provisioned 8-byte TPM NV counter.

    The index must have exactly ownerread|ownerwrite|nt=counter attributes.
    Owner authorization is read from a private file via tpm2-tools' file:
    authorization syntax, so the secret itself is never placed in argv.
    """

    def __init__(
        self,
        *,
        nv_index: int,
        owner_auth_file: str | Path,
        runner: TPMCommandRunner | None = None,
    ) -> None:
        if type(nv_index) is not int or not _HANDLE_MIN <= nv_index <= _HANDLE_MAX:
            raise ValueError("TPM NV index must be an owner NV handle")
        self.nv_index = nv_index
        self.owner_auth_file = Path(owner_auth_file)
        self.runner = runner or TPM2ToolsCommandRunner()
        validate_owner_auth_file(self.owner_auth_file)

    def _auth_argument(self) -> str:
        return f"file:{validate_owner_auth_file(self.owner_auth_file)}"

    def _verify_public_index(self) -> None:
        _require_nv_public(
            self.runner,
            self.nv_index,
            size=_COUNTER_SIZE,
            type_aliases={"nt=counter", "nt=1", "nt=0x1"},
            require_sha256=True,
        )

    def read(self) -> int:
        self._verify_public_index()
        with tempfile.TemporaryDirectory(prefix="assistx-tpm-nv-") as directory:
            output = Path(directory) / "counter.bin"
            self.runner.run(
                "tpm2_nvread",
                [
                    "--hierarchy",
                    "o",
                    "--auth",
                    self._auth_argument(),
                    "--size",
                    str(_COUNTER_SIZE),
                    "--output",
                    str(output),
                    f"0x{self.nv_index:08x}",
                ],
            )
            try:
                raw = output.read_bytes()
            except OSError as exc:
                raise QueueUnavailable("TPM NV counter readback unavailable") from exc
        if len(raw) != _COUNTER_SIZE:
            raise QueueUnavailable("TPM NV counter returned a noncanonical width")
        return int.from_bytes(raw, "big", signed=False)

    def increment(self) -> None:
        self._verify_public_index()
        self.runner.run(
            "tpm2_nvincrement",
            [
                "--hierarchy",
                "o",
                "--auth",
                self._auth_argument(),
                f"0x{self.nv_index:08x}",
            ],
        )


class TPMNVExtendAccumulator:
    """TPM SHA-256 NV-extend index binding the high-water to exact anchor digests."""

    def __init__(
        self,
        *,
        nv_index: int,
        owner_auth_file: str | Path,
        runner: TPMCommandRunner | None = None,
    ) -> None:
        if type(nv_index) is not int or not _HANDLE_MIN <= nv_index <= _HANDLE_MAX:
            raise ValueError("TPM NV index must be an owner NV handle")
        self.nv_index = nv_index
        self.owner_auth_file = Path(owner_auth_file)
        self.runner = runner or TPM2ToolsCommandRunner()
        validate_owner_auth_file(self.owner_auth_file)

    def _auth_argument(self) -> str:
        return f"file:{validate_owner_auth_file(self.owner_auth_file)}"

    def _verify_public_index(self) -> None:
        _require_nv_public(
            self.runner,
            self.nv_index,
            size=32,
            type_aliases={"nt=extend", "nt=4", "nt=0x4"},
            require_sha256=True,
        )

    def read(self) -> bytes:
        self._verify_public_index()
        with tempfile.TemporaryDirectory(prefix="assistx-tpm-extend-") as directory:
            output = Path(directory) / "accumulator.bin"
            self.runner.run(
                "tpm2_nvread",
                [
                    "--hierarchy",
                    "o",
                    "--auth",
                    self._auth_argument(),
                    "--size",
                    "32",
                    "--output",
                    str(output),
                    f"0x{self.nv_index:08x}",
                ],
            )
            try:
                raw = output.read_bytes()
            except OSError as exc:
                raise QueueUnavailable("TPM NV extend readback unavailable") from exc
        if len(raw) != 32:
            raise QueueUnavailable("TPM NV extend returned a noncanonical width")
        return raw

    def extend(self, data: bytes) -> None:
        if type(data) is not bytes or len(data) != 32:
            raise ValueError("TPM SHA-256 NV extend input must be exactly 32 bytes")
        self._verify_public_index()
        with tempfile.TemporaryDirectory(prefix="assistx-tpm-extend-") as directory:
            input_path = Path(directory) / "extend-input.bin"
            input_path.write_bytes(data)
            input_path.chmod(0o600)
            self.runner.run(
                "tpm2_nvextend",
                [
                    "--hierarchy",
                    "o",
                    "--auth",
                    self._auth_argument(),
                    "--input",
                    str(input_path),
                    f"0x{self.nv_index:08x}",
                ],
            )


class TPMGuardedMonotonicAnchor:
    """Wrap a durable signed anchor and bind its head to a TPM NV high-water.

    A successful CAS is acknowledged only after both TPM indices match the
    durable signed anchor history. The extend index binds the exact receipt
    digest sequence; the numeric counter binds its length. A separately pinned,
    nonzero genesis extend value prevents an empty replacement TPM from silently
    enrolling itself by replaying the local signed history.
    """

    def __init__(
        self,
        backend: SQLiteMonotonicAnchorStore,
        *,
        counter: TPMNVMonotonicCounter,
        digest_accumulator: TPMNVExtendAccumulator,
        genesis_extend_value: bytes,
        authorize_tpm_advance: Callable[[], bool],
        max_recovery_gap: int = 4096,
    ) -> None:
        if not isinstance(backend, SQLiteMonotonicAnchorStore):
            raise ValueError("TPM guard requires a local SQLite monotonic anchor backend")
        if type(max_recovery_gap) is not int or not 1 <= max_recovery_gap <= 4096:
            raise ValueError("invalid TPM anchor recovery bound")
        if (
            type(genesis_extend_value) is not bytes
            or len(genesis_extend_value) != 32
            or genesis_extend_value == bytes(32)
        ):
            raise ValueError("TPM anchor requires a nonzero pinned 32-byte genesis extend value")
        if not callable(authorize_tpm_advance):
            raise ValueError("explicit TPM advancement authorization callback required")
        counter_index = getattr(counter, "nv_index", None)
        extend_index = getattr(digest_accumulator, "nv_index", None)
        if counter_index is not None and extend_index is not None and counter_index == extend_index:
            raise ValueError("TPM counter and digest accumulator require distinct NV indices")
        counter_tcti = getattr(getattr(counter, "runner", None), "tcti", None)
        extend_tcti = getattr(getattr(digest_accumulator, "runner", None), "tcti", None)
        if counter_tcti is not None and extend_tcti is not None and counter_tcti != extend_tcti:
            raise ValueError("TPM counter and digest accumulator must use the same TPM TCTI")
        self.backend = backend
        self.counter = counter
        self.digest_accumulator = digest_accumulator
        self.genesis_extend_value = genesis_extend_value
        self.authorize_tpm_advance = authorize_tpm_advance
        self.max_recovery_gap = max_recovery_gap
        self.anchor_id = backend.anchor_id
        self.pinned_anchor_key: PinnedAnchorKey = backend.pinned_anchor_key
        self.pinned_witness_key: PinnedWitnessKey = backend.pinned_witness_key
        self._thread_lock = threading.RLock()
        self._lock_path = backend.path.parent / f".{backend.path.name}.tpm-nv.lock"

    def _exclusive_lock(self):
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self._lock_path, flags, 0o600)
        except OSError as exc:
            raise QueueUnavailable("TPM anchor serialization lock unavailable") from exc
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
                or info.st_nlink != 1
            ):
                raise QueueUnavailable("TPM anchor serialization lock custody invalid")
            fcntl.flock(fd, fcntl.LOCK_EX)
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _release_lock(self, fd: int) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _require_tpm_advance_authorized(self) -> None:
        try:
            allowed = self.authorize_tpm_advance()
        except Exception:
            allowed = False
        if allowed is not True:
            raise QueueUnavailable("TPM persistent advancement requires explicit operator authorization")

    def _verify_head(self) -> VerifiedAnchorReceipt:
        raw = self.backend.read_latest()
        if raw is None:
            raise QueueUnavailable("TPM guarded anchor is not initialized")
        return verify_anchor_receipt(
            raw,
            pinned_anchor_key=self.pinned_anchor_key,
            pinned_witness_key=self.pinned_witness_key,
            expected_anchor_id=self.anchor_id,
        )

    def _read_verified_history(self) -> tuple[tuple[VerifiedAnchorReceipt, ...], tuple[bytes, ...]]:
        raw_records = self.backend.read_all_history()
        if not raw_records:
            raise QueueUnavailable("TPM guarded anchor history is empty")
        records = tuple(
            verify_anchor_receipt(
                raw,
                pinned_anchor_key=self.pinned_anchor_key,
                pinned_witness_key=self.pinned_witness_key,
                expected_anchor_id=self.anchor_id,
            )
            for raw in raw_records
        )
        if any(record.sequence != index for index, record in enumerate(records)):
            raise QueueUnavailable("TPM guarded anchor sequence inventory invalid")
        # The nonzero genesis digest is pinned outside the rollbackable SQLite
        # database. A newly provisioned/replaced TPM starts at zero and cannot
        # silently catch up without the one-time enrollment nonce.
        states = [self.genesis_extend_value]
        for record in records[1:]:
            states.append(hashlib.sha256(states[-1] + bytes.fromhex(record.digest_sha256)).digest())
        return records, tuple(states)

    @staticmethod
    def _advance_counter_once(counter: TPMNVMonotonicCounter, expected_value: int) -> None:
        try:
            counter.increment()
        except Exception as increment_error:
            try:
                observed = counter.read()
            except Exception as read_error:
                raise QueueUnavailable("TPM counter increment outcome is ambiguous; hard hold") from read_error
            if observed != expected_value:
                raise QueueUnavailable("TPM counter increment did not reach expected high-water") from increment_error
        else:
            observed = counter.read()
            if observed != expected_value:
                raise QueueUnavailable("TPM counter increment readback mismatch")

    @staticmethod
    def _advance_extend_once(
        accumulator: TPMNVExtendAccumulator,
        input_digest: bytes,
        expected_state: bytes,
    ) -> None:
        try:
            accumulator.extend(input_digest)
        except Exception as extend_error:
            try:
                observed = accumulator.read()
            except Exception as read_error:
                raise QueueUnavailable("TPM digest-extend outcome is ambiguous; hard hold") from read_error
            if not hmac.compare_digest(observed, expected_state):
                raise QueueUnavailable("TPM digest-extend did not reach expected chain state") from extend_error
        else:
            observed = accumulator.read()
            if not hmac.compare_digest(observed, expected_state):
                raise QueueUnavailable("TPM digest-extend readback mismatch")

    def _reconcile_locked(self) -> VerifiedAnchorReceipt:
        for _ in range(self.max_recovery_gap + 2):
            records, expected_states = self._read_verified_history()
            head = records[-1]
            counter_value = self.counter.read()
            extend_value = self.digest_accumulator.read()
            confirmed_records, confirmed_states = self._read_verified_history()
            if confirmed_records[-1].digest_sha256 != head.digest_sha256:
                continue
            if confirmed_states != expected_states:
                raise QueueUnavailable("TPM anchor history changed during high-water read")
            matches = [
                sequence for sequence, state in enumerate(expected_states) if hmac.compare_digest(extend_value, state)
            ]
            if len(matches) != 1:
                raise QueueUnavailable(
                    "TPM digest accumulator does not match signed anchor history; rollback or fork detected"
                )
            extended_sequence = matches[0]
            if counter_value > extended_sequence:
                raise QueueUnavailable("TPM counter is ahead of digest accumulator; hard hold")
            if extended_sequence > head.sequence:
                raise QueueUnavailable("TPM digest accumulator is ahead of signed anchor; rollback detected")
            if head.sequence - extended_sequence > self.max_recovery_gap:
                raise QueueUnavailable("signed anchor is too far ahead of TPM recovery state")
            if extended_sequence - counter_value > 1:
                raise QueueUnavailable("TPM counter and digest accumulator have an impossible gap")

            # Complete an interrupted prior commit: extend landed, counter did not.
            if counter_value < extended_sequence:
                self._require_tpm_advance_authorized()
                self._advance_counter_once(self.counter, extended_sequence)
                counter_value = extended_sequence

            # Commit each remaining signed receipt into the irreversible TPM
            # digest chain first, then advance the numeric counter. This ordering
            # makes a crash recoverable from the extend state without losing the
            # digest that the counter is meant to attest.
            for sequence in range(extended_sequence + 1, head.sequence + 1):
                self._require_tpm_advance_authorized()
                self._advance_extend_once(
                    self.digest_accumulator,
                    bytes.fromhex(records[sequence].digest_sha256),
                    expected_states[sequence],
                )
                self._require_tpm_advance_authorized()
                self._advance_counter_once(self.counter, sequence)

            final_counter = self.counter.read()
            final_extend = self.digest_accumulator.read()
            final_head = self._verify_head()
            if final_head.digest_sha256 != head.digest_sha256:
                continue
            if final_counter == head.sequence and hmac.compare_digest(final_extend, expected_states[-1]):
                return head
            raise QueueUnavailable("TPM counter/digest high-water readback mismatch")
        raise QueueUnavailable("TPM monotonic anchor kept advancing during reconciliation")

    def read_latest(self) -> bytes:
        with self._thread_lock:
            fd = self._exclusive_lock()
            try:
                return self._reconcile_locked().raw
            finally:
                self._release_lock(fd)

    def read_history_after(self, *, expected_sequence: int, expected_witness_receipt_sha256: str) -> tuple[bytes, ...]:
        with self._thread_lock:
            fd = self._exclusive_lock()
            try:
                self._reconcile_locked()
                return self.backend.read_history_after(
                    expected_sequence=expected_sequence,
                    expected_witness_receipt_sha256=expected_witness_receipt_sha256,
                )
            finally:
                self._release_lock(fd)

    def compare_and_swap(self, *, expected_sequence: int, expected_anchor_sha256: str, witness_receipt: bytes) -> bytes:
        with self._thread_lock:
            fd = self._exclusive_lock()
            try:
                self._reconcile_locked()
                # Refuse before the durable SQLite CAS too: otherwise the anchor
                # head could advance while the TPM remains unchanged.
                self._require_tpm_advance_authorized()
                raw = self.backend.compare_and_swap(
                    expected_sequence=expected_sequence,
                    expected_anchor_sha256=expected_anchor_sha256,
                    witness_receipt=witness_receipt,
                )
                verified = verify_anchor_receipt(
                    raw,
                    pinned_anchor_key=self.pinned_anchor_key,
                    pinned_witness_key=self.pinned_witness_key,
                    expected_anchor_id=self.anchor_id,
                )
                reconciled = self._reconcile_locked()
                if reconciled.sequence < verified.sequence or reconciled.digest_sha256 != verified.digest_sha256:
                    raise QueueUnavailable("TPM-guarded anchor head changed during publication")
                return raw
            finally:
                self._release_lock(fd)
