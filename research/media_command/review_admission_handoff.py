"""MC-FLEET-003Q: typed fixture review admission into the existing coordinator.

The independently retained head is caller policy. This is not a live witness,
pre-render scheduler, production authorization or distributed transaction.
"""
import json
import hashlib
from dataclasses import dataclass

from authenticated_completion import AuthenticatedStore
from worker_receipt import Receipt, verify
import media_custody_review_export as export
import media_native_assembly as n


@dataclass(frozen=True)
class Policy:
    export_sha256: str
    head: export.Head


def descriptor(data,args,pins,key_for_review,*,policy):
    if type(policy) is not Policy:
        raise ValueError('trusted review policy required')
    _,report=export.inspect(data,args,pins,key_for_review,
        expected_sha256=policy.export_sha256,expected_head=policy.head)
    model=json.loads(report)
    if (model['authenticated_responses']!=policy.head.count or
        model['publication']!='HOLD' or model['human_approved'] is not False):
        raise ValueError('fixture review scope refused')
    return n.canonical(dict(schema='mc-fleet-fixture-review-admission-v1',
        dispatch_sha256=pins['dispatch_pin'],export_sha256=policy.export_sha256,
        head_sha256=policy.head.sha256,response_count=policy.head.count,
        report_sha256=n.digest(report),publication='HOLD',privacy='PENDING',
        rights='UNVERIFIED',human_approved=False))


def job(payload):
    return hashlib.sha256(b'MC-FLEET-FIXTURE-REVIEW-ADMISSION-V1\0'+payload).hexdigest()


class ReviewAdmissionStore(AuthenticatedStore):
    """Trusted local typed adapter; worker custody uses the existing transaction."""
    def claim_worker(self,*args,**kwargs):
        raise RuntimeError('typed review admission required')

    def complete_worker(self,*args,**kwargs):
        raise RuntimeError('typed review admission required')

    def claim_review(self,data,args,pins,key_for_review,*,policy,epoch,expiry,worker):
        payload=descriptor(data,args,pins,key_for_review,policy=policy)
        super().claim_worker(epoch,job(payload),expiry,worker)
        return payload

    def complete_review(self,data,args,pins,key_for_review,receipt,signature,*,policy,
                        worker,epoch,key_for_worker,sample_tick):
        payload=descriptor(data,args,pins,key_for_review,policy=policy)
        if type(receipt) is not Receipt or not verify(receipt,signature,
                assignment=(worker,job(payload),epoch),key=key_for_worker(worker),payload=payload):
            raise ValueError('review worker receipt refused')
        return super().complete_worker(receipt,signature,key_for_worker=key_for_worker,
                                       payload=payload,sample_tick=sample_tick)

    def audit_review(self,data,args,pins,key_for_review,*,policy,worker,epoch,key_for_worker):
        payload=descriptor(data,args,pins,key_for_review,policy=policy)
        stored=super().audit_worker(job(payload),key_for_worker=key_for_worker)
        if (stored.receipt.worker,stored.receipt.epoch,stored.payload)!=(worker,epoch,payload):
            raise ValueError('historical review scope mismatch')
        return stored
