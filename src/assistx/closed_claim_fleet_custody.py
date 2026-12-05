"""Exact fleet-wide closed-claim custody verification.

A trusted historical inventory must include every runtime generation ever
authorized for this claim, not merely the current online models. The
independent inventory verifier owns that completeness decision. A signed
local observation alone is not an admission or resume grant.
"""
from dataclasses import dataclass
import hashlib
import json
import re
import time
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import Encoding,PublicFormat
from .closed_claim_attempt_census import ClaimAttemptCensus,read_closed_claim_census,reconcile_witnessed_terminals
from .closed_claim_local_custody import LocalCustody

DOMAIN=b"assistx-closed-claim-local-custody-v1\0"
SHA=re.compile(r"[0-9a-f]{64}")
LABEL=re.compile(r"[A-Za-z0-9_.:@/-]{1,128}")
MAX_RUNTIMES=128

def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()

@dataclass(frozen=True)
class RuntimePin:
    runtime_id:str
    generation:int
    owner_receipt_sha256:str
    capacity:int
    owner_key:Ed25519PublicKey

    @property
    def identity(self):
        return self.runtime_id,self.generation

    def document(self):
        if (type(self.runtime_id) is not str or not LABEL.fullmatch(self.runtime_id)
                or type(self.generation) is not int or self.generation<1
                or type(self.capacity) is not int or not 1<=self.capacity<=16
                or type(self.owner_receipt_sha256) is not str or not SHA.fullmatch(self.owner_receipt_sha256)
                or not isinstance(self.owner_key,Ed25519PublicKey)):
            raise ValueError()
        return dict(runtime_id=self.runtime_id,generation=self.generation,
                    owner_receipt_sha256=self.owner_receipt_sha256,capacity=self.capacity,
                    owner_key_sha256=hashlib.sha256(self.owner_key.public_bytes(Encoding.Raw,PublicFormat.Raw)).hexdigest())

@dataclass(frozen=True)
class RuntimeCustodyProof:
    document:bytes
    signature:bytes

def inventory_digest(pins):
    if not isinstance(pins,(tuple,list)) or not 1<=len(pins)<=MAX_RUNTIMES:
        raise ValueError()
    if any(not isinstance(pin,RuntimePin) for pin in pins):
        raise ValueError()
    docs=[pin.document() for pin in pins]
    if len({pin.identity for pin in pins})!=len(pins):
        raise ValueError()
    return hashlib.sha256(canonical(sorted(docs,key=lambda d:(d["runtime_id"],d["generation"])))).hexdigest()

def observation_document(*,pin,observation,census,inventory_sha256,challenge,issued_at_ms,expires_at_ms):
    """Canonical owner-side statement; caller signs only verified native evidence."""
    if not isinstance(observation,LocalCustody) or not isinstance(census,ClaimAttemptCensus):
        raise ValueError()
    if (observation.runtime_id,observation.generation,observation.owner_receipt_sha256,observation.capacity)!=(
            pin.runtime_id,pin.generation,pin.owner_receipt_sha256,pin.capacity):
        raise ValueError()
    return canonical(dict(schema="assistx-closed-claim-local-custody.v1",pin=pin.document(),
        claim_key=census.claim_key,claim_binding=census.claim_binding,census_sha256=census.sha256,
        inventory_sha256=inventory_sha256,challenge=challenge,
        slots=[list(row) for row in observation.slots],issued_at_ms=issued_at_ms,expires_at_ms=expires_at_ms))

def verify_fleet_custody(*,census,pins,proofs,challenge,verify_inventory,clock_ms=None):
    """Require one fresh owner-signed statement for every historical runtime."""
    try:
        if (not isinstance(census,ClaimAttemptCensus) or type(challenge) is not str
                or not SHA.fullmatch(challenge) or not callable(verify_inventory)
                or not isinstance(proofs,(list,tuple)) or len(proofs)!=len(pins)):
            return False
        inventory=inventory_digest(pins)
        if verify_inventory(census,inventory) is not True:return False
        clock=clock_ms or (lambda:int(time.time()*1000))
        now=clock()
        if type(now) is not int:return False
        index={pin.identity:pin for pin in pins}
        seen=set()
        earliest=None
        for proof in proofs:
            if (not isinstance(proof,RuntimeCustodyProof) or type(proof.document) is not bytes
                    or not 0<len(proof.document)<=8192 or type(proof.signature) is not bytes
                    or len(proof.signature)!=64):
                return False
            doc=json.loads(proof.document)
            if (not isinstance(doc,dict) or canonical(doc)!=proof.document
                    or set(doc)!={"schema","pin","claim_key","claim_binding","census_sha256",
                       "inventory_sha256","challenge","slots","issued_at_ms","expires_at_ms"}
                    or doc["schema"]!="assistx-closed-claim-local-custody.v1"
                    or doc["claim_key"]!=census.claim_key or doc["claim_binding"]!=census.claim_binding
                    or doc["census_sha256"]!=census.sha256 or doc["inventory_sha256"]!=inventory
                    or doc["challenge"]!=challenge):
                return False
            identity=(doc["pin"]["runtime_id"],doc["pin"]["generation"])
            pin=index.get(identity)
            if pin is None or identity in seen or canonical(doc["pin"])!=canonical(pin.document()):
                return False
            pin.owner_key.verify(proof.signature,DOMAIN+proof.document)
            issued,expires=doc["issued_at_ms"],doc["expires_at_ms"]
            if (type(issued) is not int or type(expires) is not int
                    or not 0<issued<=now<expires or not 0<expires-issued<=10000):
                return False
            slots=doc["slots"]
            if not isinstance(slots,list) or len(slots)!=pin.capacity:return False
            for slot,row in enumerate(slots):
                if (not isinstance(row,list) or len(row)!=3 or type(row[0]) is not int
                        or row[0]!=slot or type(row[1]) is not int or not 0<=row[1]<2**63
                        or row[2] is not False):
                    return False
            seen.add(identity)
            earliest=expires if earliest is None else min(earliest,expires)
        if seen!=set(index) or verify_inventory(census,inventory) is not True:return False
        after=clock()
        return type(after) is int and now<=after<earliest and after-now<=2000
    except Exception:
        return False

def verify_release_census(*,ledger,grant,document,checkpoints,pins,proofs,challenge,
                          verify_inventory,verify_recovery_checkpoint,clock_ms=None):
    """Compose real closed-grant and terminal checks with exact owner evidence.

    No graph mutation or slot reuse is authorized here. The outer release
    verifier still checks the signed pause receipt and graph CAS.
    """
    try:
        doc=json.loads(document)
        if canonical(doc)!=document:return False
        if any(doc[k]!=getattr(grant,k) for k in ("task_id","claim_id","agent_id","owner_issuer","owner_subject")):
            return False
        if type(doc["generation"]) is not int or doc["generation"]!=grant.projection_generation:
            return False
        census=read_closed_claim_census(ledger,grant)
        if doc["census_sha256"]!=census.sha256:return False
        terminals=reconcile_witnessed_terminals(census,checkpoints)
        identities={pin.identity for pin in pins}
        if any((row["runtime_id"],row["runtime_generation"]) not in identities for row in terminals):
            return False
        if not verify_fleet_custody(census=census,pins=pins,proofs=proofs,challenge=challenge,
                verify_inventory=verify_inventory,clock_ms=clock_ms):
            return False
        if verify_recovery_checkpoint(census,terminals,doc["checkpoint_sha256"]) is not True:
            return False
        return read_closed_claim_census(ledger,grant)==census and verify_fleet_custody(
            census=census,pins=pins,proofs=proofs,challenge=challenge,
            verify_inventory=verify_inventory,clock_ms=clock_ms)
    except Exception:
        return False
