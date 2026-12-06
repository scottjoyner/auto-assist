#!/usr/bin/env python3
"""Synthetic end-to-end rolling retention qualification; no production data."""
import argparse
import hashlib
import json
import os
import resource
import secrets
import sqlite3
import subprocess
import time
from pathlib import Path

from assistx.heavy_graph_archive import GraphSegmentArchive
from assistx.heavy_graph_delivery import GraphDelivery
from assistx.heavy_graph_inbox import ExecutionProjectionInbox
from assistx.heavy_graph_restore import GraphArchiveReader, restore_archive
from assistx.heavy_graph_retention import audit_inbox_retention, reclaim_archived_inbox_segment
from assistx.heavy_graph_staging_sink import ExecutionGraphStagingSink
from assistx.heavy_staging_retention import audit_staging_retention, reclaim_archived_staging_segment


def run(root,*,cycles=10,tasks_per_cycle=300,guard=None):
    if not root.is_absolute() or type(cycles) is not int or not 2<=cycles<=100 or type(tasks_per_cycle) is not int or not 34<=tasks_per_cycle<=300 or cycles*tasks_per_cycle>10000:raise ValueError('bounded synthetic benchmark policy')
    def check():
        if guard is not None and guard() is not True:raise RuntimeError('benchmark host pressure HOLD')
    check();root.mkdir(mode=0o700,exist_ok=False);(root/'archive').mkdir(mode=0o700)
    owner_key,transport_key,archive_key=(secrets.token_bytes(32) for _ in range(3));allow=lambda *_:True
    cap=tasks_per_cycle*3
    def open_pipeline():
        inbox=ExecutionProjectionInbox(root/'inbox.db',source_id='rolling-fixture',owner='synthetic',key=owner_key,authorize=allow,max_events=cap)
        delivery=GraphDelivery(inbox,destination='rolling-fixture',key=transport_key,authorize=allow)
        sink=ExecutionGraphStagingSink(root/'staging.db',binding=delivery.binding,key=transport_key,authorize=allow,max_events=cap)
        archive=GraphSegmentArchive(root/'archive',source=sink,key=archive_key,authorize=allow)
        return inbox,delivery,sink,archive
    def tag(kind,n):return hashlib.sha256(f'{kind}:{n}'.encode()).hexdigest()
    inbox,delivery,sink,archive=open_pipeline();cursor=0;reports=[];last=None;began=time.monotonic()
    for cycle in range(cycles):
        check();start=time.monotonic();base=cycle*tasks_per_cycle
        for n in range(base,base+tasks_per_cycle,30):
            events=[]
            for task in range(n,min(n+30,base+tasks_per_cycle)):
                for j,(prev,status) in enumerate(((None,'queued'),('queued','running'),('running','completed'))):
                    event={'schema':'heavy-execution-transition.v1','event_id':tag('event',task*3+j),'task_ref':tag('task',task),'previous':prev,'status':status,'observed_at':1700000000.0+task+j/10}
                    if status=='completed':event.update(artifact_ref=tag('artifact',task),worker_receipt_count=1)
                    events.append(event)
            end=cursor+len(events);inbox.apply_page(cursor,{'events':events,'next_after':end,'has_more':False,'delivery':'requires_idempotent_destination_ack'})
            batch=delivery.pending(limit=100);ack=sink.accept(batch)
            if last is not None:assert sink.accept(last[0])==last[1];last=None
            assert delivery.acknowledge(ack)['cursor']==end;cursor=end;last=(batch,ack)
        assert sink.health()['events']==cursor
        check();sealed=archive.tick();assert sealed['cursor']==cursor and archive.tick()['status']=='idle'
        # This is a synthetic trust anchor, held independently in process memory.
        reader=GraphArchiveReader(root/'archive',source_binding=sink.binding,source_key=transport_key,key=archive_key,authorize=allow,expected_cursor=cursor,expected_head=sealed['digest'])
        ir=reclaim_archived_inbox_segment(delivery,reader,authorize=allow);sr=reclaim_archived_staging_segment(sink,reader,authorize=allow)
        assert ir['removed_payloads']==sr['removed_events']==cap
        assert sink.accept(last[0])==last[1] and delivery.pending() is None
        inbox,delivery,sink,archive=open_pipeline();h=sink.health();assert h['hot_events']==0 and h['events']==cursor and h['nodes']=={}
        with sqlite3.connect(inbox.path) as c:assert c.execute('SELECT count(*) FROM inbox_task').fetchone()[0]==0 and c.execute('SELECT count(*) FROM inbox_retired_task').fetchone()[0]==(cycle+1)*tasks_per_cycle
        with sqlite3.connect(sink.path) as c:assert c.execute('SELECT count(*) FROM staging_retired_task').fetchone()[0]==(cycle+1)*tasks_per_cycle
        with sqlite3.connect(inbox.path) as c:assert c.execute('SELECT count(*) FROM inbox_event').fetchone()[0]==0
        reports.append({'cycle':cycle+1,'cursor':cursor,'seconds':time.monotonic()-start,'inbox_bytes':inbox.path.stat().st_size,'staging_bytes':sink.path.stat().st_size})
    elapsed=time.monotonic()-began;check();ia=audit_inbox_retention(delivery,reader,authorize=allow);sa=sink.audit_counts();sta=audit_staging_retention(sink,reader,authorize=allow);aa=archive.audit()
    assert ia['hot_payloads']==0 and ia['total_events']==cursor and sa['status']=='verified' and sta['status']=='verified' and sta['retired_tasks']==cycles*tasks_per_cycle and aa['cursor']==cursor
    check();sink.path.rename(root/'staging.offline.db');t=time.monotonic();restored=restore_archive(reader,root/'restored.db',authorize=allow);restore_seconds=time.monotonic()-t
    assert restored['cursor']==cursor and restored['counts']['transition']==cursor and restored['counts']['artifact']==cycles*tasks_per_cycle and restored['counts']['edges']==4*cycles*tasks_per_cycle
    report={'schema':'heavy-rolling-retention-benchmark.v1','synthetic_source':True,'production_graph':False,'synthetic_keys_ephemeral':True,'hot_event_capacity_per_layer':cap,'cycles':cycles,'tasks':cycles*tasks_per_cycle,'transitions':cursor,'capacity_multiple':cursor/cap,'elapsed_seconds':elapsed,'transitions_per_second':cursor/elapsed,'restore_seconds':restore_seconds,'archive_segments':aa['segments'],'archive_bytes':sum(p.stat().st_size for p in (root/'archive').glob('segment-*.json')),'inbox_reusable_bytes':ia['sqlite_reusable_page_bytes'],'inbox_hot_events':ia['hot_payloads'],'staging_hot_events':0,'retired_tasks':sta['retired_tasks'],'restored_counts':restored['counts'],'peak_rss_kib_linux':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,'source_unavailable_during_restore':True,'content_audit':restored['status'],'cycle_measurements':reports}
    (root/'report.json').write_text(json.dumps(report,indent=2,allow_nan=False)+'\n');return report

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',type=Path,required=True);parser.add_argument('--cycles',type=int,default=10);parser.add_argument('--tasks-per-cycle',type=int,default=300);parser.add_argument('--require-x1-pressure-pass',action='store_true');args=parser.parse_args();os.umask(0o077)
    def guard():
        p=subprocess.run(['/usr/bin/python3','/home/scott/.local/libexec/fleet-launch-pressure-guard-v1.py'],capture_output=True,text=True,timeout=5);return p.returncode==0 and p.stdout.strip()=='FLEET_LAUNCH_PASS'
    print(json.dumps(run(args.output,cycles=args.cycles,tasks_per_cycle=args.tasks_per_cycle,guard=guard if args.require_x1_pressure_pass else None),sort_keys=True))
