"""Pinned local OpenAI transport for an independently owned physical slot.

HTTP response metadata is NOT hardware attestation. A separate owner must
sign fresh, exact preflight and terminal observations after checking exclusive
runtime custody, physical execution and quiescence. No discovery, auto-load,
fallback, retry, grant creation or signer is provided here.
"""
from dataclasses import dataclass, asdict
import hashlib
import ipaddress
import json
import math
import re
import secrets
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from .core_endpoint_harnesses import CORE_HARNESSES, ProjectedEndpoint
from .core_physical_broker import CoreAttempt, CoreBrokerHold, unique_fields
from .fleet_resource_slot_ledger import SlotLease
from .mobile_physical_execution import MobileTerminalObservation

MAX_BYTES = 256 * 1024
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_ID = re.compile(r"[A-Za-z0-9_.:-]{1,256}\Z")
_DOMAIN = b"assistx-core-native-attestation-v1\0"

def canonical(value):
    return json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()

def sha(raw):
    return hashlib.sha256(raw).hexdigest()

def decode(raw):
    return json.loads(raw,object_pairs_hook=unique_fields,
        parse_constant=lambda _: (_ for _ in ()).throw(CoreBrokerHold("invalid JSON constant")))

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

@dataclass(frozen=True)
class NativeEndpointPin:
    alias: str
    runtime_id: str
    model_instance_id: str
    artifact_fingerprint: str
    base_url: str
    authenticated: bool
    def __post_init__(self):
        u=urlsplit(self.base_url)
        try:
            ip=ipaddress.IPv4Address(u.hostname)
            private=any(ip in ipaddress.IPv4Network(n) for n in
                        ("127.0.0.0/8","10.0.0.0/8","172.16.0.0/12",
                         "192.168.0.0/16","100.64.0.0/10"))
        except (ValueError,TypeError):
            private=False
        if (self.alias not in CORE_HARNESSES or not private
                or u.scheme not in {"http","https"} or u.username is not None
                or u.password is not None or u.path!="/v1" or u.query or u.fragment
                or u.port is None or not 1024<=u.port<=65535
                or self.base_url!=f"{u.scheme}://{ip}:{u.port}/v1"
                or type(self.authenticated) is not bool
                or not _ID.fullmatch(self.runtime_id) or not _ID.fullmatch(self.model_instance_id)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}",self.artifact_fingerprint)):
            raise CoreBrokerHold("invalid private native endpoint pin")

class CoreNativeTransport:
    def __init__(self, *, pins, owner_key, attest, credential):
        if not isinstance(owner_key,Ed25519PublicKey) or not callable(attest) or not callable(credential):
            raise CoreBrokerHold("independent transport owner required")
        self.pins=dict(pins)
        if any(not isinstance(p,NativeEndpointPin) or a!=p.alias for a,p in self.pins.items()):
            raise CoreBrokerHold("invalid native pin registry")
        self.owner_key=owner_key
        self.attest=attest
        self.credential=credential
        self.opener=build_opener(ProxyHandler({}),NoRedirect())

    def __call__(self,endpoint,attempt,wire,execution_id,lease,deadline,cancel):
        pin=self.pins.get(endpoint.alias)
        if (not isinstance(endpoint,ProjectedEndpoint) or not isinstance(attempt,CoreAttempt)
                or not isinstance(lease,SlotLease) or pin is None
                or endpoint.policy!=CORE_HARNESSES[pin.alias]
                or (pin.runtime_id,pin.model_instance_id,pin.artifact_fingerprint)!=
                    (endpoint.runtime_id,endpoint.model_instance_id,endpoint.artifact_fingerprint)
                or (attempt.alias,attempt.runtime_id,attempt.model_instance_id,attempt.artifact_fingerprint)!=
                    (pin.alias,pin.runtime_id,pin.model_instance_id,pin.artifact_fingerprint)
                or attempt.provider_model!=endpoint.policy.provider_model
                or lease.runtime_id!=pin.runtime_id or lease.task_id!=attempt.task_id
                or lease.claim_id!=attempt.claim_id or type(lease.epoch) is not int or lease.epoch<=0
                or type(lease.slot) is not int or lease.slot<0
                or not re.fullmatch(r"[0-9a-f]{64}",lease.token)
                or not re.fullmatch(r"[0-9a-f]{32}",execution_id)
                or type(wire) is not bytes or not 1<=len(wire)<=1024*1024
                or sha(wire)!=attempt.request_sha256 or type(deadline) not in (float,int)
                or not math.isfinite(deadline)):
            raise CoreBrokerHold("native invocation binding mismatch")
        request=decode(wire)
        if (type(request) is not dict or request.get("model")!=attempt.provider_model
                or request.get("stream") is not False
                or type(request.get("max_tokens")) is not int or request["max_tokens"]!=attempt.output_tokens):
            raise CoreBrokerHold("native wire drift")
        slot={"runtime_id":lease.runtime_id,"generation":lease.generation,"slot":lease.slot,
              "epoch":lease.epoch,"lease_token_sha256":sha(lease.token.encode())}
        common={"schema":"core-native-attestation-v1","pin_sha256":sha(canonical(asdict(pin))),
                "attempt_sha256":sha(canonical(asdict(attempt))),"execution_id":execution_id,
                "slot":slot,"wire_sha256":sha(wire)}
        def remaining():
            left=deadline-time.monotonic()
            if cancel.is_set() or left<=0:
                raise CoreBrokerHold("native deadline or cancellation")
            return left
        def attested(phase,details):
            remaining()
            challenge=secrets.token_hex(32)
            expected={**common,"phase":phase,"challenge":challenge,**details}
            # No token, prompt or response bytes go to the attestation callback.
            # Freeze the challenge before crossing the callback boundary.
            # The callback receives a detached copy, including nested slot
            # fields. Verify the same immutable bytes used for comparison.
            expected_bytes=canonical(expected)
            body,signature=self.attest(pin,decode(expected_bytes),deadline)
            if type(body) is not dict or type(signature) is not bytes or len(signature)!=64:
                raise CoreBrokerHold("native owner evidence mismatch")
            body_bytes=canonical(body)
            if body_bytes!=expected_bytes:
                raise CoreBrokerHold("native owner evidence mismatch")
            self.owner_key.verify(signature,_DOMAIN+body_bytes)
            remaining()
        headers={"Content-Type":"application/json","Accept":"application/json"}
        if pin.authenticated:
            secret=self.credential(pin)
            if (type(secret) is not str or not 12<=len(secret)<=2048
                    or any(not 33<=ord(c)<=126 for c in secret)):
                raise CoreBrokerHold("native bearer unavailable")
            headers["Authorization"]="Bearer "+secret
        attested("before",{"exclusive_runtime":True,"slot_idle":True})
        url=pin.base_url+"/chat/completions"
        req=Request(url,data=wire,headers=headers,method="POST")
        # urllib timeout is a socket timeout; a tardy/ambiguous response is HOLD,
        # not evidence that the physical provider stopped.
        with self.opener.open(req,timeout=remaining()) as response:
            if response.getcode()!=200 or response.geturl()!=url:
                raise CoreBrokerHold("native response origin mismatch")
            raw=response.read(MAX_BYTES+1)
        remaining()
        if not 1<=len(raw)<=MAX_BYTES:
            raise CoreBrokerHold("native response size invalid")
        doc=decode(raw)
        choices=doc.get("choices") if isinstance(doc,dict) else None
        if (not isinstance(choices,list) or len(choices)!=1 or type(choices[0]) is not dict
                or doc.get("model")!=attempt.provider_model
                or not isinstance(doc.get("id"),str) or not _ID.fullmatch(doc["id"])):
            raise CoreBrokerHold("native response identity invalid")
        finish=choices[0].get("finish_reason")
        usage=doc.get("usage")
        if finish not in {"stop","length"} or not isinstance(usage,dict):
            raise CoreBrokerHold("native terminal metadata missing")
        p,c,t=(usage.get(k) for k in ("prompt_tokens","completion_tokens","total_tokens"))
        details=usage.get("completion_tokens_details")
        reasoning=details.get("reasoning_tokens") if isinstance(details,dict) else None
        if (not all(type(n) is int and n>=0 for n in (p,c,t))
                or p!=attempt.input_tokens or c>attempt.output_tokens or t!=p+c
                or (reasoning is not None and (type(reasoning) is not int or not 0<=reasoning<=c))):
            raise CoreBrokerHold("native token accounting mismatch")
        attested("terminal",{"exclusive_runtime":True,"execution_quiescent":True,
                 "response_sha256":sha(raw),"response_id":doc["id"],"finish_reason":finish,
                 "prompt_tokens":p,"completion_tokens":c,"total_tokens":t})
        return MobileTerminalObservation(execution_id,lease.runtime_id,lease.generation,
                 pin.artifact_fingerprint,lease.slot,lease.epoch,slot["lease_token_sha256"],
                 sha(raw),finish,True),raw


_SLOT_RECONCILIATION_DOMAIN=b"assistx-core-slot-reconciliation-v1\0"


class CoreSlotReconciliationVerifier:
    """Read-only gate for recovered publication, not a slot release operation.

    Only a resource owner's independently verified fresh attestation of this
    exact execution's release/quiescence can supplement the local observation.
    The signer must consult authoritative runtime and release evidence, not
    simply sign the supplied challenge. Never create a lock or remove a marker.
    Conservative same-epoch policy: a successor epoch stays unverified.
    """
    def __init__(self,*,ledger,marker_directory,terminal_store,owner_key,attest):
        from pathlib import Path
        from .fleet_resource_slot_ledger import FencedSlotLedger
        from .core_witnessed_terminal import CoreWitnessedTerminalStore
        if (not isinstance(ledger,FencedSlotLedger)
                or type(terminal_store) is not CoreWitnessedTerminalStore
                or not isinstance(owner_key,Ed25519PublicKey) or not callable(attest)):
            raise CoreBrokerHold("independent reconciliation dependencies required")
        raw=lambda k:k.public_bytes_raw()
        if raw(owner_key) in (raw(terminal_store.authority._witness_key),raw(terminal_store.authority.verifier.public_key)):
            raise CoreBrokerHold("independent physical owner key required")
        self.ledger=ledger;self.root=Path(marker_directory);self.store=terminal_store
        self.owner_key=owner_key;self.attest=attest

    def __call__(self,attempt,terminal,candidate):
        import os,stat,fcntl
        dir_fd=lock_fd=None
        try:
            start=time.monotonic();deadline=start+2
            if (not isinstance(attempt,CoreAttempt) or not isinstance(terminal,MobileTerminalObservation)
                    or type(candidate) is not dict or terminal.terminal is not True
                    or (attempt.runtime_id,terminal.runtime_id,terminal.runtime_generation)!=(self.ledger.runtime_id,self.ledger.runtime_id,self.ledger.generation)
                    or any(candidate.get(k)!=getattr(attempt,k) for k in ("task_id","claim_id","agent_id","correlation_id","request_sha256"))
                    or candidate.get("physical_execution_id")!=terminal.execution_id
                    or candidate.get("response_sha256")!=terminal.response_sha256):return False
            if sha(self.store.recover_response(attempt,terminal))!=terminal.response_sha256:return False
            if not self.root.is_absolute() or self.root.resolve(strict=True)!=self.root:return False
            dir_fd=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
            directory=os.fstat(dir_fd)
            if directory.st_uid!=os.geteuid() or directory.st_mode&0o077:return False
            prefix=sha(self.ledger.runtime_id.encode());lock=f"{prefix}.slot-{terminal.slot}.lock";marker=f"{prefix}.slot-{terminal.slot}.inflight"
            lock_fd=os.open(lock,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,dir_fd=dir_fd)
            fcntl.flock(lock_fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
            def clean():
                ls=os.fstat(lock_fd);lp=os.stat(lock,dir_fd=dir_fd,follow_symlinks=False);dp=os.stat(self.root,follow_symlinks=False)
                if (not stat.S_ISREG(ls.st_mode) or ls.st_uid!=os.geteuid() or ls.st_mode&0o077 or ls.st_nlink!=1
                        or (ls.st_dev,ls.st_ino)!=(lp.st_dev,lp.st_ino)
                        or (directory.st_dev,directory.st_ino)!=(dp.st_dev,dp.st_ino)
                        or dp.st_uid!=os.geteuid() or dp.st_mode&0o077):return False
                try:os.stat(marker,dir_fd=dir_fd,follow_symlinks=False);return False
                except FileNotFoundError:pass
                return self.ledger.observe_released_epoch(terminal.slot,terminal.epoch)
            if not clean() or time.monotonic()>=deadline:return False
            expected={"schema":"core-slot-reconciliation-v1","challenge":secrets.token_hex(32),
                      "attempt_sha256":sha(canonical(asdict(attempt))),"terminal_sha256":sha(canonical(asdict(terminal))),
                      "resource_owner_receipt_sha256":self.ledger.owner_receipt_sha256,
                      "slot_released":True,"execution_quiescent":True,"exclusive_runtime":True}
            wire=canonical(expected)
            body,sig=self.attest(json.loads(wire),deadline)
            if type(body) is not dict or canonical(body)!=wire or type(sig) is not bytes or len(sig)!=64:return False
            self.owner_key.verify(sig,_SLOT_RECONCILIATION_DOMAIN+wire)
            return time.monotonic()<deadline and clean() and time.monotonic()<deadline
        except Exception:
            return False
        finally:
            if lock_fd is not None:os.close(lock_fd)
            if dir_fd is not None:os.close(dir_fd)
