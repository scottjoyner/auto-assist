"""Bounded loopback HTTP transport for an independently isolated native lane.

Loopback is not an authorization or exclusivity boundary by itself. The owner
must provision exclusive upstream access and a fresh identity/authorization
callback. No discovery, arbitrary URL, retry, proxy, or redirect is supported.
"""
import asyncio
import json
import math
import re
import time

import httpx

from .lfm3_agent_canary import ToolUnavailable

_ROUTES={('GET','/slots'),('POST','/v1/chat/completions/input_tokens'),('POST','/v1/chat/completions')}


def _pairs(items):
    obj={}
    for k,v in items:
        if k in obj:raise ValueError('duplicate JSON key')
        obj[k]=v
    return obj


def _nonfinite(_):raise ValueError('nonfinite JSON')


class NativeLoopbackTransport:
    def __init__(self,*,port,owner_ready,api_key=None,max_request_bytes=4*1024**2,max_response_bytes=8*1024**2):
        if type(port) is not int or not 1024<=port<=65535 or not callable(owner_ready):raise ValueError('invalid owner transport configuration')
        if api_key is not None and (not isinstance(api_key,str) or not re.fullmatch(r'[!-~]{1,512}',api_key)):raise ValueError('invalid owner credential')
        if any(type(n) is not int or not 1024<=n<=16*1024**2 for n in (max_request_bytes,max_response_bytes)):raise ValueError('invalid transport limits')
        self._base=f'http://127.0.0.1:{port}';self._ready=owner_ready;self._key=api_key
        self._request_limit=max_request_bytes;self._response_limit=max_response_bytes

    def _authorize(self):
        try:
            if self._ready() is True:return
        except Exception:pass
        raise ToolUnavailable('identity_mismatch')

    async def _fetch(self,method,path,raw,seconds):
        headers={'Accept':'application/json','Accept-Encoding':'identity'}
        if raw is not None:headers['Content-Type']='application/json'
        if self._key is not None:headers['Authorization']='Bearer '+self._key
        async with httpx.AsyncClient(trust_env=False,follow_redirects=False,timeout=httpx.Timeout(seconds),limits=httpx.Limits(max_connections=1,max_keepalive_connections=0)) as client:
            async with client.stream(method,self._base+path,content=raw,headers=headers) as response:
                if response.status_code!=200:raise ToolUnavailable('transport')
                if response.headers.get('content-encoding','identity').lower()!='identity' or response.headers.get('content-type','').split(';',1)[0].strip().lower()!='application/json':raise ToolUnavailable('invalid_response')
                length=response.headers.get('content-length')
                if length is not None and (not length.isascii() or not length.isdigit() or int(length)>self._response_limit):raise ToolUnavailable('invalid_response')
                data=bytearray()
                async for chunk in response.aiter_raw():
                    if len(data)+len(chunk)>self._response_limit:raise ToolUnavailable('invalid_response')
                    data.extend(chunk)
                if length is not None and len(data)!=int(length):raise ToolUnavailable('incomplete')
                value=json.loads(data.decode('utf-8'),object_pairs_hook=_pairs,parse_constant=_nonfinite)
                if not isinstance(value,list if path=='/slots' else dict):raise ToolUnavailable('invalid_response')
                return value

    async def _bounded(self,method,path,raw,seconds):
        return await asyncio.wait_for(self._fetch(method,path,raw,seconds),timeout=seconds)

    def __call__(self,method,path,body,seconds):
        began=time.monotonic()
        if (method,path) not in _ROUTES or type(seconds) not in (float,int) or not math.isfinite(seconds) or not 0<seconds<=300 or (method=='GET' and body is not None) or (method=='POST' and not isinstance(body,dict)):
            raise ToolUnavailable('invalid_response')
        self._authorize()
        try:
            raw=None if body is None else json.dumps(body,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode('utf-8')
            if raw is not None and len(raw)>self._request_limit:raise ToolUnavailable('invalid_response')
            remaining=seconds-(time.monotonic()-began)
            if remaining<=0:raise ToolUnavailable('timeout')
            # This synchronous owner adapter belongs on worker threads, not an event loop.
            try:asyncio.get_running_loop()
            except RuntimeError:pass
            else:raise ToolUnavailable('transport')
            value=asyncio.run(self._bounded(method,path,raw,remaining))
        except ToolUnavailable:raise
        except (TimeoutError,httpx.TimeoutException):raise ToolUnavailable('timeout') from None
        except (ValueError,UnicodeError,OverflowError,RecursionError):raise ToolUnavailable('invalid_response') from None
        except Exception:raise ToolUnavailable('transport') from None
        self._authorize()
        if time.monotonic()-began>seconds:raise ToolUnavailable('timeout')
        return value
