"""Durable task-wide inference accounting, not a slot grant.

Reserve worst-case prompt + output tokens before dispatch. A missing terminal
receipt (including process death) never frees a reservation. Only authenticated
broker completions may settle at actual usage. The owner must reuse the same
private ledger for every continuation and inference lane of the task.
"""
from dataclasses import dataclass, asdict
import hashlib
import json
import time
import os
from pathlib import Path
import re
import sqlite3
import stat
from uuid import uuid4

from .heavy_agent_supervisor import Completion

_SHA=re.compile(r"[0-9a-f]{64}")

class BudgetHold(RuntimeError):
    pass

@dataclass(frozen=True)
class BudgetPin:
    contract_sha256: str
    max_tokens: int
    max_calls: int

    def __post_init__(self):
        if (not isinstance(self.contract_sha256,str) or not _SHA.fullmatch(self.contract_sha256)
            or type(self.max_tokens) is not int or not 1<=self.max_tokens<=10**9
            or type(self.max_calls) is not int or not 1<=self.max_calls<=100000):
            raise ValueError("invalid inference budget")

class Budget:
    def __init__(self,directory,pin,*,initialize=False,expected_identity=None):
        root=Path(directory)
        if not root.is_absolute() or root.is_symlink():
            raise BudgetHold("private absolute directory required")
        st=root.stat()
        if not root.is_dir() or st.st_uid!=os.geteuid() or st.st_mode&0o077:
            raise BudgetHold("unsafe budget custody")
        self.path=root/"inference-budget.sqlite3"
        self.pin=pin
        self._identity=None
        if not isinstance(pin,BudgetPin) or type(initialize) is not bool or (initialize and expected_identity is not None):
            raise BudgetHold("invalid budget open policy")
        if initialize:
            fd=os.open(self.path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            os.close(fd)
            with self._connection() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("CREATE TABLE identity (id INTEGER PRIMARY KEY CHECK(id=1), contract TEXT NOT NULL, max_tokens INTEGER NOT NULL, max_calls INTEGER NOT NULL, ledger_id TEXT NOT NULL)")
                conn.execute("INSERT INTO identity VALUES(1,?,?,?,?)",(pin.contract_sha256,pin.max_tokens,pin.max_calls,uuid4().hex))
                conn.execute("""CREATE TABLE reservations (
                    id TEXT PRIMARY KEY, task TEXT NOT NULL, profile TEXT NOT NULL,
                    prompt INTEGER NOT NULL, output INTEGER NOT NULL, work_sha256 TEXT NOT NULL, profile_sha256 TEXT NOT NULL,
                    charged INTEGER NOT NULL, receipt TEXT UNIQUE,
                    completion INTEGER, reasoning INTEGER, answer_sha256 TEXT,
                    elapsed_ms INTEGER, settled_at_ms INTEGER, delivery_sha256 TEXT,
                    reserved_at_ms INTEGER NOT NULL, credited_at_ms INTEGER,
                    state TEXT NOT NULL CHECK(state IN ('reserved','settled','uncertain')))""")
            dfd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:os.fsync(dfd)
            finally:os.close(dfd)
        with self._connection() as conn:
            self._identity=self._check(conn)
            if expected_identity is not None and expected_identity!=self._identity:
                raise BudgetHold("budget ledger replaced")

    @property
    def identity(self):
        with self._connection() as conn:
            return self._check(conn)

    def _connection(self):
        from contextlib import contextmanager
        from urllib.parse import quote
        @contextmanager
        def opened():
            try:
                st=self.path.lstat()
                if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid() or st.st_mode&0o077 or st.st_nlink!=1:
                    raise BudgetHold("unsafe budget file")
                conn=sqlite3.connect("file:"+quote(str(self.path),safe="/")+"?mode=rw",uri=True,timeout=5)
            except (OSError,sqlite3.Error) as exc:
                raise BudgetHold("budget unavailable") from exc
            try:
                conn.execute("PRAGMA synchronous=FULL")
                current=self.path.lstat()
                if (current.st_dev,current.st_ino)!=(st.st_dev,st.st_ino):
                    raise BudgetHold("budget replaced during open")
                if self._identity is not None and self._identity[1:]!=(st.st_dev,st.st_ino):
                    raise BudgetHold("budget file identity changed")
                with conn:yield conn
            except sqlite3.Error as exc:
                raise BudgetHold("budget transaction rejected") from exc
            finally:conn.close()
        return opened()

    def _check(self,c):
        row=c.execute("SELECT contract,max_tokens,max_calls,ledger_id FROM identity WHERE id=1").fetchone()
        if (row is None or row[:3]!=(self.pin.contract_sha256,self.pin.max_tokens,self.pin.max_calls)
            or not isinstance(row[3],str) or not re.fullmatch(r"[0-9a-f]{32}",row[3])):
            raise BudgetHold("budget identity changed")
        st=self.path.lstat()
        actual=(row[3],st.st_dev,st.st_ino)
        if self._identity is not None and actual!=self._identity:
            raise BudgetHold("budget ledger replaced")
        return actual

    @staticmethod
    def _fingerprints(profile,planned):
        def digest(value):
            return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),
                ensure_ascii=False,allow_nan=False).encode()).hexdigest()
        try:
            return digest(asdict(planned)),digest(asdict(profile))
        except (ValueError,TypeError,AttributeError) as exc:
            raise BudgetHold("invalid reservation identity") from exc

    def _usage(self,c):
        return c.execute("SELECT COUNT(*),COALESCE(SUM(charged),0) FROM reservations").fetchone()

    def reserve(self,profile,planned):
        prompt=planned.prompt_tokens
        output=planned.work.output_tokens
        if (type(prompt) is not int or not 1<=prompt<=10**7
            or type(output) is not int or not 1<=output<=32768):
            raise BudgetHold("invalid token reservation")
        work_sha,profile_sha=self._fingerprints(profile,planned)
        rid=uuid4().hex
        with self._connection() as c:
            c.execute("BEGIN IMMEDIATE")
            self._check(c)
            calls,used=self._usage(c)
            if calls>=self.pin.max_calls or used+prompt+output>self.pin.max_tokens:
                raise BudgetHold("task inference budget exhausted")
            c.execute("INSERT INTO reservations(id,task,profile,prompt,output,work_sha256,profile_sha256,charged,receipt,state,reserved_at_ms) VALUES(?,?,?,?,?,?,?,?,NULL,'reserved',?)",
                      (rid,planned.work.task_id,profile.profile_id,prompt,output,work_sha,profile_sha,prompt+output,int(time.time()*1000)))
        return rid

    def uncertain(self,rid):
        with self._connection() as c:
            c.execute("BEGIN IMMEDIATE")
            self._check(c)
            c.execute("UPDATE reservations SET state='uncertain' WHERE id=? AND state='reserved'",(rid,))

    def settle(self,rid,profile,planned,result,*,elapsed_ms=None):
        if ((elapsed_ms is not None and (type(elapsed_ms) is not int or not 0<=elapsed_ms<=86400000))
            or not isinstance(result,Completion) or result.terminal is not True
            or result.task_id!=planned.work.task_id or result.profile_id!=profile.profile_id
            or result.model!=profile.model or result.finish_reason!="stop"
            or type(result.prompt_tokens) is not int or result.prompt_tokens!=planned.prompt_tokens
            or type(result.completion_tokens) is not int
            or not 0<result.completion_tokens<=planned.work.output_tokens
            or type(result.reasoning_tokens) is not int
            or not 0<=result.reasoning_tokens<result.completion_tokens
            or (profile.reasoning_mode=="strict" and result.reasoning_tokens!=0)
            or not isinstance(result.answer,str) or not result.answer.strip()
            or len(result.answer.encode("utf-8"))>1024*1024
            or not isinstance(result.slot_receipt,str) or not result.slot_receipt.strip()):
            raise BudgetHold("untrusted budget settlement")
        work_sha,profile_sha=self._fingerprints(profile,planned)
        with self._connection() as c:
            c.execute("BEGIN IMMEDIATE")
            self._check(c)
            count=c.execute("""UPDATE reservations SET charged=?,receipt=?,state='settled',completion=?,reasoning=?,answer_sha256=?,elapsed_ms=?,settled_at_ms=?
                WHERE id=? AND state='reserved' AND task=? AND profile=? AND prompt=? AND output=? AND work_sha256=? AND profile_sha256=?""",
                (result.prompt_tokens+result.completion_tokens,result.slot_receipt,result.completion_tokens,
                 result.reasoning_tokens,hashlib.sha256(result.answer.encode("utf-8")).hexdigest(),
                 elapsed_ms,int(time.time()*1000),rid,
                 planned.work.task_id,profile.profile_id,planned.prompt_tokens,planned.work.output_tokens,work_sha,profile_sha)).rowcount
            if count!=1:raise BudgetHold("reservation mismatch or replay")

    def snapshot(self):
        with self._connection() as c:
            c.execute("BEGIN")
            self._check(c)
            calls,charged=self._usage(c)
            counts=dict(c.execute("SELECT state,COUNT(*) FROM reservations GROUP BY state"))
            return {"calls":calls,"charged_tokens":charged,"remaining_tokens":self.pin.max_tokens-charged,
                    "remaining_calls":self.pin.max_calls-calls,"states":counts}

    def link_verified_delivery(self,contract,store,sha):
        """Credit only exact settled calls in a trusted, verified delivery.

        All sections must match in one transaction. Replaying the same
        delivery is idempotent. A different bundle cannot credit the same
        receipt twice. The coordinator owns the independent review callbacks.
        """
        if contract.fingerprint!=self.pin.contract_sha256:
            raise BudgetHold("delivery contract mismatch")
        bundle=store._load(sha)
        if (bundle.get("schema")!="heavy-delivery.v1"
            or bundle.get("contract_sha256")!=contract.fingerprint
            or bundle.get("status")!="verified"
            or bundle.get("admission_granted") is not False
            or not isinstance(bundle.get("contract_gate"),dict)
            or bundle["contract_gate"].get("status")!="verified"):
            raise BudgetHold("verified delivery required")
        try:
            reqs=bundle["requirements"]
            sections=bundle["sections"]
            workers=bundle["execution"]["workers"]
            required={r.requirement_id for r in contract.requirements}
            tasks={r["task_id"] for r in reqs}
            if ({r["requirement_id"] for r in reqs}!=required or len(reqs)!=len(required)
                or not all(r["status"]=="verified" and r["receipt_id"] for r in reqs)
                or not tasks or {r["task_id"] for r in sections}!=tasks
                or {r["task_id"] for r in workers}!=tasks
                or len(sections)!=len(tasks) or len(workers)!=len(tasks)):
                raise BudgetHold("incomplete delivery coverage")
            by_task={r["task_id"]:r for r in workers}
            if len({r["slot_receipt"] for r in sections})!=len(sections):
                raise BudgetHold("duplicate delivery receipt")
            with self._connection() as c:
                c.execute("BEGIN IMMEDIATE")
                self._check(c)
                for section in sections:
                    worker=by_task[section["task_id"]]
                    answer_sha=hashlib.sha256(section["answer"].encode("utf-8")).hexdigest()
                    if (answer_sha!=section["answer_sha256"] or section["slot_receipt"]!=worker["slot_receipt"]
                        or worker["status"] not in ("verified","unverified")):
                        raise BudgetHold("delivery answer or receipt mismatch")
                    row=c.execute("""SELECT task,prompt,completion,reasoning,answer_sha256,delivery_sha256
                        FROM reservations WHERE receipt=? AND state='settled'""",(section["slot_receipt"],)).fetchone()
                    expected=(section["task_id"],worker["prompt_tokens"],worker["completion_tokens"],
                              worker["reasoning_tokens"],answer_sha)
                    if row is None or row[:5]!=expected or row[5] not in (None,sha):
                        raise BudgetHold("unmatched or already credited receipt")
                    c.execute("UPDATE reservations SET delivery_sha256=?,credited_at_ms=COALESCE(credited_at_ms,?) WHERE receipt=?",
                              (sha,int(time.time()*1000),section["slot_receipt"]))
        except (KeyError,TypeError,AttributeError,UnicodeError) as exc:
            raise BudgetHold("malformed verified delivery") from exc

    def usage_report(self):
        """Separate exact settled usage, conservative charges and credited work.

        Summed call latency is not elapsed wall time for concurrent workers.
        Unresolved charges are upper bounds, never measured token usage.
        """
        with self._connection() as c:
            c.execute("BEGIN")
            identity=self._check(c)
            rows=c.execute("""SELECT profile_sha256,state,COUNT(*),SUM(charged),
                SUM(CASE WHEN state='settled' THEN prompt ELSE 0 END),
                COALESCE(SUM(completion),0),COALESCE(SUM(reasoning),0),
                COALESCE(SUM(elapsed_ms),0),COUNT(elapsed_ms),
                SUM(CASE WHEN delivery_sha256 IS NOT NULL THEN 1 ELSE 0 END),
                SUM(CASE WHEN delivery_sha256 IS NOT NULL THEN completion-reasoning ELSE 0 END)
                FROM reservations GROUP BY profile_sha256,state ORDER BY profile_sha256,state""").fetchall()
        keys=("profile_sha256","state","calls","charged_tokens","measured_prompt_tokens",
              "measured_completion_tokens","measured_reasoning_tokens","summed_call_elapsed_ms",
              "timed_calls","verified_delivery_calls","verified_final_tokens")
        reports=[dict(zip(keys,row)) for row in rows]
        return {"schema":"heavy-usage.v1","contract_sha256":self.pin.contract_sha256,
                "ledger_id":identity[0],"profiles":reports,
                "charged_tokens":sum(r["charged_tokens"] for r in reports),
                "unresolved_reserved_tokens":sum(r["charged_tokens"] for r in reports if r["state"]!="settled"),
                "measured_prompt_tokens":sum(r["measured_prompt_tokens"] for r in reports),
                "measured_completion_tokens":sum(r["measured_completion_tokens"] for r in reports),
                "measured_reasoning_tokens":sum(r["measured_reasoning_tokens"] for r in reports),
                "verified_delivery_calls":sum(r["verified_delivery_calls"] for r in reports),
                "verified_final_tokens":sum(r["verified_final_tokens"] for r in reports),
                "admission_granted":False}

    def export_usage(self,*,limit=100000):
        """Complete, bounded snapshot; no prompts, answers or raw receipts.

        Export the full ledger so a fleet collector can detect duplicate
        receipts even outside its reporting window. Never silently truncate.
        Source authentication and node attribution belong to the owner.
        """
        if type(limit) is not int or not 1<=limit<=100000:
            raise BudgetHold("invalid export limit")
        with self._connection() as c:
            c.execute("BEGIN")
            identity=self._check(c)
            rows=c.execute("""SELECT id,profile_sha256,state,prompt,output,charged,
                completion,reasoning,receipt,elapsed_ms,reserved_at_ms,settled_at_ms,
                credited_at_ms,delivery_sha256 FROM reservations ORDER BY id LIMIT ?""",
                (limit+1,)).fetchall()
            observed=int(time.time()*1000)
        if len(rows)>limit:raise BudgetHold("complete usage export exceeds limit")
        keys=("reservation_id","profile_sha256","state","prompt","output_cap","charged",
              "completion","reasoning","receipt_sha256","elapsed_ms","reserved_at_ms",
              "settled_at_ms","credited_at_ms","delivery_sha256")
        records=[]
        for row in rows:
            record=dict(zip(keys,row))
            receipt=record["receipt_sha256"]
            record["receipt_sha256"]=hashlib.sha256(receipt.encode()).hexdigest() if receipt is not None else None
            records.append(record)
        return {"schema":"heavy-usage-export.v1","ledger_id":identity[0],
                "contract_sha256":self.pin.contract_sha256,"observed_at_ms":observed,
                "records":records,"admission_granted":False}

    def wrap(self,broker):
        """Broker must be owner-mediated and enforce the reserved output cap."""
        def dispatch(profile,planned,deadline):
            if time.monotonic()>=deadline:raise BudgetHold("budget dispatch deadline exhausted")
            rid=self.reserve(profile,planned)
            try:
                if time.monotonic()>=deadline:raise BudgetHold("budget dispatch deadline exhausted")
                began=time.monotonic()
                result=broker(profile,planned,deadline)
                self.settle(rid,profile,planned,result,elapsed_ms=int((time.monotonic()-began)*1000))
                return result
            except BaseException:
                self.uncertain(rid)
                raise
        return dispatch
