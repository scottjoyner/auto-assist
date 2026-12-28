"""MC-FLEET-003: trusted-local paged delivery admission into Auto-Assist.

Only the compact pinned descriptor is stored in the coordinator. Media stays
in the external fixture archive; historical audit requires those bytes.
"""
import json
from pathlib import Path
import hashlib
from dataclasses import dataclass

from authenticated_completion import AuthenticatedStore
from worker_receipt import Receipt, verify

import media_native_timeline as timeline
import media_paged_av as av
import media_paged_delivery as delivery
import media_av_delivery as media

LIMITS={
    'page-0.mp4':64*1024**2,'page-1.mp4':64*1024**2,
    'page-0.json':32768,'page-1.json':32768,
    'page-0.pcm':264600,'page-1.pcm':264600,
    'timeline.mp4':timeline.MAX_MEDIA,'timeline.json':timeline.MAX_RECORD,
    'master.mp4':av.MAX_AV,'master.json':timeline.MAX_RECORD,
    'captions.vtt':4096,'delivery.mp4':delivery.MAX_OUTPUT,'delivery.json':32768,
}
MAX_BUNDLE=320*1024**2


@dataclass(frozen=True)
class Bundle:
    policy: bytes
    members: tuple

    def checked(self, expected_policy):
        media.pinned(self.policy,expected_policy,8192)
        pins=json.loads(self.policy)
        if type(pins) is not dict or set(pins)!=set(LIMITS) or media.canonical(pins)!=self.policy:
            raise ValueError('fixture policy schema refused')
        if type(self.members) is not tuple or len(self.members)!=len(LIMITS):
            raise ValueError('fixture member census refused')
        data=dict(zip(LIMITS,self.members,strict=True))
        if any(type(x) is not bytes for x in data.values()) or sum(map(len,data.values()))>MAX_BUNDLE:
            raise ValueError('fixture bundle budget refused')
        for name,raw in data.items():
            media.pinned(raw,pins[name],LIMITS[name])
        return pins,data


def load(root,expected_policy):
    """Trusted local fixture directory; fixed names and bounded reads."""
    def read(name,limit):
        path=Path(root)/name
        if path.is_symlink() or not path.is_file():
            raise ValueError('fixture regular file required')
        with path.open('rb') as f:
            raw=f.read(limit+1)
        if not 1<=len(raw)<=limit:
            raise ValueError('fixture file budget refused')
        return raw
    policy=read('policy.json',8192)
    media.pinned(policy,expected_policy,8192)
    result=Bundle(policy,tuple(read(name,limit) for name,limit in LIMITS.items()))
    result.checked(expected_policy)
    return result


def descriptor(bundle,*,expected_policy):
    pins,data=bundle.checked(expected_policy)
    record=json.loads(data['delivery.json'])
    if type(record) is not dict or media.canonical(record)!=data['delivery.json']:
        raise ValueError('delivery record refused')
    # Job scope includes source timeline, audio inputs, recipe and policy.
    body=dict(schema='mc-fleet-paged-delivery-handoff-v1',policy_sha256=expected_policy,
        delivery_sha256=pins['delivery.mp4'],delivery_record_sha256=pins['delivery.json'],
        timeline_sha256=pins['timeline.mp4'],timeline_record_sha256=pins['timeline.json'],
        audio_sha256=[pins[f'page-{i}.pcm'] for i in range(2)],
        master_sha256=pins['master.mp4'],caption_sha256=pins['captions.vtt'],
        artifact_bytes=len(data['delivery.mp4']),publication='HOLD',privacy='PENDING',
        rights='UNVERIFIED',human_approved=False)
    return media.canonical(body)


def job(payload):
    return hashlib.sha256(b'MC-FLEET-PAGED-DELIVERY-V1\0'+payload).hexdigest()


def audit_media(bundle,*,expected_policy):
    pins,x=bundle.checked(expected_policy)
    pages=tuple(timeline.Page(x[f'page-{i}.mp4'],x[f'page-{i}.json'],
                    pins[f'page-{i}.mp4'],pins[f'page-{i}.json']) for i in range(2))
    segments=tuple(x[f'page-{i}.pcm'] for i in range(2))
    report=delivery.audit(pages,x['timeline.mp4'],x['timeline.json'],segments,
        x['master.mp4'],x['captions.vtt'],x['master.json'],
        artifact=x['delivery.mp4'],delivery_record=x['delivery.json'],
        master_pin=pins['master.mp4'],manifest_pin=pins['master.json'],
        artifact_pin=pins['delivery.mp4'],delivery_pin=pins['delivery.json'],
        video_pin=pins['timeline.mp4'],record_pin=pins['timeline.json'],
        audio_pins=tuple(pins[f'page-{i}.pcm'] for i in range(2)),work_bytes=av.MAX_WORK)
    if (report['frames'],report['samples'],report['publication'],report['privacy'],
        report['rights'],report['human_approved'])!=(360,264600,'HOLD','PENDING','UNVERIFIED',False):
        raise ValueError('fleet fixture delivery contract refused')
    return report


class DeliveryStore(AuthenticatedStore):
    """Typed local admission; no transport or real worker key lifecycle."""
    def complete_worker(self,*args,**kwargs):
        raise RuntimeError('typed paged delivery required')

    def complete_delivery(self,bundle,receipt,signature,*,expected_policy,worker,epoch,
                          key_for_worker,sample_tick):
        payload=descriptor(bundle,expected_policy=expected_policy)
        if type(receipt) is not Receipt or not verify(receipt,signature,
                assignment=(worker,job(payload),epoch),key=key_for_worker(worker),payload=payload):
            raise ValueError('delivery receipt refused')
        audit_media(bundle,expected_policy=expected_policy)
        # Parent store independently checks assignment, receipt, epoch and lease
        # in its atomic transaction, including exact historical replay.
        return super().complete_worker(receipt,signature,key_for_worker=key_for_worker,
                                       payload=payload,sample_tick=sample_tick)

    def audit_delivery(self,bundle,*,expected_policy,worker,epoch,key_for_worker):
        payload=descriptor(bundle,expected_policy=expected_policy)
        stored=super().audit_worker(job(payload),key_for_worker=key_for_worker)
        if (stored.receipt.worker,stored.receipt.epoch,stored.payload)!=(worker,epoch,payload):
            raise ValueError('historical delivery scope mismatch')
        report=audit_media(bundle,expected_policy=expected_policy)
        return stored,report
