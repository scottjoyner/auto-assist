"""Private, single-host durable task journal; no inference or tool authority.

The caller must provision a private local directory, independently authenticate
outcomes, and ensure the owner lock is the sole coordinator for this contract.
The journal records task identities and digests, not prompts or credentials.
"""
from dataclasses import asdict
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import stat
from urllib.parse import quote
from threading import RLock
from uuid import uuid4

from .heavy_agent_recovery import Attempt, Outcome, RecoveryLedger, RecoveryRejected

class DurableRecovery:
    def __init__(self, directory, contract, steps, *, existing_only=False, expected_journal=None, **limits):
        directory=Path(directory)
        if not directory.is_absolute() or directory.is_symlink():
            raise RecoveryRejected("private absolute directory required")
        st=directory.stat()
        if not directory.is_dir() or st.st_uid!=os.geteuid() or st.st_mode&0o077:
            raise RecoveryRejected("unsafe journal custody")
        self.contract=contract
        self.steps=tuple(steps)
        self.limits=limits
        self._guard=RLock()
        self._fd=os.open(directory/"owner.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        self._db=None
        try:
            fcntl.flock(self._fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            path=directory/"task.sqlite3"
            created=False
            if type(existing_only) is not bool:
                raise RecoveryRejected("invalid journal open policy")
            if expected_journal is not None and not existing_only:
                raise RecoveryRejected("pinned journal requires existing-only open")
            if not existing_only:
                try:
                    fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                    os.close(fd)
                    created=True
                except FileExistsError:
                    pass
            try:
                st=path.lstat()
                if (not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid()
                    or st.st_mode&0o077 or st.st_nlink!=1):
                    raise RecoveryRejected("unsafe journal path")
                self._db=sqlite3.connect("file:"+quote(str(path),safe="/")+"?mode=rw",
                    uri=True,isolation_level=None,check_same_thread=False)
                self._db.execute("PRAGMA synchronous=FULL")
                identity={"contract":contract.fingerprint,
                    "steps":[asdict(s) for s in sorted(self.steps,key=lambda s:s.requirement_id)],
                    "limits":limits}
                if created:
                    self._db.execute("BEGIN IMMEDIATE")
                    self._db.execute("CREATE TABLE identity (id INTEGER PRIMARY KEY CHECK(id=1), value TEXT NOT NULL)")
                    self._db.execute("CREATE TABLE events (seq INTEGER PRIMARY KEY, value TEXT NOT NULL)")
                    stored={**identity,"journal_id":uuid4().hex}
                    self._db.execute("INSERT INTO identity VALUES(1,?)",
                        (json.dumps(stored,sort_keys=True,separators=(",",":")),))
                    self._db.execute("COMMIT")
                    dfd=os.open(directory,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                    try:os.fsync(dfd)
                    finally:os.close(dfd)
                row=self._db.execute("SELECT value FROM identity WHERE id=1").fetchone()
                if row is None:raise RecoveryRejected("journal identity missing")
                stored=json.loads(row[0])
                journal_id=stored.pop("journal_id",None)
                if (not isinstance(journal_id,str) or len(journal_id)!=32
                    or any(c not in "0123456789abcdef" for c in journal_id)
                    or stored!=json.loads(json.dumps(identity,sort_keys=True))):
                    raise RecoveryRejected("journal contract, plan or identity mismatch")
                current=path.lstat()
                if (current.st_dev,current.st_ino)!=(st.st_dev,st.st_ino):
                    raise RecoveryRejected("journal replaced during open")
                self.journal_identity=(journal_id,st.st_dev,st.st_ino)
                if expected_journal is not None and self.journal_identity!=expected_journal:
                    raise RecoveryRejected("journal identity changed")
            except (OSError,sqlite3.Error,ValueError,TypeError,AttributeError) as exc:
                if isinstance(exc,RecoveryRejected):raise
                raise RecoveryRejected("existing journal unavailable or invalid") from exc
            ledger=self._load()
            # A prior owner disappeared with dispatches outstanding. Do not
            # assume success, failure, or terminal transport state.
            for a in tuple(ledger._active.values()):
                self._append({"type":"interrupt","attempt":asdict(a)})
        except BaseException:
            self.close()
            raise

    def _load(self):
        if self._db is None: raise RecoveryRejected("journal closed")
        ledger=RecoveryLedger(self.contract,self.steps,**self.limits)
        for seq,raw in self._db.execute("SELECT seq,value FROM events ORDER BY seq"):
            self._apply(ledger,json.loads(raw))
        return ledger

    @staticmethod
    def _apply(ledger,event):
        kind=event["type"]
        a=Attempt(**event["attempt"])
        if a.contract_sha256!=ledger.contract.fingerprint:
            raise RecoveryRejected("journal attempt contract mismatch")
        if kind=="begin":
            actual=ledger.begin(a.requirement_id,a.action_sha256,_attempt_id=a.attempt_id)
            if actual!=a: raise RecoveryRejected("attempt identity mismatch")
            return actual
        if kind=="interrupt":
            return ledger.interrupt(a)
        if kind not in {"record","reconcile"}:
            raise RecoveryRejected("unknown journal event")
        outcome=Outcome(a,event["receipt_id"],event["state"],event["effect_reconciled"])
        return ledger.record(outcome) if kind=="record" else ledger.reconcile(outcome)

    def _append(self,event):
        with self._guard:
            ledger=self._load()
            result=self._apply(ledger,event)
            # Autocommit + synchronous FULL: persist before returning a
            # reservation to a caller that could perform an external effect.
            self._db.execute("INSERT INTO events(value) VALUES(?)",
                             (json.dumps(event,sort_keys=True,separators=(",",":")),))
            return result

    def begin(self, requirement_id, action_sha256):
        a=Attempt(uuid4().hex,self.contract.fingerprint,requirement_id,action_sha256)
        return self._append({"type":"begin","attempt":asdict(a)})

    def record(self,outcome):
        if not isinstance(outcome,Outcome): raise RecoveryRejected("trusted outcome required")
        return self._append({"type":"record",**asdict(outcome)})

    def interrupt(self,attempt):
        if not isinstance(attempt,Attempt): raise RecoveryRejected("attempt required")
        return self._append({"type":"interrupt","attempt":asdict(attempt)})

    def reconcile(self,outcome):
        if not isinstance(outcome,Outcome): raise RecoveryRejected("trusted outcome required")
        return self._append({"type":"reconcile",**asdict(outcome)})

    def snapshot(self):
        with self._guard:
            ledger=self._load()
            return {**ledger.snapshot(),
                    "unresolved":[asdict(a) for a in ledger._unresolved.values()]}

    def close(self):
        with self._guard:
            if self._db is not None:
                self._db.close()
                self._db=None
            if self._fd is not None:
                os.close(self._fd)
                self._fd=None

    def __enter__(self): return self
    def __exit__(self,*args): self.close()
