"""Durable invocation fence for the integrated specialist workflow.

One owner-provisioned private checkpoint per authenticated invocation. A
crash after reservation is ambiguous and requires independent reconciliation;
never automatically re-run it. Historical output is not fresh verification.
No user/model-supplied path, execution grant, or secret is stored here.
"""
from dataclasses import asdict, dataclass
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from urllib.parse import quote

from .heavy_agent_workflow import run_workflow

_ID=re.compile(r"[A-Za-z0-9_-]{1,128}")
_SHA=re.compile(r"[0-9a-f]{64}")

class CheckpointHold(RuntimeError):
    pass

@dataclass(frozen=True)
class Invocation:
    principal: str
    conversation: str
    invocation_id: str
    contract_sha256: str
    plan_sha256: str

    def __post_init__(self):
        if (not all(isinstance(x,str) and _ID.fullmatch(x)
                    for x in (self.principal,self.conversation,self.invocation_id))
            or not all(isinstance(x,str) and _SHA.fullmatch(x)
                       for x in (self.contract_sha256,self.plan_sha256))):
            raise ValueError("invalid invocation pin")

def plan_digest(contract, assignments, evidence, profiles, budget, *, adapter_sha256,
                parallel, vram_bytes, reserve_bytes, seconds=300, context_reserve=1024):
    """Bind exact inputs and owner-pinned adapter policy, not callback identity."""
    if not isinstance(adapter_sha256,str) or not _SHA.fullmatch(adapter_sha256):
        raise CheckpointHold("adapter identity required")
    if budget is None or budget.pin.contract_sha256!=contract.fingerprint:
        raise CheckpointHold("persistent task budget required")
    evidence_meta=[]
    for e in evidence:
        if hashlib.sha256(e.content.encode("utf-8")).hexdigest()!=e.content_sha256:
            raise CheckpointHold("evidence digest changed")
        # Preserve classification, ordering, receipt and all non-content fields.
        evidence_meta.append({k:v for k,v in asdict(e).items() if k!="content"})
    payload={"contract":contract.fingerprint,"assignments":[asdict(a) for a in assignments],
             "evidence":evidence_meta,"profiles":[asdict(p) for p in profiles],
             "budget":asdict(budget.pin),"budget_identity":budget.identity,"adapter_sha256":adapter_sha256,
             "parallel":parallel,"vram_bytes":vram_bytes,"reserve_bytes":reserve_bytes,
             "seconds":seconds,"context_reserve":context_reserve}
    return hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(",",":"),
                                    allow_nan=False).encode()).hexdigest()

class Checkpoint:
    def __init__(self,directory,pin,*,initialize=False):
        root=Path(directory)
        if not isinstance(pin,Invocation) or not root.is_absolute() or root.is_symlink():
            raise CheckpointHold("private invocation custody required")
        st=root.stat()
        if not root.is_dir() or st.st_uid!=os.geteuid() or st.st_mode&0o077:
            raise CheckpointHold("unsafe invocation directory")
        self.path=root/"workflow-checkpoint.sqlite3"
        self.pin=pin
        if initialize:
            fd=os.open(self.path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            os.close(fd)
            with self._db() as c:
                c.execute("BEGIN IMMEDIATE")
                c.execute("""CREATE TABLE invocation (id INTEGER PRIMARY KEY CHECK(id=1),
                    principal TEXT NOT NULL, conversation TEXT NOT NULL, invocation TEXT NOT NULL,
                    contract TEXT NOT NULL, plan TEXT NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('new','running','verified','hold')),
                    delivery TEXT)""")
                c.execute("INSERT INTO invocation VALUES(1,?,?,?,?,?,'new',NULL)",self._identity())
            dfd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:os.fsync(dfd)
            finally:os.close(dfd)
        with self._db() as c:self._row(c)

    def _identity(self):
        p=self.pin
        return p.principal,p.conversation,p.invocation_id,p.contract_sha256,p.plan_sha256

    @contextmanager
    def _db(self):
        try:
            st=self.path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid() or st.st_mode&0o077 or st.st_nlink!=1:
                raise CheckpointHold("unsafe invocation database")
            c=sqlite3.connect("file:"+quote(str(self.path),safe="/")+"?mode=rw",uri=True,timeout=5)
        except (OSError,sqlite3.Error) as exc:
            raise CheckpointHold("invocation database unavailable") from exc
        try:
            c.execute("PRAGMA synchronous=FULL")
            with c:yield c
        except sqlite3.Error as exc:
            raise CheckpointHold("invocation transaction rejected") from exc
        finally:c.close()

    def _row(self,c):
        row=c.execute("SELECT principal,conversation,invocation,contract,plan,state,delivery FROM invocation WHERE id=1").fetchone()
        if row is None or row[:5]!=self._identity():
            raise CheckpointHold("invocation identity changed")
        state,sha=row[5:]
        if (state not in ("new","running","verified","hold")
            or (state in ("new","running") and sha is not None)
            or (state in ("verified","hold") and (not isinstance(sha,str) or not _SHA.fullmatch(sha)))):
            raise CheckpointHold("invalid invocation state")
        return state,sha

    def _authorized(self,authorize):
        if authorize(self.pin) is not True:
            raise CheckpointHold("invocation authorization unavailable")

    def _historical(self,store,state,sha):
        bundle=store._load(sha)
        if (bundle.get("schema")!="heavy-delivery.v1"
            or bundle.get("contract_sha256")!=self.pin.contract_sha256
            or bundle.get("status")!=state
            or bundle.get("admission_granted") is not False):
            raise CheckpointHold("delivery identity mismatch")
        return {"status":"historical_"+state,"reused":True,
                "fresh_verification":False,"contract_sha256":self.pin.contract_sha256,
                "delivery":{"bundle_sha256":sha,"status":state},
                "requirements":bundle["requirements"],"admission_granted":False}

    def run(self,authorize,store,execute):
        self._authorized(authorize)
        with self._db() as c:
            c.execute("BEGIN IMMEDIATE")
            state,sha=self._row(c)
            if state=="running":
                raise CheckpointHold("previous invocation unresolved")
            if state=="new":
                c.execute("UPDATE invocation SET state='running' WHERE id=1")
        if state!="new":
            result=self._historical(store,state,sha)
            self._authorized(authorize)
            return result
        # The running fence is already durable. Any exception, including
        # publication failure, keeps it unresolved rather than re-running.
        self._authorized(authorize)
        result=execute()
        if (not isinstance(result,dict) or result.get("contract_sha256")!=self.pin.contract_sha256
            or result.get("status") not in ("verified","hold")
            or result.get("admission_granted") is not False):
            raise CheckpointHold("invalid invocation result")
        sha=result["delivery"]["bundle_sha256"]
        self._historical(store,result["status"],sha)
        self._authorized(authorize)
        with self._db() as c:
            c.execute("BEGIN IMMEDIATE")
            if self._row(c)!=("running",None):
                raise CheckpointHold("invocation state changed")
            c.execute("UPDATE invocation SET state=?,delivery=? WHERE id=1",(result["status"],sha))
        self._authorized(authorize)
        return {**result,"reused":False,"fresh_verification":result["status"]=="verified"}

def run_checkpointed(checkpoint,authorize,contract,assignments,evidence,profiles,
                     count_tokens,broker,review,observe,store,*,budget,adapter_sha256,
                     parallel,vram_bytes,reserve_bytes,seconds=300,context_reserve=1024):
    assignments,evidence,profiles=tuple(assignments),tuple(evidence),tuple(profiles)
    options=dict(parallel=parallel,vram_bytes=vram_bytes,reserve_bytes=reserve_bytes,
                 seconds=seconds,context_reserve=context_reserve)
    digest=plan_digest(contract,assignments,evidence,profiles,budget,
                       adapter_sha256=adapter_sha256,**options)
    if (checkpoint.pin.contract_sha256!=contract.fingerprint or checkpoint.pin.plan_sha256!=digest):
        raise CheckpointHold("pinned workflow changed")
    def execute():
        def checked_broker(*args):
            checkpoint._authorized(authorize)
            return broker(*args)
        return run_workflow(contract,assignments,evidence,profiles,count_tokens,
                checked_broker,review,observe,store,budget=budget,**options)
    return checkpoint.run(authorize,store,execute)
