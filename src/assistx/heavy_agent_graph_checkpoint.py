"""Crash-safe per-fragment dispatch journal for bounded graph workflows.

A durable IN_FLIGHT record is written before the broker can send a request.
After restart, IN_FLIGHT or AMBIGUOUS work is never dispatched again.
Only NOT_STARTED and broker-certified NOT_DISPATCHED fragments may resume.
Terminal answers are private, local checkpoint data and are re-reviewed
without repeating inference. This journal grants no execution authority.
"""
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from threading import RLock
from urllib.parse import quote

from .heavy_agent_graph_partition import PartitionPlan
from .heavy_agent_graph_witness import BrokerRefusalVerifier, WitnessBinding
from .heavy_agent_supervisor import Completion

_SHA=re.compile(r"[0-9a-f]{64}")
_ARTIFACT=re.compile(r"sha256:[0-9a-f]{64}")
_INVOCATION="__invocation__"
_MAX_DB_EVENT=2*1024*1024

class PartitionCheckpointHold(RuntimeError):
    pass

def _canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),
        ensure_ascii=False,allow_nan=False)

def _sha(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def build_checkpoint_identity(*,contract_sha256,grant_sha256,principal,plan,
                              model_identifier,model_artifact_fingerprint,
                              witness=None,broker_refusal_verifier=None):
    """Build the exact immutable identity before witness-scope registration."""
    if (not isinstance(plan,PartitionPlan)
        or not isinstance(contract_sha256,str) or not _SHA.fullmatch(contract_sha256)
        or not isinstance(grant_sha256,str) or not _SHA.fullmatch(grant_sha256)
        or not isinstance(principal,str) or not principal
        or not isinstance(model_identifier,str) or not model_identifier.strip()
        or model_identifier!=model_identifier.strip() or len(model_identifier)>512
        or not isinstance(model_artifact_fingerprint,str)
        or not _ARTIFACT.fullmatch(model_artifact_fingerprint)):
        raise ValueError("invalid private checkpoint identity")
    identity={
        "schema":"graph-partition-checkpoint.v4",
        "contract_sha256":contract_sha256,
        "grant_sha256":grant_sha256,
        "principal_sha256":_sha(principal),
        "plan_sha256":plan.plan_sha256,
        "profile_id":plan.profile_id,
        "model_identifier_sha256":_sha(model_identifier),
        "model_artifact_fingerprint":model_artifact_fingerprint,
        "tokenizer_identity":plan.tokenizer_identity,
        "context_limit":plan.context_limit,
        "reserve":plan.reserve,
        "task_ids":[f.work.task_id for f in plan.fragments],
        "fragments":[{"task_id":f.work.task_id,"prompt_sha256":f.prompt_sha256,
            "token_sequence_sha256":f.token_sequence_sha256,
            "fragment_sha256":f.fragment_sha256,"page_index":f.page_index,
            "start":f.start,"end":f.end,"output_tokens":f.work.output_tokens}
            for f in plan.fragments],
    }
    if len(identity["task_ids"])!=len(set(identity["task_ids"])):
        raise ValueError("duplicate checkpoint task identity")
    if witness is not None:
        if not isinstance(witness,WitnessBinding):
            raise ValueError("invalid witness authority")
        try:identity["witness"]=witness.identity()
        except ValueError as exc:raise ValueError("invalid witness binding") from exc
    if broker_refusal_verifier is not None:
        if not isinstance(broker_refusal_verifier,BrokerRefusalVerifier):
            raise ValueError("invalid broker refusal verifier")
        try:identity["broker_refusal_verifier"]=broker_refusal_verifier.identity()
        except ValueError as exc:raise ValueError("invalid broker refusal verifier") from exc
    if witness is not None and broker_refusal_verifier is None:
        raise ValueError("witnessed checkpoint requires pinned broker refusal verifier")
    return identity


class PartitionCheckpoint:
    """Owner-provisioned, append-only hash-chained checkpoint.

    The checkpoint identity binds contract, grant, principal, complete plan,
    model identifier, owner-attested artifact fingerprint and tokenizer. The caller supplies a pre-created private
    directory (0700). The SQLite file is created with mode 0600.
    """
    def __init__(self,directory,*,contract_sha256,grant_sha256,principal,
                 plan,model_identifier,model_artifact_fingerprint,
                 initialize=False,clock_ms=None,witness=None,broker_refusal_verifier=None):
        root=Path(directory)
        if (not root.is_absolute() or root.is_symlink()
            or not isinstance(plan,PartitionPlan)
            or not isinstance(contract_sha256,str) or not _SHA.fullmatch(contract_sha256)
            or not isinstance(grant_sha256,str) or not _SHA.fullmatch(grant_sha256)
            or not isinstance(principal,str) or not principal
            or not isinstance(model_identifier,str) or not model_identifier.strip()
            or model_identifier!=model_identifier.strip() or len(model_identifier)>512
            or not isinstance(model_artifact_fingerprint,str)
            or not _ARTIFACT.fullmatch(model_artifact_fingerprint)):
            raise PartitionCheckpointHold("invalid private checkpoint identity")
        try:st=root.stat()
        except OSError as exc:raise PartitionCheckpointHold("checkpoint directory unavailable") from exc
        if (not root.is_dir() or root.resolve(strict=True)!=root
            or st.st_uid!=os.geteuid() or st.st_mode&0o077):
            raise PartitionCheckpointHold("checkpoint directory must be private and owner-controlled")
        self.root=root
        self.path=root/"graph-partition-checkpoint.sqlite3"
        self.lock_path=root/"graph-partition-checkpoint.lock"
        self._thread_lock=RLock()
        self.clock_ms=clock_ms or (lambda:int(time.time()*1000))
        self.witness=witness
        self.broker_refusal_verifier=broker_refusal_verifier
        try:
            self.identity=build_checkpoint_identity(
                contract_sha256=contract_sha256,grant_sha256=grant_sha256,
                principal=principal,plan=plan,model_identifier=model_identifier,
                model_artifact_fingerprint=model_artifact_fingerprint,
                witness=witness,broker_refusal_verifier=broker_refusal_verifier)
        except ValueError as exc:
            raise PartitionCheckpointHold(str(exc)) from exc
        self._identity_sha256=_sha(_canonical(self.identity))
        if initialize:
            try:
                lock_fd=os.open(self.lock_path,os.O_RDWR|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                try:os.fsync(lock_fd)
                finally:os.close(lock_fd)
                fd=os.open(self.path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
                os.close(fd)
            except OSError as exc:
                raise PartitionCheckpointHold("checkpoint already exists or cannot be created") from exc
            try:
                with self._db(write=True,bootstrap=True) as db:
                    db.execute("CREATE TABLE identity (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL)")
                    db.execute("""CREATE TABLE events (
                        sequence INTEGER PRIMARY KEY,
                        task_id TEXT NOT NULL,
                        state TEXT NOT NULL,
                        payload TEXT NOT NULL,
                        created_at_ms INTEGER NOT NULL,
                        previous_hash TEXT NOT NULL,
                        checksum TEXT NOT NULL UNIQUE
                    )""")
                    db.execute("""CREATE TRIGGER events_no_update BEFORE UPDATE ON events
                        BEGIN SELECT RAISE(ABORT,'append-only'); END""")
                    db.execute("""CREATE TRIGGER events_no_delete BEFORE DELETE ON events
                        BEGIN SELECT RAISE(ABORT,'append-only'); END""")
                    db.execute("""CREATE TRIGGER identity_no_update BEFORE UPDATE ON identity
                        BEGIN SELECT RAISE(ABORT,'immutable identity'); END""")
                    db.execute("""CREATE TRIGGER identity_no_delete BEFORE DELETE ON identity
                        BEGIN SELECT RAISE(ABORT,'immutable identity'); END""")
                    db.execute("INSERT INTO identity VALUES(1,?)",(_canonical(self.identity),))
                    self._append(db,_INVOCATION,"running",{"plan_sha256":plan.plan_sha256},expected=None)
                    for f in plan.fragments:
                        self._append(db,f.work.task_id,"not_started",{
                            "prompt_sha256":f.prompt_sha256,
                            "token_sequence_sha256":f.token_sequence_sha256,
                            "fragment_sha256":f.fragment_sha256},expected=None)
                dfd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                try:os.fsync(dfd)
                finally:os.close(dfd)
            except Exception:
                # Leave a damaged/partial checkpoint in place for inspection;
                # never silently recreate it and risk duplicate inference.
                raise
        with self._db() as db:
            self._verify(db)

    @contextmanager
    def _db(self,*,write=False,bootstrap=False):
        with self._thread_lock:
            db=None;lock_fd=None
            try:
                root_st=self.root.lstat()
                if (not stat.S_ISDIR(root_st.st_mode) or root_st.st_uid!=os.geteuid()
                    or root_st.st_mode&0o077 or self.root.resolve(strict=True)!=self.root):
                    raise PartitionCheckpointHold("unsafe checkpoint directory")
                lock_fd=os.open(self.lock_path,os.O_RDWR|os.O_NOFOLLOW|os.O_CLOEXEC|os.O_NONBLOCK)
                lock_st=os.fstat(lock_fd)
                if (not stat.S_ISREG(lock_st.st_mode) or lock_st.st_uid!=os.geteuid()
                    or lock_st.st_mode&0o077 or lock_st.st_nlink!=1):
                    raise PartitionCheckpointHold("unsafe checkpoint lock")
                fcntl.flock(lock_fd,fcntl.LOCK_EX if write else fcntl.LOCK_SH)
                st=self.path.lstat()
                if (not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid()
                    or st.st_mode&0o077 or st.st_nlink!=1):
                    raise PartitionCheckpointHold("unsafe checkpoint database")
                # A hot rollback journal can be required for crash recovery.
                # Reject unsafe existing sidecars instead of deleting them.
                for suffix in ("-journal","-wal","-shm"):
                    try:side=Path(str(self.path)+suffix).lstat()
                    except FileNotFoundError:continue
                    if (not stat.S_ISREG(side.st_mode) or side.st_uid!=os.geteuid()
                        or side.st_mode&0o077 or side.st_nlink!=1):
                        raise PartitionCheckpointHold("unsafe checkpoint sidecar")
                db=sqlite3.connect("file:"+quote(str(self.path),safe="/")+"?mode=rw",
                    uri=True,timeout=10)
                db.execute("PRAGMA synchronous=FULL")
                db.execute("PRAGMA busy_timeout=10000")
                if (db.execute("PRAGMA synchronous").fetchone()!=(2,)
                    or db.execute("PRAGMA journal_mode").fetchone()!=("delete",)):
                    raise PartitionCheckpointHold("unsupported checkpoint durability mode")
                # SQLite serializes transactions; the advisory lock additionally
                # spans the local commit and external witness CAS across processes.
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                before=None
                with db:
                    if self.witness is not None:
                        before=None if bootstrap else self._witness_head(db)
                        observed=self._witness_read()
                        if bootstrap:
                            if observed is not None:
                                raise PartitionCheckpointHold("checkpoint witness scope already advanced")
                        elif observed!=before:
                            raise PartitionCheckpointHold("checkpoint witness mismatch: rollback or interrupted commit")
                    yield db
                # Local SQLite commit has completed. Advance the independent
                # witness while retaining the cross-process lock. A crash here
                # leaves the DB ahead and recovery must HOLD; a lost response
                # after successful CAS is recoverable by a fresh signed read.
                if self.witness is not None and write:
                    after=self._witness_head(db)
                    if after!=before:
                        try:
                            self.witness.advance(self._identity_sha256,before,after)
                            if self._witness_read()!=after:
                                raise PartitionCheckpointHold("checkpoint witness readback mismatch")
                        except Exception as exc:
                            raise PartitionCheckpointHold("checkpoint witness advance unavailable") from exc
            except (OSError,sqlite3.Error) as exc:
                raise PartitionCheckpointHold("checkpoint transaction rejected or unavailable") from exc
            finally:
                if db is not None:db.close()
                if lock_fd is not None:os.close(lock_fd)

    def _witness_read(self):
        try:return self.witness.read(self._identity_sha256)
        except Exception as exc:
            raise PartitionCheckpointHold("checkpoint witness unavailable or unauthenticated") from exc

    def _witness_head(self,db):
        row=db.execute("SELECT sequence,checksum FROM events ORDER BY sequence DESC LIMIT 1").fetchone()
        if row is None:raise PartitionCheckpointHold("checkpoint witness head missing")
        return {"sequence":row[0],"checksum":row[1]}

    @staticmethod
    def _transition_allowed(task_id,old,new):
        if task_id==_INVOCATION:
            return old is None and new=="running" or old=="running" and new in ("verified","hold")
        allowed={
            None:{"not_started"},
            "not_started":{"in_flight","not_dispatched"},
            "not_dispatched":{"in_flight"},
            "in_flight":{"not_dispatched","ambiguous","terminal_received"},
            "terminal_received":{"verified","rejected"},
        }
        return new in allowed.get(old,set())

    def _events(self,db,*,require_inventory=True):
        rows=db.execute(
            "SELECT sequence,task_id,state,payload,created_at_ms,previous_hash,checksum "
            "FROM events ORDER BY sequence"
        ).fetchall()
        previous="0"*64;last_time=0;states={};refusal_receipts=set();refusal_certificate_ids=set()
        for expected_seq,row in enumerate(rows,1):
            seq,task_id,state,payload_raw,created,prev,checksum=row
            try:payload=json.loads(payload_raw)
            except Exception as exc:raise PartitionCheckpointHold("checkpoint event JSON corruption") from exc
            if (_canonical(payload)!=payload_raw or type(seq) is not int or seq!=expected_seq
                or not isinstance(task_id,str) or task_id not in self.identity["task_ids"]+[_INVOCATION]
                or not isinstance(state,str) or type(created) is not int or created<=0 or created<last_time
                or prev!=previous or not isinstance(checksum,str) or not _SHA.fullmatch(checksum)):
                raise PartitionCheckpointHold("checkpoint event envelope corruption")
            unsigned={"sequence":seq,"task_id":task_id,"state":state,"payload":payload,
                "created_at_ms":created,"previous_hash":prev}
            calculated=_sha(_canonical(unsigned))
            if calculated!=checksum:raise PartitionCheckpointHold("checkpoint hash-chain corruption")
            old=states.get(task_id,{}).get("state")
            if not self._transition_allowed(task_id,old,state):
                raise PartitionCheckpointHold("checkpoint transition corruption")
            if not self._valid_payload(task_id,state,payload):
                raise PartitionCheckpointHold("checkpoint event payload corruption")
            self._validate_history_link(states,task_id,state,payload)
            if state=="not_dispatched":
                if "receipt_id" in payload:
                    if payload["receipt_id"] in refusal_receipts:
                        raise PartitionCheckpointHold("duplicate pre-dispatch receipt in checkpoint")
                    refusal_receipts.add(payload["receipt_id"])
                if "refusal_certificate" in payload:
                    cert_id=payload["refusal_certificate"]["body"].get("certificate_id")
                    if cert_id in refusal_certificate_ids:
                        raise PartitionCheckpointHold("duplicate broker refusal certificate in checkpoint")
                    refusal_certificate_ids.add(cert_id)
            if task_id!=_INVOCATION and states.get(_INVOCATION,{}).get("state")!="running":
                raise PartitionCheckpointHold("fragment event after invocation finalization")
            states[task_id]={"state":state,"payload":payload,"sequence":seq,"checksum":checksum}
            previous=checksum;last_time=created
        if _INVOCATION not in states or (require_inventory and
            set(states)!=set(self.identity["task_ids"]+[_INVOCATION])):
            raise PartitionCheckpointHold("checkpoint task inventory incomplete")
        if states[_INVOCATION]["state"] not in ("running","verified","hold"):
            raise PartitionCheckpointHold("invalid invocation checkpoint state")
        for task_id,spec in zip(self.identity["task_ids"],self.identity["fragments"]):
            task_rows=self._task_events(rows,task_id)
            if not task_rows:
                if require_inventory:raise PartitionCheckpointHold("checkpoint task event missing")
                continue
            payload=json.loads(task_rows[0][3])
            if payload!={"prompt_sha256":spec["prompt_sha256"],
                "token_sequence_sha256":spec["token_sequence_sha256"],
                "fragment_sha256":spec["fragment_sha256"]}:
                raise PartitionCheckpointHold("checkpoint fragment identity changed")
        return states,None

    def _validate_history_link(self,states,task_id,state,payload):
        """Enforce cross-event semantics on both replay and new writes."""
        prior=states.get(task_id,{})
        if state=="not_dispatched":
            if self.witness is not None:
                in_flight=prior.get("state")=="in_flight"
                if ("refusal_certificate" in payload)!=in_flight:
                    raise PartitionCheckpointHold("witnessed intent requires authenticated attempt-bound refusal; hold")
                if in_flight:
                    attempt=prior.get("payload",{})
                    expected={"attempt_id":attempt.get("attempt_id"),
                        "request_sha256":attempt.get("request_sha256"),
                        "plan_sha256":self.identity["plan_sha256"],
                        "task_id":task_id,"profile_id":self.identity["profile_id"]}
                    try:
                        self.broker_refusal_verifier.verify(
                            payload["refusal_certificate"],expected=expected)
                    except Exception as exc:
                        raise PartitionCheckpointHold("broker refusal certificate authentication failed") from exc
            else:
                # A local preflight refusal can only precede dispatch. Once an
                # intent is durable, a receipt is mandatory to clear the fence.
                if ("receipt_id" in payload)!=(prior.get("state")=="in_flight"):
                    raise PartitionCheckpointHold("broker refusal receipt required after intent")
        if task_id==_INVOCATION and state in ("verified","hold"):
            fragment_states=[states.get(t,{}).get("state") for t in self.identity["task_ids"]]
            if (any(v not in ("verified","rejected") for v in fragment_states)
                or state=="verified" and any(v!="verified" for v in fragment_states)):
                raise PartitionCheckpointHold("checkpoint aggregate history corruption")
        if task_id!=_INVOCATION and state=="verified":
            terminal=prior.get("payload",{})
            if (prior.get("state")!="terminal_received"
                or payload["answer_sha256"]!=_sha(terminal["answer"])
                or any(payload[k]!=terminal[k] for k in
                    ("slot_receipt","completion_tokens","prompt_tokens"))):
                raise PartitionCheckpointHold("checkpoint verified terminal binding corruption")
            for other,record in states.items():
                if other==task_id or record["state"]!="verified":continue
                existing=record["payload"]
                if (existing["slot_receipt"]==payload["slot_receipt"]
                    or existing["review"]["receipt_id"]==payload["review"]["receipt_id"]):
                    raise PartitionCheckpointHold("checkpoint verified receipt uniqueness corruption")

    def _valid_payload(self,task_id,state,payload):
        if not isinstance(payload,dict):return False
        if task_id==_INVOCATION:
            if state=="running":return payload=={"plan_sha256":self.identity["plan_sha256"]}
            return (set(payload)=={"aggregate_sha256","delivery_sha256"}
                and isinstance(payload.get("aggregate_sha256"),str) and _SHA.fullmatch(payload["aggregate_sha256"])
                and isinstance(payload.get("delivery_sha256"),str) and _SHA.fullmatch(payload["delivery_sha256"]))
        if state=="not_started":
            spec=next((x for x in self.identity["fragments"] if x["task_id"]==task_id),None)
            return spec is not None and payload=={"prompt_sha256":spec["prompt_sha256"],
                "token_sequence_sha256":spec["token_sequence_sha256"],"fragment_sha256":spec["fragment_sha256"]}
        if state=="in_flight":
            if self.witness is not None:
                return (set(payload)=={"plan_sha256","attempt_id","request_sha256"}
                    and payload.get("plan_sha256")==self.identity["plan_sha256"]
                    and isinstance(payload.get("attempt_id"),str)
                    and re.fullmatch(r"[0-9a-f]{32}",payload["attempt_id"])
                    and isinstance(payload.get("request_sha256"),str)
                    and _SHA.fullmatch(payload["request_sha256"]))
            return payload=={"plan_sha256":self.identity["plan_sha256"]}
        if state in ("not_dispatched","ambiguous","rejected"):
            keys=set(payload)
            if self.witness is not None and state=="not_dispatched":
                if keys not in ({"reason"},{"reason","refusal_certificate"}):return False
                if "refusal_certificate" in payload:
                    cert=payload["refusal_certificate"]
                    if (not isinstance(cert,dict) or set(cert)!={"body","signature"}
                        or not isinstance(cert.get("body"),dict)
                        or not isinstance(cert.get("signature"),str)):return False
                return isinstance(payload.get("reason"),str) and 0<len(payload["reason"])<=128
            return (keys in ({"reason"},{"reason","receipt_id"})
                and isinstance(payload.get("reason"),str) and 0<len(payload["reason"])<=128
                and ("receipt_id" not in payload or
                    isinstance(payload.get("receipt_id"),str)
                    and re.fullmatch(r"[A-Za-z0-9_.:-]{16,256}",payload["receipt_id"])))
        if state=="terminal_received":
            try:
                completion=Completion(**payload)
                spec=next(x for x in self.identity["fragments"] if x["task_id"]==task_id)
                return (asdict(completion)==payload and completion.task_id==task_id
                    and completion.profile_id==self.identity["profile_id"]
                    and completion.terminal is True and completion.finish_reason=="stop"
                    and isinstance(completion.slot_receipt,str)
                    and re.fullmatch(r"[A-Za-z0-9_.:-]{16,256}",completion.slot_receipt)
                    and type(completion.prompt_tokens) is int and completion.prompt_tokens>0
                    and type(completion.completion_tokens) is int
                    and 0<completion.completion_tokens<=spec["output_tokens"]
                    and type(completion.reasoning_tokens) is int and completion.reasoning_tokens==0
                    and isinstance(completion.answer,str) and 0<len(completion.answer.encode())<=1024*1024)
            except Exception:return False
        if state=="verified":
            if set(payload)!={"answer_sha256","result","review","slot_receipt","completion_tokens","prompt_tokens"}:
                return False
            review=payload.get("review")
            spec=next((x for x in self.identity["fragments"] if x["task_id"]==task_id),None)
            return (spec is not None
                and isinstance(payload.get("answer_sha256"),str) and _SHA.fullmatch(payload["answer_sha256"])
                and isinstance(payload.get("result"),dict)
                and isinstance(review,dict)
                and set(review)=={"contract_sha256","plan_sha256","fragment_sha256","prompt_sha256",
                    "answer_sha256","reviewer_id","receipt_id","passed"}
                and review.get("passed") is True
                and all(isinstance(review.get(k),str) and _SHA.fullmatch(review[k]) for k in
                    ("contract_sha256","plan_sha256","fragment_sha256","prompt_sha256","answer_sha256"))
                and isinstance(review.get("reviewer_id"),str) and 1<=len(review["reviewer_id"])<=128
                and isinstance(review.get("receipt_id"),str) and 1<=len(review["receipt_id"])<=256
                and review["answer_sha256"]==payload["answer_sha256"]
                and review["contract_sha256"]==self.identity["contract_sha256"]
                and review["plan_sha256"]==self.identity["plan_sha256"]
                and review["fragment_sha256"]==spec["fragment_sha256"]
                and review["prompt_sha256"]==spec["prompt_sha256"]
                and len(review["reviewer_id"])<=128 and len(review["receipt_id"])<=256
                and isinstance(payload.get("slot_receipt"),str)
                and re.fullmatch(r"[A-Za-z0-9_.:-]{16,256}",payload["slot_receipt"])
                and type(payload.get("prompt_tokens")) is int and payload["prompt_tokens"]>0
                and payload["prompt_tokens"]<=self.identity["context_limit"]
                and type(payload.get("completion_tokens")) is int
                and 0<payload["completion_tokens"]<=spec["output_tokens"])
        return False

    @staticmethod
    def _task_events(rows,task_id):
        return [r for r in rows if r[1]==task_id]

    def _verify(self,db):
        row=db.execute("SELECT body FROM identity WHERE id=1").fetchone()
        if row is None or row[0]!=_canonical(self.identity):
            raise PartitionCheckpointHold("checkpoint invocation identity mismatch")
        self._events(db)

    def _append(self,db,task_id,state,payload,*,expected):
        rows=db.execute(
            "SELECT sequence,task_id,state,payload,created_at_ms,previous_hash,checksum "
            "FROM events ORDER BY sequence"
        ).fetchall()
        states,_=self._events(db,require_inventory=False) if rows else ({},[])
        old=states.get(task_id,{}).get("state")
        if task_id!=_INVOCATION and states.get(_INVOCATION,{}).get("state")!="running":
            raise PartitionCheckpointHold("invocation is no longer running")
        if (old!=expected or not self._transition_allowed(task_id,old,state)
            or not self._valid_payload(task_id,state,payload)):
            raise PartitionCheckpointHold("checkpoint state transition refused")
        self._validate_history_link(states,task_id,state,payload)
        if state=="not_dispatched":
            prior=db.execute("SELECT payload FROM events WHERE state='not_dispatched'").fetchall()
            if "receipt_id" in payload and any(
                    json.loads(raw).get("receipt_id")==payload["receipt_id"] for (raw,) in prior):
                raise PartitionCheckpointHold("pre-dispatch receipt already used")
            if "refusal_certificate" in payload:
                cert_id=payload["refusal_certificate"]["body"].get("certificate_id")
                if any(json.loads(raw).get("refusal_certificate",{}).get("body",{}).get(
                        "certificate_id")==cert_id for (raw,) in prior):
                    raise PartitionCheckpointHold("broker refusal certificate already used")
        created=self.clock_ms()
        if type(created) is not int or created<=0 or (rows and created<rows[-1][4]):
            raise PartitionCheckpointHold("checkpoint clock unavailable")
        previous=rows[-1][6] if rows else "0"*64
        seq=len(rows)+1
        unsigned={"sequence":seq,"task_id":task_id,"state":state,
            "payload":payload,"created_at_ms":created,"previous_hash":previous}
        checksum=_sha(_canonical(unsigned))
        raw=_canonical(payload)
        if len(raw)>_MAX_DB_EVENT:raise PartitionCheckpointHold("checkpoint event too large")
        db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?)",
            (seq,task_id,state,raw,created,previous,checksum))
        return {"sequence":seq,"task_id":task_id,"state":state,"payload":payload,"checksum":checksum}

    def snapshot(self):
        with self._db() as db:
            self._verify(db)
            states,_=self._events(db)
            return states

    def has_event_head(self, sequence, checksum):
        """Verify a witnessed event-chain prefix remains in the current history."""
        if (type(sequence) is not int or sequence < 1
                or not isinstance(checksum, str) or not _SHA.fullmatch(checksum)):
            return False
        with self._db() as db:
            self._verify(db)
            row=db.execute("SELECT checksum FROM events WHERE sequence=?",(sequence,)).fetchone()
            return row is not None and row[0]==checksum

    def invocation_state(self):
        return self.snapshot()[_INVOCATION]["state"]

    def transition(self,task_id,state,payload,*,expected):
        if task_id not in self.identity["task_ids"] or not isinstance(payload,dict):
            raise PartitionCheckpointHold("unknown checkpoint fragment")
        with self._db(write=True) as db:
            self._verify(db)
            return self._append(db,task_id,state,payload,expected=expected)

    def mark_in_flight(self,task_id,*,attempt_id=None,request_sha256=None):
        payload={"plan_sha256":self.identity["plan_sha256"]}
        if self.witness is not None:
            payload.update({"attempt_id":attempt_id,"request_sha256":request_sha256})
        states=self.snapshot();old=states[task_id]["state"]
        return self.transition(task_id,"in_flight",payload,expected=old)

    def mark_not_dispatched(self,task_id,reason,*,receipt_id=None,refusal_certificate=None):
        if not isinstance(reason,str) or not reason or len(reason)>128:reason="pre_dispatch_refusal"
        payload={"reason":reason}
        if self.witness is not None:
            if refusal_certificate is not None:payload["refusal_certificate"]=refusal_certificate
        elif receipt_id is not None:
            payload["receipt_id"]=receipt_id
        states=self.snapshot();old=states[task_id]["state"]
        return self.transition(task_id,"not_dispatched",payload,expected=old)

    def used_pre_dispatch_receipts(self):
        with self._db() as db:
            self._verify(db)
            rows=db.execute("SELECT payload FROM events WHERE state='not_dispatched'").fetchall()
            return {value["receipt_id"] for (raw,) in rows
                if "receipt_id" in (value:=json.loads(raw))}

    def mark_ambiguous(self,task_id,reason):
        if not isinstance(reason,str) or not reason or len(reason)>128:reason="ambiguous_transport"
        return self.transition(task_id,"ambiguous",{"reason":reason},expected="in_flight")

    def mark_terminal(self,task_id,completion):
        if not isinstance(completion,Completion):
            raise PartitionCheckpointHold("terminal completion type mismatch")
        payload=asdict(completion)
        if (not isinstance(payload.get("answer"),str) or len(payload["answer"].encode())>1024*1024
            or payload.get("task_id")!=task_id):
            raise PartitionCheckpointHold("terminal completion invalid")
        return self.transition(task_id,"terminal_received",payload,expected="in_flight")

    def mark_verified(self,task_id,completion,parsed,answer_sha,review):
        if not isinstance(completion,Completion) or not isinstance(parsed,dict):
            raise PartitionCheckpointHold("verified fragment payload invalid")
        if not isinstance(answer_sha,str) or answer_sha!=_sha(completion.answer):
            raise PartitionCheckpointHold("verified answer digest mismatch")
        if self.load_completion(task_id)!=completion:
            raise PartitionCheckpointHold("verified completion differs from durable terminal receipt")
        if not isinstance(review,dict) or not _SHA.fullmatch(answer_sha):
            raise PartitionCheckpointHold("verified fragment review invalid")
        return self.transition(task_id,"verified",{
            "answer_sha256":answer_sha,"result":parsed,"review":review,
            "slot_receipt":completion.slot_receipt,
            "completion_tokens":completion.completion_tokens,
            "prompt_tokens":completion.prompt_tokens},expected="terminal_received")

    def mark_rejected(self,task_id,reason):
        if not isinstance(reason,str) or not reason or len(reason)>128:reason="fragment_rejected"
        return self.transition(task_id,"rejected",{"reason":reason},expected="terminal_received")

    def finalize(self,status,aggregate_sha256,delivery_sha256):
        if (status not in ("verified","hold") or not isinstance(aggregate_sha256,str)
            or not _SHA.fullmatch(aggregate_sha256) or not isinstance(delivery_sha256,str)
            or not _SHA.fullmatch(delivery_sha256)):
            raise PartitionCheckpointHold("invalid aggregate checkpoint")
        with self._db(write=True) as db:
            self._verify(db)
            states,_=self._events(db)
            current=states[_INVOCATION]["state"]
            if current!="running":raise PartitionCheckpointHold("invocation already finalized")
            fragment_states=[states[t]["state"] for t in self.identity["task_ids"]]
            if any(s not in ("verified","rejected") for s in fragment_states):
                raise PartitionCheckpointHold("unresolved fragment prevents finalization")
            if status=="verified" and not all(s=="verified" for s in fragment_states):
                raise PartitionCheckpointHold("verified aggregate has rejected fragments")
            return self._append(db,_INVOCATION,status,{
                "aggregate_sha256":aggregate_sha256,"delivery_sha256":delivery_sha256},
                expected="running")

    def load_final(self):
        states=self.snapshot()
        row=states[_INVOCATION]
        if row["state"] not in ("verified","hold"):
            return None
        return {"status":row["state"],**row["payload"]}

    def load_completion(self,task_id):
        with self._db() as db:
            self._verify(db)
            states,_=self._events(db)
            current=states[task_id]
            if current["state"] not in ("terminal_received","verified","rejected"):
                return None
            rows=db.execute(
                "SELECT sequence,task_id,state,payload,created_at_ms,previous_hash,checksum "
                "FROM events WHERE task_id=? ORDER BY sequence",(task_id,)
            ).fetchall()
        for row in reversed(rows):
            if row[2]=="terminal_received":
                try:return Completion(**json.loads(row[3]))
                except Exception as exc:raise PartitionCheckpointHold("stored terminal receipt unavailable") from exc
        return None

    def load_verified(self,task_id):
        states=self.snapshot();current=states[task_id]
        if current["state"]!="verified":return None
        payload=current["payload"]
        completion=self.load_completion(task_id)
        if completion is None:raise PartitionCheckpointHold("verified fragment lost terminal receipt")
        return completion,payload
