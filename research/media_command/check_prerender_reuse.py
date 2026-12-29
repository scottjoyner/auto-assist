"""Compare fresh rendering and verified reuse including settlement and recovery."""
import json,time
from pathlib import Path
from unittest.mock import patch
import prerender_handoff as h
import prerender_reuse as r
import media_native_profile as n
from worker_receipt import Receipt,tag
P=Path
KEY=b'r'*32
WORKER='fixture-native-cpu'
SOURCE=P('/nas/backups/media-command/handoff/mc-014n-extended-native-20261226-2lOrnx/source-0.raw')
spec=P('intent.json').read_bytes()
pin='28c282d13094df55d5b6c672e4ba71975a994df3914ff769b91ba7a70d8f6a2a'
prior=h.RenderStore(P('render.sqlite'))
before=n.digest(P('render.sqlite').read_bytes())
rows=[]
for strategy in ('fresh','reuse'):
    s=r.ReuseRenderStore.create(P(strategy+'.sqlite'),100)
    t=time.monotonic_ns()
    s.claim_render(spec,expected_pin=pin,epoch=0,expiry=120,worker=WORKER)
    claim=time.monotonic_ns()-t
    t=time.monotonic_ns()
    original=n.run
    calls=[]
    def guard(tool,args):
        if 'libx264' in args:
            calls.append('encode')
            if strategy=='reuse':raise AssertionError('reuse encoded')
        return original(tool,args)
    with patch.object(n,'run',side_effect=guard):
        if strategy=='fresh':
            a,m=s.render_claimed(spec,SOURCE,expected_pin=pin,worker=WORKER,epoch=0,now_tick=101)
        else:
            a,m=s.reuse_claimed(spec,SOURCE,P('render.mp4').read_bytes(),P('render-manifest.json').read_bytes(),prior,
                expected_pin=pin,worker=WORKER,epoch=0,now_tick=101,prior_worker=WORKER,prior_epoch=0,key_for_prior_worker=lambda _:KEY,
                artifact_pin='4d41870f9acf78bc30cdd89fb42cc000458ebcd0dbe0b287e3aa08fbdd8ea802',
                manifest_pin='f934988a8c9db7a1425c68f68cb58188af3f83feeafa57f063af0c2589778425')
    compute=time.monotonic_ns()-t
    assert a==P('render.mp4').read_bytes() and m==P('render-manifest.json').read_bytes()
    t=time.monotonic_ns()
    payload=h.result(spec,a,m,expected_pin=pin)
    receipt=Receipt(WORKER,h.job(spec),0,n.digest(payload),len(payload))
    assert s.complete_render(spec,SOURCE,a,m,receipt,tag(receipt,KEY),expected_pin=pin,worker=WORKER,epoch=0,key_for_worker=lambda _:KEY,sample_tick=lambda:110)=='COMMITTED'
    settle=time.monotonic_ns()-t
    t=time.monotonic_ns()
    s.restart(0);s.close()
    s=r.ReuseRenderStore(P(strategy+'.sqlite'))
    saved=s.audit_render(spec,SOURCE,a,m,expected_pin=pin,worker=WORKER,epoch=0,key_for_worker=lambda _:KEY)
    assert saved.payload==payload and s.state()==(1,110)
    assert s.db.execute('pragma integrity_check').fetchall()==[('ok',)]
    s.close()
    recovery=time.monotonic_ns()-t
    row=dict(strategy=strategy,claim_ns=claim,execution_ns=compute,settlement_ns=settle,recovery_ns=recovery,
        total_ns=claim+compute+settle+recovery,encoder_invocations=len(calls),
        retained_artifact_bytes=0 if strategy=='fresh' else len(a)+len(m),result_sha256=n.digest(payload))
    rows.append(row)
prior.close()
assert n.digest(P('render.sqlite').read_bytes())==before
assert rows[0]['result_sha256']==rows[1]['result_sha256']
report=dict(schema='mc-native-render-competition-v1',intent_sha256=pin,fixture_only=True,frames=30,
    candidates=rows,logical_retention_only=True,execution_authorized=False,promotion_authorized=False,publication='HOLD')
P('competition.json').write_bytes(n.canonical(report))
print(json.dumps(report,sort_keys=True))
