"""Owner-only LM Studio transport: API inventory is not physical attestation.

The caller must already own the runtime, physical effect lock, and separately
qualified native attestation source. No slot evidence is inferred from HTTP,
configuration, a model name, a local address, or a successful completion.
There is no default transport activation, owner check, or terminal attestor.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import ipaddress
import json
import time
from urllib.parse import urlsplit

import httpx

from .bound_loop_owner_attempt import NativeTerminal
from .mobile_physical_execution import MobilePhysicalEffectLease, MobileTerminalObservation


class LMStudioTransportHold(RuntimeError):
    pass


def _unique(pairs):
    result={}
    for key,value in pairs:
        if key in result:
            raise ValueError()
        result[key]=value
    return result


def _decode(raw):
    return json.loads(raw,object_pairs_hook=_unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))


@dataclass(frozen=True)
class Inventory:
    provider_model: str
    configured_context: int
    configured_parallel: int
    loaded_instances: int
    config_sha256: str


def inventory_snapshot(document, provider_model):
    """Bind the entire loaded roster, including other concurrently loaded models."""
    try:
        if (not isinstance(document,dict) or not isinstance(document["models"],list)
                or len(document["models"])>2048 or type(provider_model) is not str
                or not 0<len(provider_model)<=256):
            raise ValueError()
        roster=[]
        selected=[]
        instance_ids=set()
        for model in document["models"]:
            if not isinstance(model,dict):
                raise ValueError()
            instances=model.get("loaded_instances",[])
            if not isinstance(instances,list) or len(instances)>64:
                raise ValueError()
            for instance in instances:
                key=model["key"]; ident=instance["id"]; config=instance["config"]
                if (type(key) is not str or not 0<len(key)<=256
                        or type(ident) is not str or not 0<len(ident)<=256
                        or ident in instance_ids or not isinstance(config,dict)):
                    raise ValueError()
                instance_ids.add(ident)
                entry=dict(key=key,instance=ident,config=config,type=model["type"],
                           max_context_length=model.get("max_context_length"))
                roster.append(entry)
                if ident==provider_model:
                    if key!=provider_model or model["type"]!="llm":
                        raise ValueError()
                    ctx=config["context_length"]; parallel=config["parallel"]
                    if (type(ctx) is not int or not 1024<=ctx<=2**22
                            or type(model["max_context_length"]) is not int
                            or ctx>model["max_context_length"]
                            or type(parallel) is not int or not 1<=parallel<=64):
                        raise ValueError()
                    selected.append((ctx,parallel))
        if len(selected)!=1 or not 1<=len(roster)<=64:
            raise ValueError()
        raw=json.dumps(sorted(roster,key=lambda x:x["instance"]),sort_keys=True,
                       separators=(",",":"),allow_nan=False).encode()
        if len(raw)>1024*1024:
            raise ValueError()
        return Inventory(provider_model,*selected[0],len(roster),hashlib.sha256(raw).hexdigest())
    except Exception:
        raise LMStudioTransportHold("loaded runtime inventory unavailable") from None


class OwnerLMStudioTransport:
    """Callable for execute_owner_attempt.native_invoke.

    pre_dispatch_attestation must independently establish exclusive routing,
    the pinned process/artifact and actual reserved execution capacity.
    terminal_attestation must return native, independently observed terminal
    evidence for this execution; the adapter never fabricates that evidence.
    A post-dispatch drift or timeout remains unconfirmed, with no retry.
    """
    def __init__(self, *, base_url, provider_model, resource_guard,
                 pre_dispatch_attestation, terminal_attestation,
                 api_token=None, transport=None):
        try:
            parsed=urlsplit(base_url)
            if (parsed.scheme!="http" or not ipaddress.ip_address(parsed.hostname).is_loopback
                    or parsed.port is None or not 1<=parsed.port<=65535
                    or parsed.username or parsed.password or parsed.path not in ("","/")
                    or parsed.query or parsed.fragment or type(provider_model) is not str
                    or not 0<len(provider_model)<=256
                    or not all(callable(f) for f in (resource_guard,pre_dispatch_attestation,terminal_attestation))
                    or (api_token is not None and (type(api_token) is not str or not 1<=len(api_token)<=4096
                         or any(not 33<=ord(c)<=126 for c in api_token)))):
                raise ValueError()
        except Exception:
            raise LMStudioTransportHold("owner-local transport configuration unavailable") from None
        self.base=base_url.rstrip("/")
        self.provider_model=provider_model
        self.guard=resource_guard
        self.pre=pre_dispatch_attestation
        self.terminal=terminal_attestation
        self._headers={"Accept":"application/json","Accept-Encoding":"identity"}
        if api_token is not None:
            self._headers["Authorization"]="Bearer "+api_token
        self._transport=transport

    @staticmethod
    def _live(effect,target,deadline,cancel):
        if (time.monotonic()>=deadline or cancel.is_set()
                or effect.check_lock(effect.lease,target,effect.identity) is not True):
            raise LMStudioTransportHold("execution custody unavailable")

    def _read(self,client,method,path,deadline,cancel,body=None):
        remaining=deadline-time.monotonic()
        if remaining<=0 or cancel.is_set():
            raise ValueError()
        headers=dict(self._headers)
        if body is not None:
            headers["Content-Type"]="application/json"
        # A read timeout is not proof of upstream cancellation. The coordinator
        # retains the physical slot on ambiguity; do not retry a POST.
        timeout=httpx.Timeout(remaining,connect=min(3,remaining),pool=min(3,remaining))
        with client.stream(method,self.base+path,headers=headers,content=body,timeout=timeout) as response:
            if (response.status_code!=200
                    or response.headers.get("content-type","").split(";")[0].strip().lower()!="application/json"
                    or response.headers.get("content-encoding","identity").lower()!="identity"):
                raise ValueError()
            maximum=2*1024*1024
            declared=response.headers.get("content-length")
            if declared is not None and not 0<int(declared)<=maximum:
                raise ValueError()
            parts=bytearray()
            for chunk in response.iter_bytes(chunk_size=65536):
                if cancel.is_set() or time.monotonic()>=deadline or len(parts)+len(chunk)>maximum:
                    raise ValueError()
                parts.extend(chunk)
            if (not parts or cancel.is_set() or time.monotonic()>=deadline
                    or (declared is not None and len(parts)!=int(declared))):
                raise ValueError()
            return bytes(parts)

    def __call__(self,target,request_bytes,effect,deadline,cancel):
        try:
            if (not isinstance(effect,MobilePhysicalEffectLease) or target!=effect.target
                    or effect.effect_started_at_ms is None or type(request_bytes) is not bytes
                    or not 0<len(request_bytes)<=4*1024*1024):
                raise ValueError()
            request=_decode(request_bytes)
            if (not isinstance(request,dict) or request.get("model")!=self.provider_model
                    or request.get("stream") is not False):
                raise ValueError()
            self._live(effect,target,deadline,cancel)
            with httpx.Client(follow_redirects=False,trust_env=False,transport=self._transport) as client:
                before=inventory_snapshot(_decode(self._read(client,"GET","/api/v1/models",deadline,cancel)),
                                          self.provider_model)
                if (self.guard(target,effect,before) is not True
                        or self.pre(target,effect,before,hashlib.sha256(request_bytes).hexdigest()) is not True):
                    raise ValueError()
                self._live(effect,target,deadline,cancel)
                raw=self._read(client,"POST","/v1/chat/completions",deadline,cancel,request_bytes)
                response=_decode(raw)
                if not isinstance(response,dict) or response.get("model")!=self.provider_model:
                    raise ValueError()
                choices=response.get("choices")
                if (not isinstance(choices,list) or len(choices)!=1 or choices[0].get("finish_reason")!="stop"
                        or choices[0]["message"].get("role")!="assistant"
                        or type(choices[0]["message"].get("content")) is not str
                        or any(choices[0]["message"].get(k) is not None for k in ("tool_calls","function_call"))):
                    raise ValueError()
                self._live(effect,target,deadline,cancel)
                after=inventory_snapshot(_decode(self._read(client,"GET","/api/v1/models",deadline,cancel)),
                                         self.provider_model)
                if before!=after:
                    raise ValueError()
                observation=self.terminal(target,effect,before,after,hashlib.sha256(request_bytes).hexdigest(),raw)
                if (not isinstance(observation,MobileTerminalObservation)
                        or observation.execution_id!=effect.execution_id
                        or observation.runtime_id!=target.runtime_id
                        or type(observation.runtime_generation) is not int
                        or observation.runtime_generation!=target.runtime_generation
                        or observation.artifact_fingerprint!=target.artifact_fingerprint
                        or type(observation.slot) is not int or observation.slot!=effect.binding.slot
                        or type(observation.epoch) is not int or observation.epoch!=effect.binding.epoch
                        or observation.lease_token_sha256!=effect.binding.lease_token_sha256
                        or observation.response_sha256!=hashlib.sha256(raw).hexdigest()
                        or observation.terminal is not True or observation.finish_reason!="stop"):
                    raise ValueError()
                self._live(effect,target,deadline,cancel)
                return NativeTerminal(observation,raw)
        except Exception:
            raise LMStudioTransportHold("LM Studio execution unavailable or unconfirmed") from None
