"""Bind reviewed evidence readers to the same live, owner-scoped task claim.

The configured corpus, SensorGraph grants and compute roster are supplied by
the resource owner, never selected from model text. A claim scope alone is
not permission to search the entire fleet graph. No inference authority here.
"""
from dataclasses import dataclass
import hashlib
import json
import re
import time
from typing import Callable

from .owner_identity import canonical_identity
from .executor_claims import read_claim_state, assert_claim_matches


class EvidenceHold(RuntimeError):
    pass


def _principal(owner):
    return "owner:" + hashlib.sha256(json.dumps(
        [owner["owner_issuer"],owner["owner_subject"]], separators=(",",":"),
        ensure_ascii=False).encode()).hexdigest()


@dataclass(frozen=True)
class EvidenceGrant:
    task_id: str
    claim_id: str
    agent_id: str
    generation: int
    owner_issuer: str
    owner_subject: str
    expires_at_ms: int
    tools: frozenset[str]
    knowledge_revision: str | None = None

    @property
    def owner(self):
        return canonical_identity({"owner_issuer":self.owner_issuer,"owner_subject":self.owner_subject})

    @property
    def principal(self):
        return _principal(self.owner)


class ReviewedEvidenceReader:
    def __init__(self, *, grant: EvidenceGrant, neo_factory: Callable,
                 verifier, authorize_grant: Callable, knowledge=None,
                 trace_reader=None, trace_grants=(), compute_reader=None,
                 clock_ms=None, clock=time.monotonic):
        if (not isinstance(grant,EvidenceGrant) or type(grant.generation) is not int
                or grant.generation <= 0 or type(grant.expires_at_ms) is not int
                or not isinstance(grant.tools,frozenset)
                or not grant.tools <= {"knowledge.read","trace.read","fleet.read"}
                or not callable(authorize_grant)):
            raise ValueError("invalid reviewed evidence grant")
        grant.owner  # validate owner identity now
        if knowledge is not None and (not isinstance(grant.knowledge_revision,str)
                or not re.fullmatch(r"[0-9a-f]{40}",grant.knowledge_revision)
                or knowledge.revision != grant.knowledge_revision):
            raise ValueError("knowledge revision mismatch")
        pins = tuple(trace_grants)
        if len(pins)>16 or len({p.trace_id for p in pins})!=len(pins):
            raise ValueError("invalid trace grant set")
        if any(p.principal!=grant.principal or p.request_id!=grant.task_id
               or p.expires_at_ms>grant.expires_at_ms for p in pins):
            raise ValueError("trace grant is not scoped to the task owner")
        self.grant=grant
        self.neo_factory=neo_factory
        self.verifier=verifier
        self.authorize_grant=authorize_grant
        self.knowledge=knowledge
        self.trace_reader=trace_reader
        self.trace_grants=pins
        self.compute_reader=compute_reader
        self.clock_ms=clock_ms or (lambda:int(time.time()*1000))
        self.clock=clock

    def __call__(self, token, task_id, tool, query, timeout_seconds):
        grant=self.grant
        if (task_id!=grant.task_id or tool not in grant.tools
                or not isinstance(query,str) or not 1<=len(query)<=240
                or type(timeout_seconds) not in (int,float) or not 0<timeout_seconds<=900):
            raise EvidenceHold("evidence request outside reviewed scope")
        deadline=self.clock()+min(timeout_seconds,30)
        def current():
            if self.clock()>=deadline or self.clock_ms()>=grant.expires_at_ms:
                raise EvidenceHold("evidence grant expired")
            claims=self.verifier.decode(token,audience="assistx-executor")
            if (any(claims.get(k)!=v for k,v in {
                "task_id":grant.task_id,"claim_id":grant.claim_id,"agent_id":grant.agent_id,
                "projection_generation":grant.generation}.items())
                or canonical_identity(claims)!=grant.owner
                or not isinstance(claims.get("scopes"),list) or "context" not in claims["scopes"]
                or not isinstance(claims.get("allowed_tools"),list) or tool not in claims["allowed_tools"]):
                raise EvidenceHold("evidence claim scope mismatch")
            state=read_claim_state(self.neo_factory,grant.task_id)
            assert_claim_matches(claims,state)
            if canonical_identity(state)!=grant.owner or self.authorize_grant(grant,tool) is not True:
                raise EvidenceHold("reviewed evidence authority unavailable")
        try:
            current()
            if tool=="knowledge.read":
                if self.knowledge is None or self.knowledge.revision!=grant.knowledge_revision:
                    raise EvidenceHold("reviewed corpus unavailable")
                data=self.knowledge.search({"task":"search knowledge for "+query})
                if not isinstance(data,dict) or data.get("revision")!=grant.knowledge_revision:
                    raise EvidenceHold("knowledge snapshot mismatch")
                source="reviewed_committed_knowledge"
            elif tool=="trace.read":
                # Exact trace lookup only. Never accept model-supplied Cypher,
                # a new source ID, manifest, cursor or an unreviewed trace ID.
                pin=next((p for p in self.trace_grants if p.trace_id==query),None)
                if pin is None or self.trace_reader is None:
                    raise EvidenceHold("trace is not in the reviewed grant")
                data=self.trace_reader.retrieve(grant.principal,pin)
                if (not isinstance(data,dict) or data.get("status")!="verified_against_pinned_projection"
                        or data.get("grant_sha256")!=pin.fingerprint
                        or data.get("request_id")!=grant.task_id):
                    raise EvidenceHold("trace projection mismatch")
                source="pinned_sensorgraph_projection"
            elif tool=="fleet.read":
                if query!="compute" or self.compute_reader is None:
                    raise EvidenceHold("only fixed reviewed compute inventory is enabled")
                # The callback closes over a fixed owner-reviewed roster and
                # bounded collector transport, not model-supplied hosts.
                data=self.compute_reader(min(30, max(0,deadline-self.clock())))
                if not isinstance(data,dict) or not isinstance(data.get("nodes"),list) or not 1<=len(data["nodes"])<=8:
                    raise EvidenceHold("compute snapshot unavailable")
                source="reviewed_compute_inventory"
            else:
                raise EvidenceHold("unknown evidence tool")
            current()
            result=json.dumps({"source":source,"evidence":data,"untrusted_data":True},
                              ensure_ascii=False,allow_nan=False,separators=(",",":"))
            if len(result.encode("utf-8"))>16384:
                raise EvidenceHold("evidence exceeds model observation budget")
            return result
        except EvidenceHold:
            raise
        except Exception:
            raise EvidenceHold("reviewed evidence unavailable") from None
