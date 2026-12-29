"""MC-FLEET-003R: bounded pre-render native chunk intent and coordinator execution."""
import hashlib
import json
from pathlib import Path
import shutil
import tempfile

from authenticated_completion import AuthenticatedStore
from clock_reference import tick
from restart_reference import pack, unpack
from worker_receipt import Receipt, verify
import media_native_profile as native

RECIPE='mc-native-lossless-h264-crf0-cpu1-v1'
RENDERER_BLOB='715af42926ba966bcf6dc0b559fbf2f579efb89c'
MAX_SPEC=4096

def intent(plan,*,work_bytes):
    needed=native.admit(plan,work_bytes)
    w,h=plan.dimensions()
    return native.canonical(dict(schema='mc-native-prerender-intent-v1',
        scope='SYNTHETIC_FIXTURE_ONLY',recipe=RECIPE,renderer_git_blob=RENDERER_BLOB,
        source_sha256=plan.source_sha256,source_bytes=plan.raw_bytes(),profile=plan.profile,
        width=w,height=h,frames=plan.frames,fps=native.FPS,pixel_format='yuv420p',
        output_codec='h264',audio='NONE',threads=1,work_bytes=work_bytes,
        planned_scratch=needed,max_output_bytes=native.MAX_OUTPUT,
        publication='HOLD',privacy='PENDING',rights='UNVERIFIED',human_approved=False))

def check(spec,expected_pin):
    if type(spec) is not bytes or not 1<=len(spec)<=MAX_SPEC or native.digest(spec)!=expected_pin:
        raise ValueError('intent pin or size mismatch')
    m=json.loads(spec)
    plan=native.Plan(m['profile'],m['frames'],m['source_sha256'])
    if intent(plan,work_bytes=m['work_bytes'])!=spec:
        raise ValueError('intent contract mismatch')
    return plan,m['work_bytes']

def job(spec):
    return hashlib.sha256(b'MC-NATIVE-PRERENDER-INTENT-V1\0'+spec).hexdigest()

def resource_guard(work_bytes):
    vals={line.split(':')[0]:int(line.split()[1]) for line in Path('/proc/meminfo').read_text().splitlines()
          if line.startswith(('MemAvailable:','SwapFree:'))}
    if vals['MemAvailable']<1048576 and vals['SwapFree']==0:
        raise RuntimeError('resource HOLD')
    if shutil.disk_usage(tempfile.gettempdir()).free<work_bytes+64*1024**2:
        raise RuntimeError('scratch capacity HOLD')
    return vals

def result(spec,artifact,manifest,*,expected_pin):
    plan,_=check(spec,expected_pin)
    if type(artifact) is not bytes or not 1<=len(artifact)<=native.MAX_OUTPUT or type(manifest) is not bytes or manifest!=native.manifest_for(plan,artifact):
        raise ValueError('native output contract mismatch')
    return native.canonical(dict(schema='mc-native-prerender-result-v1',intent_sha256=expected_pin,
        job=job(spec),source_sha256=plan.source_sha256,artifact_sha256=native.digest(artifact),
        artifact_bytes=len(artifact),manifest_sha256=native.digest(manifest),
        candidate_id=json.loads(manifest)['candidate_id'],publication='HOLD'))

class RenderStore(AuthenticatedStore):
    """Local trusted worker admission; lease does not cancel external effects."""
    def claim_worker(self,*args,**kwargs):
        raise RuntimeError('typed render intent required')
    def complete_worker(self,*args,**kwargs):
        raise RuntimeError('typed render result required')
    def claim_render(self,spec,*,expected_pin,epoch,expiry,worker):
        check(spec,expected_pin)
        super().claim_worker(epoch,job(spec),expiry,worker)
    def require_render_lease(self,spec,*,expected_pin,worker,epoch,now_tick):
        plan,budget=check(spec,expected_pin)
        with self._transaction():
            _,clock=self._require_epoch(epoch)
            now=tick(now_tick)
            row=self.db.execute('SELECT epoch,expiry,state FROM lease WHERE job=?',(job(spec),)).fetchone()
            assignment=self.db.execute('SELECT epoch,worker FROM worker_assignment WHERE job=?',(job(spec),)).fetchone()
            if now<clock or row is None or row[0]!=pack(epoch) or row[2]!='active' or unpack(row[1])<=now or assignment!=(pack(epoch),worker):
                raise RuntimeError('render lease refused')
        resource_guard(budget)
        return plan,budget
    def render_claimed(self,spec,source,*,expected_pin,worker,epoch,now_tick):
        plan,budget=self.require_render_lease(spec,expected_pin=expected_pin,worker=worker,epoch=epoch,now_tick=now_tick)
        return native.build(source,plan,work_bytes=budget)
    def complete_render(self,spec,source,artifact,manifest,receipt,signature,*,expected_pin,worker,epoch,key_for_worker,sample_tick):
        plan,budget=check(spec,expected_pin)
        payload=result(spec,artifact,manifest,expected_pin=expected_pin)
        if type(receipt) is not Receipt or not verify(receipt,signature,assignment=(worker,job(spec),epoch),key=key_for_worker(worker),payload=payload):
            raise ValueError('render receipt refused')
        resource_guard(budget)
        native.audit(source,plan,artifact,manifest,work_bytes=budget)
        return super().complete_worker(receipt,signature,key_for_worker=key_for_worker,payload=payload,sample_tick=sample_tick)
    def audit_render(self,spec,source,artifact,manifest,*,expected_pin,worker,epoch,key_for_worker):
        plan,budget=check(spec,expected_pin)
        payload=result(spec,artifact,manifest,expected_pin=expected_pin)
        stored=super().audit_worker(job(spec),key_for_worker=key_for_worker)
        if (stored.receipt.worker,stored.receipt.epoch,stored.payload)!=(worker,epoch,payload):
            raise ValueError('historical render scope mismatch')
        resource_guard(budget)
        native.audit(source,plan,artifact,manifest,work_bytes=budget)
        return stored
