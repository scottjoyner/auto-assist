"""Lossless specialist deliverables outside the short mobile response envelope.

Only a trusted coordinator supplies supervisor results and independent
requirement checks. A model's claim of completion is never an acceptance
receipt. Storage is local, private and content-addressed. Reads require an
owner-mediated authorization transaction; publication authority is enforced
by the graph workflow before a bundle is committed.
"""
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from .heavy_agent_context import Assignment

_SHA=re.compile(r"[0-9a-f]{64}")
_MAX=18*1024*1024

class DeliveryHold(ValueError):
    pass

def _digest(raw):
    return hashlib.sha256(raw).hexdigest()

def _encode(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),
                      ensure_ascii=False,allow_nan=False).encode("utf-8")

@dataclass(frozen=True)
class Review:
    contract_sha256: str
    requirement_id: str
    task_id: str
    answer_sha256: str
    receipt_id: str
    passed: bool

def validate_assignments(contract, assignments):
    """Reject gaps or overlapping primary work before any inference."""
    assignments=tuple(assignments)
    reqs={r.requirement_id:r for r in contract.requirements}
    expected={}
    owners={}
    if not 1<=len(assignments)<=16:
        raise DeliveryHold("invalid assignments")
    for a in assignments:
        if (not isinstance(a,Assignment) or not isinstance(a.task_id,str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}",a.task_id)
            or a.task_id in expected or not isinstance(a.requirement_ids,tuple)
            or not a.requirement_ids or not all(isinstance(x,str) for x in a.requirement_ids)
            or len(set(a.requirement_ids))!=len(a.requirement_ids)
            or not set(a.requirement_ids)<=set(reqs)):
            raise DeliveryHold("invalid assignment")
        expected[a.task_id]=a
        for rid in a.requirement_ids:
            if rid in owners:raise DeliveryHold("overlapping primary assignments")
            owners[rid]=a.task_id
    if set(owners)!=set(reqs):
        raise DeliveryHold("unassigned requirements")
    return assignments, expected, reqs

def assemble(contract, assignments, supervisor, verify):
    """Preserve full answers; verify coverage independently, per requirement.

    Supervisor must be the actual owner-mediated supervisor output, not model
    JSON. Independent verify(contract, requirement, assignment, answer, digest)
    returns Review or None. Failed checks cannot mark the bundle complete.
    """
    assignments, expected, reqs = validate_assignments(contract, assignments)
    if not isinstance(supervisor,dict) or not isinstance(supervisor.get("results"),list):
        raise DeliveryHold("trusted supervisor output required")
    rows={}
    used=set()
    for row in supervisor["results"]:
        if (not isinstance(row,dict) or not isinstance(row.get("task_id"),str)
            or row["task_id"] not in expected or row["task_id"] in rows):
            raise DeliveryHold("unexpected or duplicate result")
        receipt=row.get("slot_receipt")
        if receipt is not None:
            if not isinstance(receipt,str) or not receipt.strip() or receipt in used:
                raise DeliveryHold("invalid or duplicate slot receipt")
            used.add(receipt)
        rows[row["task_id"]]=row
    sections=[]
    checks=[]
    for a in assignments:
        row=rows.get(a.task_id,{})
        answer=row.get("answer")
        eligible=row.get("status") in ("verified","unverified")
        if (eligible and isinstance(answer,str) and answer.strip()
            and len(answer.encode("utf-8"))<=1024*1024
            and not re.search(r"<\s*/?\s*(think|analysis|reasoning)\b",answer,re.I)
            and isinstance(row.get("slot_receipt"),str)
            and type(row.get("completion_tokens")) is int
            and 0<row["completion_tokens"]<=a.output_tokens):
            sha=_digest(answer.encode("utf-8"))
            sections.append({"task_id":a.task_id,"answer":answer,
                "answer_sha256":sha,"slot_receipt":row["slot_receipt"]})
        else:
            answer=None
            sha=None
        for rid in a.requirement_ids:
            status="missing" if answer is None else "unverified"
            receipt=None
            if answer is not None:
                try:
                    r=verify(contract,reqs[rid],a,answer,sha)
                    if (isinstance(r,Review) and r.contract_sha256==contract.fingerprint
                        and r.requirement_id==rid and r.task_id==a.task_id
                        and r.answer_sha256==sha and isinstance(r.receipt_id,str)
                        and r.receipt_id.strip() and r.receipt_id not in used
                        and type(r.passed) is bool):
                        used.add(r.receipt_id)
                        receipt=r.receipt_id
                        status="verified" if r.passed else "rejected"
                except Exception:
                    pass
            checks.append({"requirement_id":rid,"task_id":a.task_id,
                "status":status,"receipt_id":receipt})
    return {"schema":"heavy-delivery.v1","contract_sha256":contract.fingerprint,
        "status":"verified" if all(c["status"]=="verified" for c in checks) else "hold",
        "requirements":checks,"sections":sections,"admission_granted":False}

class DeliveryStore:
    def __init__(self,directory):
        self.root=Path(directory)
        if not self.root.is_absolute() or self.root.is_symlink():
            raise DeliveryHold("private absolute directory required")
        st=self.root.stat()
        if not self.root.is_dir() or st.st_uid!=os.geteuid() or st.st_mode&0o077:
            raise DeliveryHold("unsafe delivery custody")

    def put(self,bundle):
        raw=_encode(bundle)
        if len(raw)>_MAX:raise DeliveryHold("bundle too large")
        sha=_digest(raw)
        path=self.root/(sha+".json")
        # Atomic publication with no overwrite. Verify any existing object.
        fd,tmp=tempfile.mkstemp(prefix=".delivery-",dir=self.root)
        try:
            with os.fdopen(fd,"wb") as f:
                f.write(raw);f.flush();os.fsync(f.fileno())
            try:os.link(tmp,path,follow_symlinks=False)
            except FileExistsError:
                if self._load(sha)!=bundle:raise DeliveryHold("existing object mismatch")
            dfd=os.open(self.root,os.O_DIRECTORY|os.O_RDONLY)
            try:os.fsync(dfd)
            finally:os.close(dfd)
        finally:
            os.unlink(tmp)
        return {"bundle_sha256":sha,"bytes":len(raw),"status":bundle["status"]}

    def _load(self,sha):
        if not isinstance(sha,str) or not _SHA.fullmatch(sha):
            raise DeliveryHold("invalid bundle identity")
        path=self.root/(sha+".json")
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        with os.fdopen(fd,"rb") as f:
            import stat
            st=os.fstat(f.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid() or st.st_mode&0o077:
                raise DeliveryHold("unsafe bundle object")
            raw=f.read(_MAX+1)
        if len(raw)>_MAX or _digest(raw)!=sha:raise DeliveryHold("bundle integrity failure")
        return json.loads(raw)

    def page(self,sha,contract_sha256,task_id,*,principal=None,grant=None,binding=None,
             read_if_authorized=None,offset=0,limit=4000):
        """Read one page inside the owner's authorization transaction.

        The owner callback must serialize its final principal/grant/binding
        check with the read operation (and consult a monotonic revocation
        epoch). A pre-check followed by a later call to ``read`` is not valid.
        The callback receives a one-shot read capability and must return its
        exact result while the authorization transaction is still held.
        """
        if (principal is None or grant is None or binding is None
            or not callable(read_if_authorized)):
            raise DeliveryHold("owner-mediated delivery read required")
        called=False
        result=None
        def read_once():
            nonlocal called,result
            if called:raise DeliveryHold("delivery read capability already used")
            called=True
            result=self._page(sha,contract_sha256,task_id,offset=offset,limit=limit)
            return result
        try:
            returned=read_if_authorized(principal,grant,binding,sha,read_once)
        except DeliveryHold:
            raise
        except Exception as exc:
            raise DeliveryHold("owner-mediated delivery read unavailable") from exc
        if not called or returned is not result:
            raise DeliveryHold("owner-mediated delivery read incomplete")
        return result

    def _page(self,sha,contract_sha256,task_id,*,offset=0,limit=4000):
        """Internal page primitive; call only through the authorized wrapper."""
        if type(offset) is not int or offset<0 or type(limit) is not int or not 1<=limit<=4000:
            raise DeliveryHold("invalid page bounds")
        b=self._load(sha)
        if b["contract_sha256"]!=contract_sha256:raise DeliveryHold("contract mismatch")
        sections=[s for s in b["sections"] if s["task_id"]==task_id]
        if len(sections)!=1:raise DeliveryHold("section unavailable")
        s=sections[0];answer=s["answer"]
        if offset>len(answer):raise DeliveryHold("page offset out of range")
        end=min(offset+limit,len(answer))
        return {"bundle_sha256":sha,"contract_sha256":contract_sha256,
            "task_id":task_id,"bundle_status":b["status"],
            "requirements":[r for r in b["requirements"] if r["task_id"]==task_id],
            "answer_sha256":s["answer_sha256"],"offset":offset,
            "next_offset":end if end<len(answer) else None,
            "characters":len(answer),"text":answer[offset:end]}
