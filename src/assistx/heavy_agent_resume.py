"""Local conversation-to-task binding for explicit standalone continuation.

Caller supplies authenticated principal/conversation identifiers, a trusted
plan loader, current authorization and executor adapters. Neither text nor
stored pointers grant execution authority. No raw conversation is persisted.
"""
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
from threading import RLock

from .heavy_agent_continuity import DurableRecovery
from .heavy_agent_recovery import RecoveryRejected
from .heavy_agent_progress import run

_ID = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_CONTINUE = re.compile(r"\s*(?:please\s+)?(?:continue|continué|continúe|continuar|keep going|keep pushing)(?:\s+please)?[.!]?\s*",re.I)

class ResumeHold(RuntimeError):
    pass

@dataclass(frozen=True)
class Plan:
    contract: object
    steps: tuple
    actions: tuple
    limits: dict

    @property
    def fingerprint(self):
        value={"contract":self.contract.fingerprint,
               "steps":[asdict(x) for x in sorted(self.steps,key=lambda x:x.requirement_id)],
               "actions":[asdict(x) for x in sorted(self.actions,key=lambda x:x.action_id)],
               "limits":self.limits}
        return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),
                                         allow_nan=False).encode()).hexdigest()

def _ids(*values):
    if any(not isinstance(v,str) or not _ID.fullmatch(v) for v in values):
        raise ResumeHold("invalid authenticated identity")

class ResumeRegistry:
    def __init__(self,directory):
        self.root=Path(directory)
        if not self.root.is_absolute() or self.root.is_symlink():
            raise ResumeHold("private absolute directory required")
        st=self.root.stat()
        if not self.root.is_dir() or st.st_uid!=os.geteuid() or st.st_mode&0o077:
            raise ResumeHold("unsafe registry custody")
        self.lock=RLock()
        self.fd=os.open(self.root/"resume.lock",os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
        self.db=None
        try:
            fcntl.flock(self.fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            path=self.root/"resume.sqlite3"
            if path.is_symlink():raise ResumeHold("unsafe registry path")
            self.db=sqlite3.connect(path,isolation_level=None,check_same_thread=False)
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("""CREATE TABLE IF NOT EXISTS binding (
                principal TEXT NOT NULL, conversation TEXT NOT NULL,
                task TEXT NOT NULL UNIQUE, contract TEXT NOT NULL, plan TEXT NOT NULL,
                state TEXT NOT NULL CHECK(state IN ('active','completed')),
                journal_id TEXT, journal_dev INTEGER, journal_ino INTEGER,
                PRIMARY KEY(principal,conversation,task))""")
            # Existing bindings are not silently trusted or backfilled.
            columns={r[1] for r in self.db.execute("PRAGMA table_info(binding)")}
            for name,kind in (("journal_id","TEXT"),("journal_dev","INTEGER"),("journal_ino","INTEGER")):
                if name not in columns:self.db.execute("ALTER TABLE binding ADD COLUMN "+name+" "+kind)
            self.db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS one_active
                ON binding(principal,conversation) WHERE state='active'""")
        except BaseException:
            self.close()
            raise

    def _path(self,task):
        path=self.root/task
        if path.is_symlink() or not path.is_dir() or (path/"task.sqlite3").is_symlink() or not (path/"task.sqlite3").is_file():
            raise ResumeHold("task journal missing or unsafe")
        return path

    def bind(self,principal,conversation,task,plan):
        """Trusted registration only; cannot replace an active task silently."""
        _ids(principal,conversation,task)
        with self.lock:
            if self.db.execute("SELECT 1 FROM binding WHERE principal=? AND conversation=? AND state='active'",
                               (principal,conversation)).fetchone():
                raise ResumeHold("active task already exists")
            with DurableRecovery(self._path(task),plan.contract,plan.steps,existing_only=True,**plan.limits) as journal:
                self.db.execute("""INSERT INTO binding
                    (principal,conversation,task,contract,plan,state,journal_id,journal_dev,journal_ino)
                    VALUES(?,?,?,?,?,'active',?,?,?)""",
                    (principal,conversation,task,plan.contract.fingerprint,plan.fingerprint,*journal.journal_identity))

    def resume(self,principal,conversation,message,load_plan,authorize,choose,execute,observe,**budgets):
        """Only standalone continuation; do not reinterpret edits or new requests."""
        _ids(principal,conversation)
        if not isinstance(message,str) or len(message)>80 or not _CONTINUE.fullmatch(message):
            raise ResumeHold("not a standalone continuation")
        with self.lock:
            row=self.db.execute("""SELECT task,contract,plan,journal_id,journal_dev,journal_ino FROM binding
                WHERE principal=? AND conversation=? AND state='active'""",
                (principal,conversation)).fetchone()
            if row is None:raise ResumeHold("no active task in this conversation")
            task,contract_hash,plan_hash,*journal_pin=row
            if any(v is None for v in journal_pin):
                raise ResumeHold("legacy journal binding requires owner reconciliation")
            if authorize(principal,conversation,task,contract_hash,plan_hash) is not True:
                raise ResumeHold("current authorization unavailable")
            plan=load_plan(task)
            if (not isinstance(plan,Plan) or plan.contract.fingerprint!=contract_hash
                    or plan.fingerprint!=plan_hash):
                raise ResumeHold("task contract or plan changed")
            path=self._path(task)
            try:
                journal=DurableRecovery(path,plan.contract,plan.steps,existing_only=True,
                    expected_journal=tuple(journal_pin),**plan.limits)
            except RecoveryRejected as exc:
                raise ResumeHold("bound task journal identity unavailable") from exc
            with journal:
                if authorize(principal,conversation,task,contract_hash,plan_hash) is not True:
                    raise ResumeHold("current authorization unavailable")
                # Recheck prior to each action; actual executor must independently
                # enforce authority at the effect boundary.
                def checked_execute(action,attempt,deadline):
                    if authorize(principal,conversation,task,contract_hash,plan_hash) is not True:
                        raise ResumeHold("current authorization unavailable")
                    return execute(action,attempt,deadline)
                def checked_observe(*args):
                    if authorize(principal,conversation,task,contract_hash,plan_hash) is not True:
                        raise ResumeHold("current authorization unavailable")
                    return observe(*args)
                result=run(journal,plan.actions,choose,checked_execute,checked_observe,**budgets)
                if authorize(principal,conversation,task,contract_hash,plan_hash) is not True:
                    raise ResumeHold("current authorization unavailable")
                if result["status"]=="verified":
                    self.db.execute("""UPDATE binding SET state='completed'
                        WHERE principal=? AND conversation=? AND task=? AND state='active'""",
                        (principal,conversation,task))
                return {"task_id":task,**result}

    def close(self):
        with self.lock:
            if self.db is not None:self.db.close();self.db=None
            if self.fd is not None:os.close(self.fd);self.fd=None

    def __enter__(self):return self
    def __exit__(self,*args):self.close()
