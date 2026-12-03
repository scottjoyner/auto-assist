"""Validate TPM utility executables before invoking them across privilege boundaries."""
from __future__ import annotations

import os
import shutil
import stat
from pathlib import Path


class TPMToolCustodyError(ValueError):
    """A TPM utility is not held in a trusted executable path."""


def _check_parent_chain(directory: Path, *, euid: int,
                       trusted_owners: set[int], label: str) -> None:
    parent = directory
    while True:
        try:
            parent_stat = parent.lstat()
        except OSError as exc:
            raise TPMToolCustodyError(f"{label} parent directory is unavailable") from exc
        if (not stat.S_ISDIR(parent_stat.st_mode)
                or parent_stat.st_uid not in trusted_owners):
            raise TPMToolCustodyError(
                f"{label} parent directories must be root-owned or caller-owned"
            )
        if parent_stat.st_uid == euid and not parent_stat.st_mode & 0o077:
            break
        if parent_stat.st_mode & 0o022 and not (
            parent_stat.st_uid in trusted_owners
            and parent_stat.st_mode & stat.S_ISVTX
        ):
            raise TPMToolCustodyError(
                f"{label} parent directories must not be group/other writable"
            )
        if parent == parent.parent:
            break
        parent = parent.parent


def resolve_tpm_tool(value: str | Path, *, label: str = "TPM tool") -> str:
    raw = str(value)
    if not raw or "\x00" in raw:
        raise TPMToolCustodyError(f"{label} path is invalid")
    candidate = raw if Path(raw).is_absolute() else shutil.which(raw)
    if not candidate:
        raise TPMToolCustodyError(f"{label} is unavailable")
    path = Path(candidate)
    if not path.is_absolute():
        raise TPMToolCustodyError(f"{label} path must be absolute")
    euid = os.geteuid()
    trusted_owners = {0} if euid == 0 else {0, euid}
    try:
        entry_stat = path.lstat()
        resolved = path.resolve(strict=True)
        if path.parent.resolve(strict=True) != path.parent:
            raise TPMToolCustodyError(
                f"{label} parent path must not contain symlinks"
            )
    except (OSError, RuntimeError) as exc:
        raise TPMToolCustodyError(f"{label} executable is unavailable") from exc

    if stat.S_ISLNK(entry_stat.st_mode):
        if entry_stat.st_uid not in trusted_owners:
            raise TPMToolCustodyError(
                f"{label} symlink must be root-owned or caller-owned"
            )
        _check_parent_chain(
            path.parent, euid=euid, trusted_owners=trusted_owners, label=label
        )
        target = resolved
    else:
        if resolved != path:
            raise TPMToolCustodyError(
                f"{label} parent path must not contain symlinks"
            )
        target = path

    try:
        target_stat = target.lstat()
    except OSError as exc:
        raise TPMToolCustodyError(f"{label} executable target is unavailable") from exc
    if (not stat.S_ISREG(target_stat.st_mode) or not target_stat.st_mode & 0o111
            or not os.access(target, os.X_OK)):
        raise TPMToolCustodyError(f"{label} must resolve to a regular executable file")
    if target_stat.st_uid not in trusted_owners or target_stat.st_mode & 0o022:
        raise TPMToolCustodyError(
            f"{label} target must be root-owned or caller-owned and not group/other writable"
        )
    _check_parent_chain(
        target.parent, euid=euid, trusted_owners=trusted_owners, label=label
    )
    # Preserve the caller-selected executable name. TPM utilities such as
    # tpm2_nvread are symlinks to the shared `tpm2` binary; argv[0] selects
    # the command. Returning the resolved target silently changes the CLI
    # invocation into bare `tpm2` and causes every NV operation to fail.
    return str(path)
