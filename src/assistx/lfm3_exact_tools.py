"""Server-owned exact operations; never a model-callable arbitrary tool.

Plain inclusive sums have no external data or side effects. Structured
filtering is a separate typed trusted-server operation: the caller must
authenticate the principal and independently authorize the exact grant.
No source path, SQL, command or endpoint is accepted from a model.
"""
from dataclasses import asdict, dataclass
import hashlib
import json
import re
import time
from uuid import uuid4

from .heavy_agent_exact_filter import ExactFilter, select
from .lfm3_agent_verification import integer_range_task, verify_integer_range

class ExactToolHold(ValueError):
    pass

_ID=re.compile(r"[A-Za-z0-9_.:-]{1,128}")

def _digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),
        allow_nan=False).encode()).hexdigest()

@dataclass(frozen=True)
class FilterGrant:
    principal: str
    request_id: str
    source_id: str
    contract: ExactFilter
    issued_at_ms: int
    expires_at_ms: int

    def __post_init__(self):
        if (any(not isinstance(v,str) or not _ID.fullmatch(v)
                for v in (self.principal,self.request_id,self.source_id))
            or not isinstance(self.contract,ExactFilter)
            or type(self.issued_at_ms) is not int or type(self.expires_at_ms) is not int
            or not 0<self.issued_at_ms<self.expires_at_ms<=self.issued_at_ms+300000):
            raise ExactToolHold("invalid exact tool grant")

class ExactTools:
    def __init__(self,*,authorize=None,load_source=None,clock=None,receipt_store=None):
        self.authorize=authorize
        self.load_source=load_source
        self.clock=clock if clock is not None else lambda:int(time.time()*1000)
        if receipt_store is not None:
            from .lfm3_exact_receipts import ReceiptStore
            if not isinstance(receipt_store,ReceiptStore):raise ExactToolHold("invalid receipt store")
        self.receipt_store=receipt_store

    def direct_answer(self,query):
        """Only a whole recognized plain sum; never swallow explicit delegation."""
        if not isinstance(query,str) or not query.strip() or len(query)>3000:
            return None
        task=integer_range_task(query)
        if task is None or task[2] or task[3]:
            return None
        began=time.monotonic()
        v=verify_integer_range(query,[],"")
        if v.status!="verified" or v.scope!="inclusive_integer_sum" or not v.replacement:
            raise ExactToolHold("exact arithmetic verification unavailable")
        return {"schema_version":"agent-response.v1","request_id":uuid4().hex,
            "status":"completed","answer":v.replacement,"stop_reason":None,
            "verification":{"status":v.status,"scope":v.scope,"reason":v.reason},
            "activity":[],"metrics":{"duration_ms":round((time.monotonic()-began)*1000),
                "model_calls":0,"tool_calls":0}}

    def filter(self,principal,grant):
        """Read one authorized immutable source; never fall back to inference.

        Authorize receives the authenticated principal and complete frozen
        grant. The loader receives only the opaque source identifier. Receipt
        is a content binding, not a signature or a database completeness proof.
        """
        def current():self._current(principal,grant)
        try:
            current()
            if self.load_source is None:raise ExactToolHold("exact source unavailable")
            raw=self.load_source(grant.source_id)
            current()
            result=select(raw,grant.contract)
            # Bounded result; no silent truncation or partial result marked verified.
            if len(json.dumps(result,separators=(",",":")).encode())>256*1024:
                raise ExactToolHold("exact result exceeds response bound")
            receipt=_digest({"operation":"structured_batch_filter","grant":asdict(grant),"result":result})
            current()
            response={"schema":"lfm3-exact-tool-result.v1","operation":"structured_batch_filter",
                    "request_id":grant.request_id,"receipt_sha256":receipt,"result":result,
                    "model_calls":0,"admission_granted":False}
            if self.receipt_store is not None:
                self.receipt_store.put(grant,response)
                current()
            return response
        except ExactToolHold:
            raise
        except Exception as exc:
            raise ExactToolHold("exact source execution unavailable") from exc

    def _current(self,principal,grant):
        if not isinstance(grant,FilterGrant) or principal!=grant.principal:
            raise ExactToolHold("exact source grant unavailable")
        now=self.clock()
        if (type(now) is not int or not grant.issued_at_ms<=now<grant.expires_at_ms
            or self.authorize is None or self.authorize(principal,grant) is not True):
            raise ExactToolHold("exact source authorization unavailable")

    def historical_filter(self,principal,grant):
        """Explicitly retrieve a prior result, not a fresh source observation."""
        try:
            self._current(principal,grant)
            if self.receipt_store is None:raise ExactToolHold("receipt store unavailable")
            result=self.receipt_store.get(grant)
            self._current(principal,grant)
            if result is None:raise ExactToolHold("receipt unavailable")
            return {"schema":"lfm3-exact-history.v1","fresh_source_read":False,
                    "model_calls":0,"receipt":result}
        except ExactToolHold:raise
        except Exception as exc:raise ExactToolHold("receipt retrieval unavailable") from exc
