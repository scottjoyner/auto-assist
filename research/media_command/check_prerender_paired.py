"""MC-FLEET-003T: paired native render/reuse qualification; synthetic fixtures only."""
import hashlib,json,statistics,time,platform,subprocess
from pathlib import Path
from unittest.mock import patch
import prerender_handoff as h
import prerender_reuse as r
import media_native_profile as n
from worker_receipt import Receipt,tag

ROOT=Path('/nas/backups/media-command/handoff/mc-014n-extended-native-20261226-2lOrnx')
ROOT_PIN='8e9e90f57d79bde9fc0ce58ef7833ca9a748c105df8fcd202fb950728c39b4af'
WORKER='fixture-native-cpu'
KEY=b'r'*32
def sha(path):
    with path.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def settle(s,spec,pin,source,a,m):
    payload=h.result(spec,a,m,expected_pin=pin)
    receipt=Receipt(WORKER,h.job(spec),0,n.digest(payload),len(payload))
    assert s.complete_render(spec,source,a,m,receipt,tag(receipt,KEY),expected_pin=pin,
        worker=WORKER,epoch=0,key_for_worker=lambda _:KEY,sample_tick=lambda:110)=='COMMITTED'
    return payload
def timed(fn):
    t=time.monotonic_ns();v=fn();return v,time.monotonic_ns()-t
def run():
    assert sha(ROOT/'SHA256SUMS')==ROOT_PIN
    pins={name:hash for hash,name in (line.split('  ',1) for line in (ROOT/'SHA256SUMS').read_text().splitlines())}
    cases=[]
    for i in range(4):
        source=ROOT/f'source-{i}.raw'; ap=ROOT/f'chunk-{i}.mp4'; mp=ROOT/f'chunk-{i}.json'
        for p in (source,ap,mp): assert sha(p)==pins[p.name]
        a,m=ap.read_bytes(),mp.read_bytes()
        plan=n.Plan('portrait-1080p',30,pins[source.name])
        spec=h.intent(plan,work_bytes=n.MAX_WORK);pin=n.digest(spec)
        db=Path(f'prior-{i}.sqlite')
        t=time.monotonic_ns()
        # Enrollment is a new audited fixture receipt, NOT a historical producer receipt.
        prior=h.RenderStore.create(db,100)
        prior.claim_render(spec,expected_pin=pin,epoch=0,expiry=120,worker=WORKER)
        expected=settle(prior,spec,pin,source,a,m)
        prior.restart(0);prior.close()
        enrollment=time.monotonic_ns()-t
        before=sha(db)
        pairs=[]
        for rep in range(2):
            order=('fresh','reuse') if (i+rep)%2==0 else ('reuse','fresh')
            results={}
            for strategy in order:
                dest=Path(f'case-{i}-{rep}-{strategy}.sqlite')
                s=r.ReuseRenderStore.create(dest,100)
                _,claim=timed(lambda:s.claim_render(spec,expected_pin=pin,epoch=0,expiry=120,worker=WORKER))
                calls=[]
                orig=n.run
                def guard(tool,args):
                    if 'libx264' in args:
                        calls.append('encode')
                        if strategy=='reuse':raise AssertionError('reuse encoded')
                    return orig(tool,args)
                prior=h.RenderStore(db)
                with patch.object(n,'run',side_effect=guard):
                    if strategy=='fresh':
                        (art,man),execution=timed(lambda:s.render_claimed(spec,source,expected_pin=pin,worker=WORKER,epoch=0,now_tick=101))
                    else:
                        (art,man),execution=timed(lambda:s.reuse_claimed(spec,source,a,m,prior,expected_pin=pin,worker=WORKER,epoch=0,now_tick=101,
                            prior_worker=WORKER,prior_epoch=0,key_for_prior_worker=lambda _:KEY,
                            artifact_pin=pins[ap.name],manifest_pin=pins[mp.name]))
                prior.close()
                assert sha(db)==before and art==a and man==m
                payload,settlement=timed(lambda:settle(s,spec,pin,source,art,man))
                assert payload==expected
                t=time.monotonic_ns()
                s.restart(0);s.close();s=r.ReuseRenderStore(dest)
                def audit_guard(tool,args):
                    if 'libx264' in args:raise AssertionError('recovery encoded')
                    return orig(tool,args)
                with patch.object(n,'run',side_effect=audit_guard):
                    saved=s.audit_render(spec,source,art,man,expected_pin=pin,worker=WORKER,epoch=0,key_for_worker=lambda _:KEY)
                assert saved.payload==expected and s.state()==(1,110)
                assert s.db.execute('pragma integrity_check').fetchall()==[('ok',)]
                s.close()
                recovery=time.monotonic_ns()-t
                assert len(calls)==(strategy=='fresh')
                results[strategy]=dict(claim_ns=claim,execution_ns=execution,settlement_ns=settlement,recovery_ns=recovery,
                    total_ns=claim+execution+settlement+recovery,encoder_invocations=len(calls),database_sha256=sha(dest),
                    result_sha256=n.digest(payload))
            assert results['fresh']['result_sha256']==results['reuse']['result_sha256']
            pairs.append(dict(repetition=rep,order=order,results=results))
            print('PAIR',i,rep,order,results['fresh']['total_ns'],results['reuse']['total_ns'],flush=True)
        cases.append(dict(source_index=i,source_sha256=pins[source.name],intent_sha256=pin,artifact_sha256=pins[ap.name],
            manifest_sha256=pins[mp.name],retained_bytes=len(a)+len(m),enrollment_ns=enrollment,prior_db_sha256=before,pairs=pairs))
    pairs=[p['results'] for c in cases for p in c['pairs']]
    fresh=[p['fresh']['total_ns'] for p in pairs]; reuse=[p['reuse']['total_ns'] for p in pairs]
    report=dict(schema='mc-native-render-paired-competition-v1',host=platform.node(),python=platform.python_version(),
        ffmpeg=subprocess.check_output(['ffmpeg','-version'],text=True).splitlines()[0],source_archive_manifest_sha256=ROOT_PIN,
        cases=cases,summary=dict(pairs=len(pairs),fresh_total_ns=sum(fresh),reuse_total_ns=sum(reuse),
            fresh_median_ns=statistics.median(fresh),reuse_median_ns=statistics.median(reuse),
            reuse_wins=sum(r<f for f,r in zip(fresh,reuse,strict=True)),enrollment_total_ns=sum(c['enrollment_ns'] for c in cases),
            retained_bytes=sum(c['retained_bytes'] for c in cases),fresh_encodes=len(pairs),reuse_encodes=0),
        fixture_only=True,publication='HOLD',promotion_authorized=False,execution_authorized=False)
    Path('paired-competition.json').write_bytes(n.canonical(report))
    print('SUMMARY',json.dumps(report['summary'],sort_keys=True),flush=True)
if __name__=='__main__':run()
