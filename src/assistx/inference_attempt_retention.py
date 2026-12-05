"""Explicit pruning of a dedicated inference recovery cache, never a backup.

Only generations strictly below the authenticated live generation minus the
retention window are eligible. This does not authorize deletion from a shared
or independently retained archive. Exclusive trusted directory custody is
required; no automatic pruning or activation is performed.
"""
from __future__ import annotations

import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass

from .inference_attempt_ledger import AttemptDenied
from .inference_attempt_recovery import RecoverableWitnessedAttemptLedger, _private_directory, _read, _validate
from .inference_attempt_witness import state_root

_NAME = re.compile(r"(0|[1-9][0-9]{0,18})-([0-9a-f]{64})\.sqlite\Z")
MAX_SCAN = 4096
MAX_DELETE = 64


@dataclass(frozen=True)
class RetentionReport:
    generation: int
    eligible: tuple[str, ...]
    deleted: tuple[str, ...]
    dry_run: bool


def prune_capsules(ledger: RecoverableWitnessedAttemptLedger, *,
                   keep_previous: int = 2, max_delete: int = 16,
                   dry_run: bool = True) -> RetentionReport:
    """Keep current and newer capsules plus a previous-generation window.

    Requires a matching local database and valid current recovery capsule.
    Never changes the ledger or witness. Explicit apply may partially remove
    *eligible old cache entries* on I/O failure; retry with a fresh dry run.
    """
    if (not isinstance(ledger, RecoverableWitnessedAttemptLedger)
            or type(keep_previous) is not int or not 1 <= keep_previous <= 100
            or type(max_delete) is not int or not 1 <= max_delete <= MAX_DELETE
            or type(dry_run) is not bool):
        raise AttemptDenied("retention_arguments_invalid")
    try:
        # Hold the same SQLite writer lock as reserve/consume; no mutation or CAS.
        with closing(ledger._connect()) as conn, _private_directory(ledger._capsules) as fd:
            before = ledger._fresh_statement()
            if state_root(conn) != before.root:
                raise AttemptDenied("retention_live_state_mismatch")
            current = ledger._name(before.generation, before.root)
            _validate(_read(fd, current), ledger.authority_id, before.root)
            cutoff = before.generation - keep_previous
            candidates = []
            with os.scandir(fd) as entries:
                for i, entry in enumerate(entries):
                    if i >= MAX_SCAN:
                        raise AttemptDenied("retention_scan_limit")
                    match = _NAME.fullmatch(entry.name)
                    if match and int(match[1]) < cutoff:
                        candidates.append((int(match[1]), entry.name, match[2]))
            candidates.sort()
            planned = []
            for _, name, root in candidates[:max_delete]:
                # Verify authority and full logical root; never remove arbitrary
                # files, foreign-authority capsules or malformed old entries.
                _validate(_read(fd, name), ledger.authority_id, root)
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                planned.append((name, info.st_dev, info.st_ino, root))
            after = ledger._fresh_statement()
            if (before.generation, before.root) != (after.generation, after.root):
                raise AttemptDenied("retention_witness_changed")
            eligible = tuple(name for name, *_ in planned)
            deleted = []
            if not dry_run:
                try:
                    for name, dev, ino, root in planned:
                        _validate(_read(fd, name), ledger.authority_id, root)
                        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        if (info.st_dev, info.st_ino) != (dev, ino):
                            raise AttemptDenied("retention_candidate_changed")
                        os.unlink(name, dir_fd=fd)
                        deleted.append(name)
                finally:
                    os.fsync(fd)
            return RetentionReport(before.generation, eligible, tuple(deleted), dry_run)
    except AttemptDenied:
        raise
    except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
        raise AttemptDenied("retention_unavailable") from exc
    except Exception:
        raise AttemptDenied("retention_authority_unavailable") from None
