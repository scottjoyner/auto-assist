"""Separate process claim, native CPU render, settle and recover."""
import json,sys,time
from pathlib import Path
from unittest.mock import patch
import prerender_handoff as h
import media_native_profile as n
from worker_receipt import Receipt,tag

KEY=b'r'*32
WORKER='fixture-native-cpu'
SOURCE=Path('/nas/backups/media-command/handoff/mc-014n-extended-native-20261226-2lOrnx/source-0.raw')
PLAN=n.Plan('portrait-1080p',30,'bfe72f01b83305d6866b531c116cea4e35c014e840da56d8ec08046238050dde')
SPEC=h.intent(PLAN,work_bytes=n.MAX_WORK)
PIN=n.digest(SPEC)
DB=Path('render.sqlite')
mode=sys.argv[1]
start=time.monotonic()
if mode=='claim':
    assert not Path('render.mp4').exists()
    Path('intent.json').write_bytes(SPEC)
    s=h.RenderStore.create(DB,100)
    s.claim_render(SPEC,expected_pin=PIN,epoch=0,expiry=120,worker=WORKER)
    print('CLAIM',h.job(SPEC),'intent',PIN,'scratch',json.loads(SPEC)['planned_scratch'])
else:
    assert Path('intent.json').read_bytes()==SPEC
    s=h.RenderStore(DB)
    if mode=='render':
        art,man=s.render_claimed(SPEC,SOURCE,expected_pin=PIN,worker=WORKER,epoch=0,now_tick=101)
        payload=h.result(SPEC,art,man,expected_pin=PIN)
        receipt=Receipt(WORKER,h.job(SPEC),0,n.digest(payload),len(payload))
        for name,data in [('render.mp4',art),('render-manifest.json',man),('result.json',payload),('worker.json',n.canonical(dict(receipt=receipt.__dict__,signature=tag(receipt,KEY).hex())))]:
            with Path(name).open('xb') as f:f.write(data)
        print('RENDER',len(art),n.digest(art),'frames',PLAN.frames)
    else:
        art=Path('render.mp4').read_bytes();man=Path('render-manifest.json').read_bytes()
        packet=json.loads(Path('worker.json').read_bytes());receipt=Receipt(**packet['receipt']);sig=bytes.fromhex(packet['signature'])
        def no_clock():raise AssertionError('replay sampled clock')
        state=s.state()
        original=n.run
        def guard(tool,args):
            if 'libx264' in args:raise AssertionError('encoder in audit')
            return original(tool,args)
        with patch.object(n,'run',side_effect=guard):
            result=s.complete_render(SPEC,SOURCE,art,man,receipt,sig,expected_pin=PIN,worker=WORKER,epoch=0,
                    key_for_worker=lambda _:KEY,sample_tick=(lambda:110) if mode=='complete' else no_clock)
            if mode=='complete':
                assert result=='COMMITTED';s.restart(0)
            elif mode=='restore':
                assert result=='EXACT_REPLAY' and s.state()==state
                saved=s.audit_render(SPEC,SOURCE,art,man,expected_pin=PIN,worker=WORKER,epoch=0,key_for_worker=lambda _:KEY)
                assert saved.payload==Path('result.json').read_bytes()
                assert s.db.execute('pragma integrity_check').fetchall()==[('ok',)]
            else:raise ValueError('mode')
        assert s.db.execute('SELECT publication FROM completion').fetchall()==[('HOLD',)]
        print(result,'state',s.state(),'publication HOLD')
s.close()
print('seconds',round(time.monotonic()-start,3))
