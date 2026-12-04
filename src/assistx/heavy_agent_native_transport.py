"""Owner-mediated strict native llama-server adapter.

Native responses report actual slot IDs and token counts. The external
owner must independently authenticate exclusive process/runtime custody,
including the artifact, template and generation. This adapter does not
infer that custody from HTTP health, and never provisions grants.
"""
from dataclasses import dataclass
import hashlib
import json
import re
import time
from threading import Lock
import urllib.request

from .heavy_agent_slot_broker import Terminal
from .lfm3_admitted_runner import AdmissionUnavailable

MAX_RESPONSE=16*1024*1024

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

@dataclass(frozen=True)
class NativePin:
    port: int
    template_sha256: str

    def __post_init__(self):
        if (type(self.port) is not int or not 1024<=self.port<=65535
            or not isinstance(self.template_sha256,str)
            or not re.fullmatch(r"[0-9a-f]{64}",self.template_sha256)):
            raise ValueError("invalid native transport pin")

def template_sha256(template):
    if not isinstance(template,str) or not template.strip():
        raise AdmissionUnavailable("native template unavailable")
    return hashlib.sha256(template.encode("utf-8")).hexdigest()

def _decode(raw):
    def unique(pairs):
        obj={}
        for k,v in pairs:
            if k in obj:raise ValueError("duplicate response key")
            obj[k]=v
        return obj
    return json.loads(raw,object_pairs_hook=unique,
                      parse_constant=lambda _: (_ for _ in ()).throw(ValueError("invalid constant")))

class NativeTransport:
    def __init__(self,pin,target,profile,owner_attest,*,opener=None):
        if (not isinstance(pin,NativePin) or profile.reasoning_mode!="strict"
            or profile.model!=target.provider_model):
            raise AdmissionUnavailable("unsupported native profile")
        self.pin=pin
        self.target=target
        self.profile=profile
        self.owner_attest=owner_attest
        # Per-invocation adapter: remember token sequence digests, never raw
        # prompt text or token IDs. No eviction that could silently repin work.
        self._token_pins={}
        self._token_lock=Lock()
        self.opener=opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({}),NoRedirect())

    def _current(self,target,profile):
        if (target!=self.target or profile!=self.profile
            or target.expires_at_ms<=int(time.time()*1000)
            or self.owner_attest(target,profile,self.pin) is not True):
            raise AdmissionUnavailable("native runtime custody unavailable")

    def _call(self,path,deadline,body=None):
        remaining=deadline-time.monotonic()
        if remaining<=0:raise TimeoutError("native deadline")
        req=urllib.request.Request(
            f"http://127.0.0.1:{self.pin.port}"+path,
            data=None if body is None else json.dumps(body,ensure_ascii=False,
                allow_nan=False,separators=(",",":")).encode(),
            headers={"Content-Type":"application/json","Accept":"application/json"})
        with self.opener.open(req,timeout=min(remaining,30 if body is None else 1800)) as r:
            if r.getcode()!=200 or r.geturl()!=req.full_url:
                raise AdmissionUnavailable("unexpected native response")
            raw=r.read(MAX_RESPONSE+1)
        if time.monotonic()>=deadline:raise TimeoutError("native deadline")
        if len(raw)>MAX_RESPONSE:raise AdmissionUnavailable("native response too large")
        return _decode(raw)

    def _inspect(self,deadline,slot=None):
        self._current(self.target,self.profile)
        models=self._call("/v1/models",deadline)
        props=self._call("/props",deadline)
        slots=self._call("/slots",deadline)
        if (not isinstance(models,dict) or not isinstance(models.get("data"),list)
            or len(models["data"])!=1 or models["data"][0].get("id")!=self.profile.model
            or props.get("model_alias")!=self.profile.model
            or template_sha256(props.get("chat_template"))!=self.pin.template_sha256
            or type(props.get("total_slots")) is not int
            or props["total_slots"]!=self.profile.measured_slots
            or props.get("endpoint_slots") is not True
            or props.get("is_sleeping") is not False
            or not isinstance(slots,list) or len(slots)!=self.profile.measured_slots):
            raise AdmissionUnavailable("native profile drift")
        ids=[]
        for row in slots:
            if (not isinstance(row,dict) or type(row.get("id")) is not int
                or type(row.get("is_processing")) is not bool
                or type(row.get("n_ctx")) is not int
                or row["n_ctx"]!=self.profile.measured_context_per_slot):
                raise AdmissionUnavailable("native slot layout drift")
            ids.append(row["id"])
        if sorted(ids)!=list(range(self.profile.measured_slots)):
            raise AdmissionUnavailable("native slot identity drift")
        if slot is not None and (slot not in ids or next(r for r in slots if r["id"]==slot)["is_processing"]):
            raise AdmissionUnavailable("native physical slot not idle")
        self._current(self.target,self.profile)

    def _tokens(self,work,deadline,*,planning=False):
        if not isinstance(work.prompt,str) or not work.prompt.strip() or len(work.prompt.encode())>8*1024*1024:
            raise AdmissionUnavailable("invalid native prompt")
        rendered=self._call("/apply-template",deadline,{"messages":[{"role":"user","content":work.prompt}],
            "chat_template_kwargs":{"enable_thinking":False},"add_generation_prompt":True})
        prompt=rendered.get("prompt")
        if not isinstance(prompt,str) or not prompt.strip() or len(prompt.encode())>8*1024*1024:
            raise AdmissionUnavailable("invalid rendered prompt")
        tokenized=self._call("/tokenize",deadline,{"content":prompt,"add_special":True,"parse_special":True})
        tokens=tokenized.get("tokens")
        if (not isinstance(tokens,list) or not tokens
            or len(tokens)>(max(262144,self.profile.measured_context_per_slot) if planning else self.profile.measured_context_per_slot)
            or any(type(t) is not int or t<0 for t in tokens)):
            raise AdmissionUnavailable("invalid native tokenizer result")
        return tokens

    @staticmethod
    def _token_identity(work,tokens):
        key=hashlib.sha256(json.dumps([work.task_id,work.role,work.prompt,work.output_tokens],
            ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
        digest=hashlib.sha256(json.dumps(tokens,separators=(",",":")).encode()).hexdigest()
        return key,digest

    def _pin_tokens(self,work,tokens,*,register):
        key,digest=self._token_identity(work,tokens)
        with self._token_lock:
            previous=self._token_pins.get(key)
            if previous is None:
                if not register or len(self._token_pins)>=2048:
                    raise AdmissionUnavailable("native token identity not pinned")
                self._token_pins[key]=digest
            elif previous!=digest:
                raise AdmissionUnavailable("native token sequence drift")

    def count_tokens(self,profile,work):
        self._current(self.target,profile)
        deadline=time.monotonic()+15
        self._inspect(deadline)
        tokens=self._tokens(work,deadline,planning=True)
        self._current(self.target,profile)
        # Oversized candidates can be measured, but are never pinned for dispatch.
        if len(tokens)<=self.profile.measured_context_per_slot:
            self._pin_tokens(work,tokens,register=True)
        return len(tokens)

    def token_sequence_sha256(self,work):
        """Return the exact token-ID sequence pinned by count_tokens."""
        key,_=self._token_identity(work,[])
        with self._token_lock:
            return self._token_pins.get(key)

    def __call__(self,target,call,slot,epoch,planned,deadline):
        self._current(target,self.profile)
        if (type(slot) is not int or not 0<=slot<self.profile.measured_slots
            or type(epoch) is not int or epoch<=0 or not isinstance(call,str) or not call
            or type(planned.work.output_tokens) is not int
            or not 1<=planned.work.output_tokens<=32768):
            raise AdmissionUnavailable("invalid native invocation")
        self._inspect(deadline,slot)
        tokens=self._tokens(planned.work,deadline)
        if (len(tokens)!=planned.prompt_tokens
            or len(tokens)+planned.work.output_tokens+1024>self.profile.measured_context_per_slot):
            raise AdmissionUnavailable("native token budget drift")
        self._pin_tokens(planned.work,tokens,register=False)
        self._inspect(deadline,slot)
        # Send the counted token IDs, not a second independently templated string.
        # No user-controlled endpoint, sampler flags, tools, or slot arguments.
        r=self._call("/completion",deadline,{"prompt":tokens,"id_slot":slot,
            "n_predict":planned.work.output_tokens,"temperature":0,"stream":False,
            "cache_prompt":False})
        if (not isinstance(r,dict) or r.get("model")!=self.profile.model
            or type(r.get("id_slot")) is not int or r["id_slot"]!=slot
            or r.get("stop") is not True or type(r.get("truncated")) is not bool
            or r.get("stop_type") not in ("eos","word","limit")
            or type(r.get("tokens_evaluated")) is not int
            or type(r.get("tokens_predicted")) is not int
            or not isinstance(r.get("content"),str)):
            raise AdmissionUnavailable("native terminal identity unavailable")
        self._inspect(deadline,slot)
        # Even if the terminal response is invalid for delivery, preserve its
        # observed terminal identity so the broker can release the physical slot.
        content=r["content"]
        inline=bool(re.search(r"<\s*/?\s*(think|analysis|reasoning)\b",content,re.I))
        unexpected=any(r.get(k) for k in ("reasoning_content","reasoning"))
        # No custom stop strings were requested: a word stop is terminal,
        # but must not be accepted as a complete answer.
        finish="length" if r["truncated"] or r["stop_type"]=="limit" else (
            "stop" if r["stop_type"]=="eos" else "unexpected_stop")
        return Terminal(call,target.pin.runtime_instance_id,target.generation,slot,epoch,
                        self.profile.model,content,r["tokens_evaluated"],r["tokens_predicted"],
                        finish,True,inline or unexpected)
