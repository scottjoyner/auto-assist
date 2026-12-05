"""Finalize a foreground-induced pause only after independently proven quiescence.

The resource owner, not a caller or an ordinary model response, must attest
the complete claim-wide execution census. This module does not issue evidence,
cancel a model, release a physical slot, provision a key, or resume a task.
A verified transition to PAUSED deliberately retains the pause fence until
a separately qualified resume path exists.
"""
from dataclasses import dataclass
import hashlib
import json
import re
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .owner_identity import canonical_identity

_DOMAIN=b"assistx-foreground-claim-quiescence-v1\0"
_SHA=re.compile(r"[0-9a-f]{64}")
_CID=re.compile(r"agentloop:[0-9a-f]{64}")
_FIELDS={"schema","authority_id","authority_generation","task_id","claim_id",
         "agent_id","foreground_id","owner_issuer","owner_subject","generation",
         "cid","pause_requested_at_ms","census_sha256","checkpoint_sha256",
         "issued_at_ms","expires_at_ms"}

_FINALIZE="""
MATCH (t:Task {id:$task_id})
SET t.foreground_pause_serial=coalesce(t.foreground_pause_serial,0)+1
WITH t
MATCH (f:Task {id:$foreground_id})
MATCH (g:TraceGroup {correlation_id:$cid})-[:FOR_TASK]->(t)
WHERE t.status='PAUSING' AND t.claim_id=$claim_id AND t.claimed_by=$agent_id
  AND t.foreground_pause_request_id=$foreground_id
  AND t.foreground_pause_generation=$generation AND t.foreground_pause_cid=$cid
  AND t.preemption_requested_at_ts=$pause_requested_at_ms
  AND t.owner_issuer=$owner_issuer AND t.owner_subject=$owner_subject
  AND f.owner_issuer=$owner_issuer AND f.owner_subject=$owner_subject
  AND f.foreground_pause_claim=$claim_id
  AND g.agent_loop_claim=$claim_id AND g.agent_loop_generation=$generation
  AND t.foreground_pause_release_sha256 IS NULL
  AND $issued_at_ms <= timestamp() AND $expires_at_ms > timestamp()
SET t.status='PAUSED',
    t.paused_at_ts=timestamp(),
    t.paused_from_agent_id=$agent_id,
    t.foreground_paused_claim_id=$claim_id,
    t.foreground_pause_release_sha256=$proof_sha256,
    t.foreground_pause_checkpoint_sha256=$checkpoint_sha256,
    t.claimed_by=null,t.claim_id=null,t.lease_expires_at_ts=null,
    t.updated_at_ts=timestamp()
CREATE (e:TaskMigrationEvent {id:randomUUID(),task_id:t.id,
    action:'foreground_quiescence_verified',actor:'independent-resource-owner',
    from_agent_id:$agent_id,receipt_sha256:$proof_sha256,
    created_at_ts:timestamp()})
MERGE (t)-[:HAS_MIGRATION_EVENT]->(e)
RETURN t.id AS task_id
"""


def canonical(document):
    return json.dumps(document,sort_keys=True,separators=(",",":"),
                      ensure_ascii=False,allow_nan=False).encode("utf-8")


@dataclass(frozen=True)
class QuiescenceProof:
    document: bytes
    signature: bytes


class ForegroundPauseRelease:
    """Trusted internal controller dependency; no HTTP endpoint is installed.

    verify_census must independently verify an exhaustive claim-wide census:
    every consumed dispatch resolved, no occupied/expired physical lease or
    ambiguous marker for the claim, no pending reservation capable of effect,
    and an exact durable recovery checkpoint. A local empty slot snapshot,
    signature alone, or timeout cannot satisfy that contract.
    """

    def __init__(self, *, authority_id, authority_generation, owner_key,
                 verify_census, clock_ms=None):
        if (type(authority_id) is not str or not 0<len(authority_id)<=256
                or type(authority_generation) is not int or authority_generation<1
                or not isinstance(owner_key,Ed25519PublicKey)
                or not callable(verify_census)):
            raise ValueError("independent quiescence authority unavailable")
        self.authority_id=authority_id
        self.authority_generation=authority_generation
        self.owner_key=owner_key
        self.verify_census=verify_census
        self.clock=clock_ms or (lambda:int(time.time()*1000))

    def finalize(self,neo,proof):
        try:
            if (not isinstance(proof,QuiescenceProof)
                    or type(proof.document) is not bytes or not 0<len(proof.document)<=8192
                    or type(proof.signature) is not bytes or len(proof.signature)!=64):
                return False
            self.owner_key.verify(proof.signature,_DOMAIN+proof.document)
            doc=json.loads(proof.document)
            if (not isinstance(doc,dict) or set(doc)!=_FIELDS
                    or canonical(doc)!=proof.document
                    or doc["schema"]!="assistx-foreground-claim-quiescence.v1"
                    or doc["authority_id"]!=self.authority_id
                    or type(doc["authority_generation"]) is not int
                    or doc["authority_generation"]!=self.authority_generation
                    or any(type(doc[k]) is not str or not 0<len(doc[k])<=256
                           for k in ("task_id","claim_id","agent_id","foreground_id","cid"))
                    or doc["task_id"]==doc["foreground_id"]
                    or not _CID.fullmatch(doc["cid"])
                    or any(type(doc[k]) is not str or not _SHA.fullmatch(doc[k])
                           for k in ("census_sha256","checkpoint_sha256"))
                    or any(type(doc[k]) is not int or doc[k]<1
                           for k in ("generation","pause_requested_at_ms","issued_at_ms","expires_at_ms"))):
                return False
            canonical_identity(doc)
            now=self.clock()
            if (type(now) is not int
                    or not 0<doc["pause_requested_at_ms"]<=doc["issued_at_ms"]<=now<doc["expires_at_ms"]
                    or not 0<doc["expires_at_ms"]-doc["issued_at_ms"]<=10000):
                return False
            if self.verify_census(proof.document) is not True:
                return False
            after=self.clock()
            if type(after) is not int or not now<=after<doc["expires_at_ms"] or after-now>2000:
                return False
            params={**doc,"proof_sha256":hashlib.sha256(proof.document+proof.signature).hexdigest()}
            with neo._session() as session:
                row=session.run(_FINALIZE,params).single()
                return row is not None and row["task_id"]==doc["task_id"]
        except Exception:
            # No replay, no release attempt, and no claim resurrection.
            return False
