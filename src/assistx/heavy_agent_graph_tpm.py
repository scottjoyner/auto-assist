"""Narrow TPM 2.0 NV-Extend adapter for a separately provisioned witness anchor.

This module deliberately does not provision or undefine NV indexes. The
operator must provision an SHA-256 NV Extend index and protect its
authorization/deletion policy independently.
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .tpm_tool_custody import TPMToolCustodyError, resolve_tpm_tool


class TPMGuardError(RuntimeError):
    """The configured TPM guard could not be safely used."""


class TPMAdvanceAmbiguous(TPMGuardError):
    """An NV Extend may have committed; callers must read and reconcile."""


class TPM2NVExtendGuard:
    """Read and extend one pre-provisioned SHA-256 TPM NV Extend index."""

    def __init__(self, index: int, *, auth_file: str | Path,
                 device: str = "/dev/tpmrm0", tcti: str | None = None,
                 read_tool: str | Path | None = None,
                 extend_tool: str | Path | None = None,
                 timeout_seconds: float = 5.0):
        if type(index) is not int or not 0x01500000 <= index <= 0x015FFFFF:
            raise ValueError("TPM NV index must use the dedicated application range")
        if tcti is None:
            if device not in ("/dev/tpm0", "/dev/tpmrm0"):
                raise ValueError("TPM device must be /dev/tpm0 or /dev/tpmrm0")
            tcti = f"device:{device}"
        elif (not isinstance(tcti,str) or not 1 <= len(tcti) <= 512
                or any(char in tcti for char in "\x00\r\n")):
            raise ValueError("invalid TPM TCTI")
        if (type(timeout_seconds) not in (int, float)
                or not 0 < timeout_seconds <= 30):
            raise ValueError("TPM command timeout must be between 0 and 30 seconds")
        self.index = index
        self.device = device
        self.timeout_seconds = float(timeout_seconds)
        self.auth_file = self._validate_auth_file(auth_file)
        self.read_tool = self._resolve_tool(read_tool, "tpm2_nvread")
        self.extend_tool = self._resolve_tool(extend_tool, "tpm2_nvextend")
        self.tcti = tcti
        self.handle = f"0x{index:08x}"

    @staticmethod
    def _resolve_tool(value, name):
        candidate = name if value is None else value
        try:
            return resolve_tpm_tool(candidate, label=name)
        except TPMToolCustodyError as exc:
            raise TPMGuardError(f"TPM tool custody rejected: {name}") from exc

    @staticmethod
    def _validate_auth_file(value):
        path = Path(value)
        if not path.is_absolute() or path.is_symlink():
            raise ValueError("TPM NV authorization path must be absolute and not a symlink")
        try:
            parent = path.parent.lstat()
            file_stat = path.lstat()
        except OSError as exc:
            raise ValueError("TPM NV authorization file unavailable") from exc
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid()
                or parent.st_mode & 0o077 or path.parent.resolve(strict=True) != path.parent
                or not stat.S_ISREG(file_stat.st_mode)
                or file_stat.st_uid != os.geteuid() or file_stat.st_mode & 0o077
                or file_stat.st_nlink != 1 or not 1 <= file_stat.st_size <= 64):
            raise ValueError("TPM NV authorization file or directory is not private")
        return path

    def _run(self, argv, *, input_data=None):
        env = {"PATH": os.defpath, "LANG": "C", "LC_ALL": "C"}
        try:
            result = subprocess.run(
                argv, input=input_data, capture_output=True,
                timeout=self.timeout_seconds,
                check=False, close_fds=True, env=env,
            )
        except subprocess.TimeoutExpired as exc:
            raise TPMAdvanceAmbiguous("TPM command timed out; NV state must be reread") from exc
        except OSError as exc:
            raise TPMGuardError("TPM command could not be executed") from exc
        if result.returncode != 0:
            raise TPMAdvanceAmbiguous("TPM command failed; NV state must be reread")
        return result.stdout

    def read_digest(self) -> bytes:
        """Read exactly one SHA-256 digest from the configured NV Extend index."""
        argv = [
            self.read_tool, "-T", self.tcti, "-P", f"file:{self.auth_file}",
            "-s", "32", self.handle,
        ]
        raw = self._run(argv)
        if len(raw) != 32:
            raise TPMGuardError("TPM NV Extend index did not return exactly 32 bytes")
        return raw

    def extend_digest(self, event_digest: bytes) -> bytes:
        """Extend one 32-byte event digest and verify the resulting TPM value.

        A command error is never blindly retried. The TPM is reread so a caller
        can distinguish a committed extension from an unresolved operation.
        """
        if not isinstance(event_digest, bytes) or len(event_digest) != 32:
            raise ValueError("TPM NV Extend event must be exactly 32 bytes")
        before = self.read_digest()
        expected = hashlib.sha256(before + event_digest).digest()
        argv = [
            self.extend_tool, "-T", self.tcti, "-P", f"file:{self.auth_file}",
            "-i-", self.handle,
        ]
        command_error = None
        try:
            self._run(argv, input_data=event_digest)
        except TPMGuardError as exc:
            command_error = exc
        try:
            after = self.read_digest()
        except TPMGuardError as exc:
            raise TPMAdvanceAmbiguous(
                "TPM NV Extend outcome is unknown; preserve journal and hold"
            ) from exc
        if after == expected:
            return after
        if command_error is not None or after != before:
            raise TPMAdvanceAmbiguous(
                "TPM NV Extend outcome does not match the expected digest"
            ) from command_error
        raise TPMAdvanceAmbiguous(
            "TPM NV Extend did not advance; do not retry without journal reconciliation"
        )


class TPMEventJournal:
    """Crash-recoverable append-only event chain anchored in one TPM NV Extend.

    The TPM index is the external monotonic anchor. SQLite stores the complete
    replayable event history and a one-event pending slot. A pending event is
    committed to SQLite before touching the TPM; recovery compares the TPM
    digest with the pending event's previous/next digest and never guesses.
    """

    MAX_EVENT_BYTES = 16 * 1024

    def __init__(self, database_path: str | Path, guard: TPM2NVExtendGuard):
        from threading import RLock

        self.path = Path(database_path)
        self.lock_path = Path(str(self.path) + ".lock")
        self.guard = guard
        self._thread_lock = RLock()
        self._check_paths()
        self._check_schema()

    @classmethod
    def provision(cls, database_path: str | Path, guard: TPM2NVExtendGuard):
        path = Path(database_path)
        if not path.is_absolute() or path.is_symlink():
            raise ValueError("TPM event journal path must be absolute and not a symlink")
        try:
            parent = path.parent.lstat()
        except OSError as exc:
            raise ValueError("TPM event journal parent unavailable") from exc
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid()
                or parent.st_mode & 0o077 or path.parent.resolve(strict=True) != path.parent
                or path.exists() or path.is_symlink()
                or Path(str(path) + ".lock").exists()
                or Path(str(path) + ".lock").is_symlink()):
            raise ValueError("TPM event journal requires a private directory and new paths")
        genesis = guard.read_digest()
        if not isinstance(genesis, bytes) or len(genesis) != 32:
            raise TPMGuardError("TPM genesis digest unavailable")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        lock_path = Path(str(path) + ".lock")
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.close(lock_fd)
        db = sqlite3.connect(path)
        try:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""CREATE TABLE journal_meta (
                id INTEGER PRIMARY KEY CHECK(id=1),
                genesis_digest TEXT NOT NULL,
                anchor_digest TEXT NOT NULL,
                event_sequence INTEGER NOT NULL
            )""")
            db.execute("""CREATE TABLE journal_events (
                sequence INTEGER PRIMARY KEY,
                event BLOB NOT NULL,
                event_digest TEXT NOT NULL,
                previous_digest TEXT NOT NULL,
                next_digest TEXT NOT NULL
            )""")
            db.execute("""CREATE TRIGGER journal_events_no_update
                BEFORE UPDATE ON journal_events
                BEGIN SELECT RAISE(ABORT,'immutable TPM journal event'); END""")
            db.execute("""CREATE TRIGGER journal_events_no_delete
                BEFORE DELETE ON journal_events
                BEGIN SELECT RAISE(ABORT,'immutable TPM journal event'); END""")
            db.execute("INSERT INTO journal_meta VALUES(1,?,?,0)",
                       (genesis.hex(), genesis.hex()))
            db.commit()
        finally:
            db.close()
        for target in (path, lock_path):
            fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
        return cls(path, guard)

    def _check_paths(self):
        try:
            parent = self.path.parent.lstat()
            db_stat = self.path.lstat()
            lock_stat = self.lock_path.lstat()
        except OSError as exc:
            raise TPMGuardError("TPM event journal files unavailable") from exc
        if (not stat.S_ISDIR(parent.st_mode) or parent.st_uid != os.geteuid()
                or parent.st_mode & 0o077 or self.path.parent.resolve(strict=True) != self.path.parent
                or not stat.S_ISREG(db_stat.st_mode) or db_stat.st_uid != os.geteuid()
                or db_stat.st_mode & 0o077 or db_stat.st_nlink != 1
                or not stat.S_ISREG(lock_stat.st_mode) or lock_stat.st_uid != os.geteuid()
                or lock_stat.st_mode & 0o077 or lock_stat.st_nlink != 1):
            raise TPMGuardError("unsafe TPM event journal custody")

    def _connect(self):
        self._check_paths()
        from urllib.parse import quote

        for suffix in ("-journal", "-wal", "-shm"):
            sidecar = Path(str(self.path) + suffix)
            try:
                side = sidecar.lstat()
            except FileNotFoundError:
                continue
            if (not stat.S_ISREG(side.st_mode) or side.st_uid!=os.geteuid()
                    or side.st_mode&0o077 or side.st_nlink!=1):
                raise TPMGuardError("unsafe TPM event journal sidecar")
        db = sqlite3.connect(
            "file:" + quote(str(self.path), safe="/") + "?mode=rw",
            uri=True, timeout=10, isolation_level=None,
        )
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA busy_timeout=10000")
        if (db.execute("PRAGMA synchronous").fetchone() != (2,)
                or db.execute("PRAGMA journal_mode").fetchone() != ("delete",)):
            db.close()
            raise TPMGuardError("TPM event journal durability mode unavailable")
        return db

    def _check_schema(self):
        db = self._connect()
        try:
            meta = db.execute("PRAGMA table_info(journal_meta)").fetchall()
            events = db.execute("PRAGMA table_info(journal_events)").fetchall()
            triggers = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'")}
            if ([row[1] for row in meta] != [
                    "id", "genesis_digest", "anchor_digest", "event_sequence"]
                    or [row[5] for row in meta] != [1, 0, 0, 0]
                    or [row[1] for row in events] != [
                        "sequence", "event", "event_digest", "previous_digest", "next_digest"]
                    or [row[5] for row in events] != [1, 0, 0, 0, 0]
                    or not {"journal_events_no_update", "journal_events_no_delete"} <= triggers
                    or db.execute("PRAGMA integrity_check").fetchone() != ("ok",)):
                raise TPMGuardError("TPM event journal schema or integrity rejected")
        finally:
            db.close()

    def _file_lock(self):
        import fcntl
        from contextlib import contextmanager

        @contextmanager
        def held():
            fd = os.open(self.lock_path, os.O_RDWR | os.O_NOFOLLOW |
                os.O_CLOEXEC | os.O_NONBLOCK)
            try:
                st = os.fstat(fd)
                if (not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid()
                        or st.st_mode & 0o077 or st.st_nlink != 1):
                    raise TPMGuardError("unsafe TPM event journal lock")
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)
        return held()

    @staticmethod
    def _digest(value, label):
        if (not isinstance(value, str) or len(value) != 64
                or any(char not in "0123456789abcdef" for char in value)):
            raise TPMGuardError(f"invalid TPM journal {label}")
        return bytes.fromhex(value)

    def _history(self, db):
        row = db.execute("""SELECT genesis_digest,anchor_digest,event_sequence
            FROM journal_meta WHERE id=1""").fetchone()
        if (row is None or type(row[2]) is not int or row[2] < 0):
            raise TPMGuardError("TPM journal metadata missing or invalid")
        genesis = self._digest(row[0], "genesis digest")
        anchor = self._digest(row[1], "anchor digest")
        sequence = row[2]
        rows = db.execute("""SELECT sequence,event,event_digest,previous_digest,next_digest
            FROM journal_events ORDER BY sequence""").fetchall()
        if len(rows) not in (sequence, sequence + 1):
            raise TPMGuardError("TPM journal event count diverges from its anchor")
        previous = genesis
        pending = None
        for expected_sequence, item in enumerate(rows, start=1):
            seq, event, event_digest_hex, previous_hex, next_hex = item
            event_digest = hashlib.sha256(event).digest()
            if (seq != expected_sequence
                    or self._digest(event_digest_hex, "event digest") != event_digest
                    or self._digest(previous_hex, "previous digest") != previous):
                raise TPMGuardError("TPM journal event history integrity failure")
            next_digest = hashlib.sha256(previous + event_digest).digest()
            if self._digest(next_hex, "next digest") != next_digest:
                raise TPMGuardError("TPM journal event chain integrity failure")
            if seq <= sequence:
                previous = next_digest
            else:
                pending = (seq, event, event_digest, previous, next_digest)
        if previous != anchor:
            raise TPMGuardError("TPM journal committed history does not match anchor")
        if pending is not None and pending[0] != sequence + 1:
            raise TPMGuardError("TPM journal pending sequence is not contiguous")
        return genesis, anchor, sequence, pending

    def _recover_locked(self, db):
        _, anchor, sequence, pending = self._history(db)
        observed = self.guard.read_digest()
        if not isinstance(observed, bytes) or len(observed) != 32:
            raise TPMGuardError("TPM anchor read returned invalid digest")
        if pending is None:
            if observed != anchor:
                raise TPMGuardError("TPM anchor is ahead of or divergent from journal; rollback hold")
            return False
        seq, _event, event_digest, previous, next_digest = pending
        if observed == previous:
            observed = self.guard.extend_digest(event_digest)
        elif observed != next_digest:
            raise TPMGuardError("TPM anchor matches neither side of pending journal event")
        if observed != next_digest:
            raise TPMAdvanceAmbiguous("TPM pending event did not reach its expected digest")
        db.execute("BEGIN IMMEDIATE")
        try:
            db.execute("""UPDATE journal_meta SET anchor_digest=?,event_sequence=?
                WHERE id=1 AND anchor_digest=? AND event_sequence=?""",
                (next_digest.hex(), seq, previous.hex(), sequence))
            if db.execute("SELECT changes()").fetchone() != (1,):
                raise TPMGuardError("TPM journal recovery lost its metadata compare-and-swap")
            db.commit()
        except Exception:
            db.rollback()
            raise
        return True

    def verify(self):
        with self._thread_lock, self._file_lock():
            db = self._connect()
            try:
                recovered = self._recover_locked(db)
                _, anchor, sequence, pending = self._history(db)
                if pending is not None:
                    raise TPMGuardError("TPM journal recovery left a pending event")
                return {
                    "event_sequence": sequence,
                    "anchor_digest": anchor.hex(),
                    "recovered_pending_event": recovered,
                }
            finally:
                db.close()

    def events(self):
        """Return the verified committed event stream in sequence order."""
        self.verify()
        with self._thread_lock, self._file_lock():
            db = self._connect()
            try:
                _, _, sequence, pending = self._history(db)
                if pending is not None:
                    raise TPMGuardError("TPM journal has an unresolved event")
                rows = db.execute(
                    "SELECT event FROM journal_events WHERE sequence<=? ORDER BY sequence",
                    (sequence,),
                ).fetchall()
                return [bytes(row[0]) for row in rows]
            finally:
                db.close()

    def append(self, event: bytes, *, fault_hook=None):
        if not isinstance(event, bytes) or not 1 <= len(event) <= self.MAX_EVENT_BYTES:
            raise ValueError("TPM journal event must be 1..16384 bytes")
        with self._thread_lock, self._file_lock():
            db = self._connect()
            try:
                self._recover_locked(db)
                _, anchor, sequence, pending = self._history(db)
                if pending is not None:
                    raise TPMGuardError("TPM journal still has a pending event")
                observed = self.guard.read_digest()
                if observed != anchor:
                    raise TPMGuardError("TPM anchor diverges before append; rollback hold")
                event_digest = hashlib.sha256(event).digest()
                next_digest = hashlib.sha256(anchor + event_digest).digest()
                next_sequence = sequence + 1
                db.execute("BEGIN IMMEDIATE")
                try:
                    db.execute("""INSERT INTO journal_events
                        VALUES(?,?,?,?,?)""", (
                            next_sequence, event, event_digest.hex(),
                            anchor.hex(), next_digest.hex()))
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
                if fault_hook:
                    fault_hook("after_pending_commit")
                extended = self.guard.extend_digest(event_digest)
                if extended != next_digest:
                    raise TPMAdvanceAmbiguous("TPM anchor extension differs from pending event")
                if fault_hook:
                    fault_hook("after_tpm_extend")
                db.execute("BEGIN IMMEDIATE")
                try:
                    db.execute("""UPDATE journal_meta SET anchor_digest=?,event_sequence=?
                        WHERE id=1 AND anchor_digest=? AND event_sequence=?""",
                        (next_digest.hex(), next_sequence, anchor.hex(), sequence))
                    if db.execute("SELECT changes()").fetchone() != (1,):
                        raise TPMGuardError("TPM journal append lost its metadata compare-and-swap")
                    db.commit()
                except Exception:
                    db.rollback()
                    raise
                if fault_hook:
                    fault_hook("after_anchor_commit")
                return {"event_sequence": next_sequence, "anchor_digest": next_digest.hex()}
            finally:
                db.close()





class TPMEventJournalWitnessAuthority:
    """Expose SQLiteWitnessAuthority through a TPM-anchored signed event journal.

    The TPM journal is authoritative. SQLite is a replayable materialized view:
    after a crash or database restore, committed signed journal events rebuild
    missing scope/head rows. Unjournaled or divergent SQLite state is rejected.
    """
    EVENT_SCHEMA = "graph-checkpoint-tpm-witness-event.v1"

    def __init__(self, authority, journal):
        from .heavy_agent_graph_witness import SQLiteWitnessAuthority

        if (not isinstance(authority, SQLiteWitnessAuthority)
                or not callable(getattr(journal,"append",None))
                or not callable(getattr(journal,"events",None))
                or not callable(getattr(journal,"verify",None))
                or getattr(journal,"path",None) is None
                or Path(journal.path).parent != authority.root
                or Path(journal.path) == authority.db_path):
            raise ValueError("invalid TPM journal witness dependencies")
        self.authority=authority
        self.journal=journal
        self.root=authority.root
        self.db_path=authority.db_path
        self._private_key=authority._private_key
        self._public_key=authority.public_key
        self._thread_lock=authority._lock
        self.lock_path=self.root/"graph-checkpoint-tpm-witness-authority.lock"
        self._replay()

    @classmethod
    def provision(cls,directory,guard,*,journal_name="graph-checkpoint-tpm-events.sqlite3"):
        from .heavy_agent_graph_witness import SQLiteWitnessAuthority

        root=Path(directory)
        authority=SQLiteWitnessAuthority.provision(root)
        journal=TPMEventJournal.provision(root/journal_name,guard)
        return cls(authority,journal)

    @property
    def public_key(self):
        return self._public_key

    @staticmethod
    def _canonical(value):
        return json.dumps(value,sort_keys=True,separators=(",",":"),
            ensure_ascii=False,allow_nan=False).encode("utf-8")

    @contextmanager
    def _exclusive_lock(self):
        fd=None
        try:
            fd=os.open(self.lock_path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|
                os.O_CLOEXEC|os.O_NONBLOCK,0o600)
            st=os.fstat(fd)
            if (not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid()
                    or st.st_mode&0o077 or st.st_nlink!=1):
                raise TPMGuardError("unsafe TPM witness authority lock")
            fcntl.flock(fd,fcntl.LOCK_EX)
            yield
        except OSError as exc:
            raise TPMGuardError("TPM witness authority lock unavailable") from exc
        finally:
            if fd is not None:
                os.close(fd)

    def _scope(self,scope,identity_sha256):
        if (not isinstance(scope,dict) or scope.get("tpm_anchor") is not True
                or set(scope)!={"checkpoint_id","epoch","key_sha256","tpm_anchor"}):
            raise TPMGuardError("TPM hardware anchor is required")
        base_scope={key:value for key,value in scope.items() if key!="tpm_anchor"}
        return self.authority._scope(base_scope,identity_sha256)

    def _make_event(self,kind,checkpoint_id,epoch,identity_sha256,**extra):
        body={"schema":self.EVENT_SCHEMA,"kind":kind,"event_id":uuid4().hex,
            "checkpoint_id":checkpoint_id,"epoch":epoch,
            "identity_sha256":identity_sha256,
            "key_sha256":hashlib.sha256(self._public_key).hexdigest(),
            "issued_at_ms":int(time.time()*1000),**extra}
        raw=self._canonical(body)
        envelope={"body":body,
            "signature":base64.b64encode(self._private_key.sign(raw)).decode("ascii")}
        return self._canonical(envelope)

    def _decode_event(self,raw):
        try:
            envelope=json.loads(raw)
            if (not isinstance(envelope,dict) or set(envelope)!={"body","signature"}
                    or self._canonical(envelope)!=raw):
                raise ValueError("event envelope is not canonical")
            body=envelope["body"]
            if not isinstance(body,dict) or body.get("schema")!=self.EVENT_SCHEMA:
                raise ValueError("event schema mismatch")
            signature=base64.b64decode(envelope["signature"],validate=True)
            Ed25519PublicKey.from_public_bytes(self._public_key).verify(
                signature,self._canonical(body))
        except Exception as exc:
            raise TPMGuardError("TPM witness event signature or encoding invalid") from exc
        common={"schema","kind","event_id","checkpoint_id","epoch",
            "identity_sha256","key_sha256","issued_at_ms"}
        kind=body.get("kind")
        expected_fields=common if kind=="scope_registered" else common|{"expected","proposed"}
        if (kind not in ("scope_registered","head_advanced")
                or set(body)!=expected_fields
                or not isinstance(body["event_id"],str)
                or not re.fullmatch(r"[0-9a-f]{32}",body["event_id"])
                or not isinstance(body["checkpoint_id"],str)
                or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}",body["checkpoint_id"])
                or type(body["epoch"]) is not int or not 0<body["epoch"]<2**63
                or not isinstance(body["identity_sha256"],str)
                or not re.fullmatch(r"[0-9a-f]{64}",body["identity_sha256"])
                or body["key_sha256"]!=hashlib.sha256(self._public_key).hexdigest()
                or type(body["issued_at_ms"]) is not int or body["issued_at_ms"]<=0):
            raise TPMGuardError("TPM witness event fields rejected")
        return body

    @staticmethod
    def _valid_head(head,*,allow_none=False):
        if head is None and allow_none:
            return True
        return (isinstance(head,dict) and set(head)=={"sequence","checksum"}
            and type(head["sequence"]) is int and 0<head["sequence"]<2**63
            and isinstance(head["checksum"],str)
            and re.fullmatch(r"[0-9a-f]{64}",head["checksum"]) is not None)

    def _snapshot(self):
        db=self.authority._connect()
        try:
            scopes={row[0]:(row[1],row[2],row[3]) for row in db.execute(
                "SELECT checkpoint_id,epoch,identity_sha256,key_sha256 FROM witness_scopes")}
            heads={(row[0],row[1],row[2]):{"sequence":row[3],"checksum":row[4]}
                for row in db.execute(
                    "SELECT checkpoint_id,epoch,identity_sha256,sequence,checksum FROM witness_heads")}
            return scopes,heads
        finally:
            db.close()

    def _replay_locked(self):
        self.journal.verify()
        raw_events=self.journal.events()
        expected_scopes={}
        expected_heads={}
        head_events={}
        event_ids=set()
        for raw in raw_events:
            body=self._decode_event(raw)
            if body["event_id"] in event_ids:
                raise TPMGuardError("duplicate TPM witness event identifier")
            event_ids.add(body["event_id"])
            checkpoint_id=body["checkpoint_id"]
            scope=(body["epoch"],body["identity_sha256"],body["key_sha256"])
            key=(checkpoint_id,body["epoch"],body["identity_sha256"])
            if body["kind"]=="scope_registered":
                if checkpoint_id in expected_scopes:
                    raise TPMGuardError("duplicate TPM witness scope registration event")
                expected_scopes[checkpoint_id]=scope
                expected_heads[key]=None
                head_events[key]=[]
                continue
            if expected_scopes.get(checkpoint_id)!=scope:
                raise TPMGuardError("TPM witness head event precedes or mismatches scope registration")
            expected=body["expected"]
            proposed=body["proposed"]
            if not self._valid_head(expected,allow_none=True) or not self._valid_head(proposed):
                raise TPMGuardError("TPM witness event head format rejected")
            if expected!=expected_heads[key]:
                raise TPMGuardError("TPM witness event history is not contiguous")
            if proposed["sequence"]!=(1 if expected is None else expected["sequence"]+1):
                raise TPMGuardError("TPM witness event sequence is not contiguous")
            expected_heads[key]=proposed
            head_events[key].append(body)

        actual_scopes,actual_heads=self._snapshot()
        for checkpoint_id,actual in actual_scopes.items():
            if expected_scopes.get(checkpoint_id)!=actual:
                raise TPMGuardError("SQLite witness contains an unjournaled or divergent scope")
        for key,actual in actual_heads.items():
            states=[None]+[event["proposed"] for event in head_events.get(key,[])]
            if key not in expected_heads or actual not in states:
                raise TPMGuardError("SQLite witness contains an unjournaled or divergent head")

        for checkpoint_id,(epoch,identity_sha256,_key_sha256) in expected_scopes.items():
            if checkpoint_id not in actual_scopes:
                self.authority.register_scope(checkpoint_id,epoch,identity_sha256)

        actual_scopes,actual_heads=self._snapshot()
        for key,events in head_events.items():
            current=actual_heads.get(key)
            states=[None]+[event["proposed"] for event in events]
            if current not in states:
                raise TPMGuardError("SQLite witness head is outside the TPM event history")
            start=states.index(current)
            for event in events[start:]:
                scope={"checkpoint_id":event["checkpoint_id"],
                    "epoch":event["epoch"],
                    "key_sha256":event["key_sha256"]}
                self.authority.compare_and_advance(scope,event["identity_sha256"],
                    event["expected"],event["proposed"],secrets.token_hex(32))

        actual_scopes,actual_heads=self._snapshot()
        expected_db_heads={key:value for key,value in expected_heads.items()
            if value is not None}
        if actual_scopes!=expected_scopes or actual_heads!=expected_db_heads:
            raise TPMGuardError("SQLite witness materialized view does not match TPM event journal")
        return expected_scopes,expected_heads

    def _replay(self):
        with self._thread_lock,self._exclusive_lock():
            return self._replay_locked()

    def register_scope(self,checkpoint_id,epoch,identity_sha256):
        base_scope={"checkpoint_id":checkpoint_id,"epoch":epoch,
            "key_sha256":hashlib.sha256(self._public_key).hexdigest()}
        self.authority._scope(base_scope, identity_sha256)
        with self._thread_lock,self._exclusive_lock():
            scopes,_=self._replay_locked()
            if checkpoint_id in scopes:
                if scopes[checkpoint_id]!=(epoch,identity_sha256,base_scope["key_sha256"]):
                    raise TPMGuardError("TPM witness scope already pinned differently")
                return "already_registered"
            event=self._make_event("scope_registered",checkpoint_id,epoch,identity_sha256)
            self.journal.append(event)
            return self.authority.register_scope(checkpoint_id,epoch,identity_sha256)

    def read(self,scope,identity_sha256,challenge):
        key=self._scope(scope,identity_sha256)
        if not isinstance(challenge,str) or not re.fullmatch(r"[0-9a-f]{64}",challenge):
            raise ValueError("invalid witness challenge")
        with self._thread_lock,self._exclusive_lock():
            self._replay_locked()
            db=self.authority._connect()
            try:
                db.execute("BEGIN")
                self.authority._require_registered_scope(db,key)
                row = db.execute(
                    "SELECT sequence,checksum FROM witness_heads "
                    "WHERE checkpoint_id=? AND epoch=? AND identity_sha256=?",
                    key,
                ).fetchone()
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            finally:
                db.close()
        head=None if row is None else {"sequence":row[0],"checksum":row[1]}
        return self.authority._response(scope,identity_sha256,challenge,head)

    def compare_and_advance(self,scope,identity_sha256,expected,proposed,challenge):
        key=self._scope(scope,identity_sha256)
        if (not isinstance(challenge,str) or not re.fullmatch(r"[0-9a-f]{64}",challenge)
                or not self._valid_head(expected,allow_none=True)
                or not self._valid_head(proposed)
                or proposed["sequence"]!=(1 if expected is None else expected["sequence"]+1)):
            raise ValueError("invalid TPM witness CAS request")
        with self._thread_lock,self._exclusive_lock():
            self._replay_locked()
            db=self.authority._connect()
            try:
                db.execute("BEGIN")
                self.authority._require_registered_scope(db,key)
                row = db.execute(
                    "SELECT sequence,checksum FROM witness_heads "
                    "WHERE checkpoint_id=? AND epoch=? AND identity_sha256=?",
                    key,
                ).fetchone()
                current=None if row is None else {"sequence":row[0],"checksum":row[1]}
                db.commit()
            except Exception:
                if db.in_transaction:
                    db.rollback()
                raise
            finally:
                db.close()
            if current!=expected:
                raise ValueError("TPM witness CAS expected head mismatch")
            event=self._make_event("head_advanced",key[0],key[1],key[2],
                expected=expected,proposed=proposed)
            self.journal.append(event)
            self.authority.compare_and_advance(
                {"checkpoint_id":key[0],"epoch":key[1],
                 "key_sha256":hashlib.sha256(self._public_key).hexdigest()},
                identity_sha256,expected,proposed,challenge)
            return self.authority._response(scope,identity_sha256,challenge,proposed)

    def __getattr__(self,name):
        return getattr(self.authority,name)
