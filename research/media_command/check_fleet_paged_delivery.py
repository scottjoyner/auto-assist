"""Physical coordinator handoff; public deterministic fixture key only."""
import json
from pathlib import Path
import sys
from unittest.mock import patch

from worker_receipt import Receipt,tag
import paged_delivery_handoff as h
import media_av_delivery as media

KEY=b'm'*32
WORKER='fixture-x1-370'
def key_for(worker):
    if worker!=WORKER: raise ValueError('fixture worker unknown')
    return KEY

def require(ok,label):
    if not ok: raise RuntimeError(label)

def no_clock():
    raise RuntimeError('historical replay sampled clock')

def read_receipt(path):
    obj=json.loads(path.read_bytes())
    return Receipt(**obj['receipt']),bytes.fromhex(obj['signature'])

def encoder_guard(tool,args):
    if 'libx264' in args or 'aac' in args: raise AssertionError('unexpected encoder')
    return original(tool,args)

mode,root,work,pin=sys.argv[1],Path(sys.argv[2]),Path(sys.argv[3]),sys.argv[4]
bundle=h.load(root,pin)
payload=h.descriptor(bundle,expected_policy=pin)
db=work/'coordinator.sqlite'
packet=work/'worker.json'
original=media.run
if mode=='worker':
    with patch.object(media,'run',side_effect=encoder_guard):
        report=h.audit_media(bundle,expected_policy=pin)
    receipt=Receipt(WORKER,h.job(payload),0,media.digest(payload),len(payload))
    packet.write_bytes(media.canonical(dict(receipt=receipt.__dict__,signature=tag(receipt,KEY).hex())))
    print('worker audited physical delivery; job='+receipt.job+' descriptor_bytes='+str(len(payload)))
elif mode=='accept':
    receipt,signature=read_receipt(packet)
    store=h.DeliveryStore.create(db,100)
    try:
        store.claim_worker(0,receipt.job,120,WORKER)
        with patch.object(h,'audit_media',side_effect=AssertionError('invalid receipt reached audit')):
            try:
                store.complete_delivery(bundle,receipt,bytes(32),expected_policy=pin,worker=WORKER,
                    epoch=0,key_for_worker=key_for,sample_tick=lambda:110)
            except ValueError: pass
            else: raise RuntimeError('bad receipt accepted')
        with patch.object(media,'run',side_effect=encoder_guard):
            result=store.complete_delivery(bundle,receipt,signature,expected_policy=pin,worker=WORKER,
                epoch=0,key_for_worker=key_for,sample_tick=lambda:110)
        require(result=='COMMITTED','completion')
        require(store.db.execute('SELECT publication FROM completion').fetchall()==[('HOLD',)],'gate')
        store.restart(0)
        print('coordinator COMMITTED; wrong signature refused; restart epoch='+str(store.state()[0]))
    finally: store.close()
elif mode=='restore':
    receipt,signature=read_receipt(packet)
    store=h.DeliveryStore(db)
    try:
        state=store.state()
        with patch.object(media,'run',side_effect=encoder_guard):
            custody,report=store.audit_delivery(bundle,expected_policy=pin,worker=WORKER,epoch=0,key_for_worker=key_for)
            result=store.complete_delivery(bundle,receipt,signature,expected_policy=pin,worker=WORKER,
                epoch=0,key_for_worker=key_for,sample_tick=no_clock)
        require(custody.payload==payload and custody.signature==signature and result=='EXACT_REPLAY','custody replay')
        require(store.state()==state,'replay mutated state')
        require(store.db.execute('PRAGMA integrity_check').fetchall()==[('ok',)],'integrity')
        print('historical custody and physical audit PASS; EXACT_REPLAY; state unchanged')
        print('metrics='+json.dumps(report['metrics'],sort_keys=True))
        print('publication=HOLD')
    finally: store.close()
else: raise ValueError('mode')
