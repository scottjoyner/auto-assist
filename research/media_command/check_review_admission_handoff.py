"""Separate-process fixture coordinator admission and recovery."""
import json,sys
from pathlib import Path
import check_custody_review_response as f
import media_custody_review_export as e
import media_native_assembly as n
import review_admission_handoff as h
from worker_receipt import Receipt,tag

KEY=b'w'*32
WORKER='fixture-review-auditor'
args,tasks,registry,responses=f.fixture()
key=lambda *k:registry.get(k)
data=Path('journal-export.json').read_bytes()
p=json.loads(Path('external-head.json').read_bytes())
assert n.digest(Path('external-head.json').read_bytes())=='d0e8ad7ef03fb4633f501caa6173d4f78f98a7eaaf7e602700d27ad8b1cb0533'
policy=h.Policy(p['export_sha256'],e.Head(p['count'],p['head_sha256']))
payload=h.descriptor(data,args,f.PINS,key,policy=policy)
path=Path('admission.sqlite')
mode=sys.argv[1]
if mode=='claim':
    s=h.ReviewAdmissionStore.create(path,100)
    assert s.claim_review(data,args,f.PINS,key,policy=policy,epoch=0,expiry=120,worker=WORKER)==payload
    receipt=Receipt(WORKER,h.job(payload),0,n.digest(payload),len(payload))
    Path('admission-packet.json').write_bytes(n.canonical(dict(receipt=receipt.__dict__,signature=tag(receipt,KEY).hex())))
    s.close()
    print('CLAIM',h.job(payload),len(payload))
else:
    packet=json.loads(Path('admission-packet.json').read_bytes())
    receipt=Receipt(**packet['receipt']);signature=bytes.fromhex(packet['signature'])
    s=h.ReviewAdmissionStore(path)
    def no_clock(): raise AssertionError('historical replay sampled clock')
    state=s.state()
    result=s.complete_review(data,args,f.PINS,key,receipt,signature,policy=policy,worker=WORKER,
        epoch=0,key_for_worker=lambda _:KEY,sample_tick=(lambda:110) if mode=='complete' else no_clock)
    if mode=='complete':
        assert result=='COMMITTED'
        s.restart(0)
    elif mode=='restore':
        assert result=='EXACT_REPLAY' and s.state()==state
        custody=s.audit_review(data,args,f.PINS,key,policy=policy,worker=WORKER,epoch=0,key_for_worker=lambda _:KEY)
        assert custody.payload==payload and custody.signature==signature
        assert s.db.execute('PRAGMA integrity_check').fetchall()==[('ok',)]
    else: raise ValueError('mode')
    assert s.db.execute('SELECT publication FROM completion').fetchall()==[('HOLD',)]
    print(result,'state',s.state(),'publication HOLD')
    s.close()
