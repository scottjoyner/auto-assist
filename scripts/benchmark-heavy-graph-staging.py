#!/usr/bin/env python3
"""Bounded synthetic staging benchmark. No live graph, grants, or inference."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import resource
import secrets
import statistics
import subprocess
import time
from assistx.heavy_graph_inbox import ExecutionProjectionInbox
from assistx.heavy_graph_delivery import GraphDelivery
from assistx.heavy_graph_staging_sink import ExecutionGraphStagingSink


def run(root, tasks, *, guard=None, restore=False):
    if not root.is_absolute() or type(tasks) is not int or not 1 <= tasks <= 10000:
        raise ValueError('bounded absolute benchmark destination required')
    if guard is not None and guard() is not True:raise RuntimeError('benchmark host pressure HOLD')
    root.mkdir(mode=0o700, exist_ok=False)
    owner_key, transport_key = secrets.token_bytes(32), secrets.token_bytes(32)
    def open_pipeline():
        inbox = ExecutionProjectionInbox(root/'inbox.db', source_id='synthetic-benchmark', owner='fixture', key=owner_key, authorize=lambda _:True)
        delivery = GraphDelivery(inbox, destination='synthetic-staging', key=transport_key, authorize=lambda *_:True)
        sink = ExecutionGraphStagingSink(root/'staging.db', binding=delivery.binding, key=transport_key, authorize=lambda _:True)
        return inbox, delivery, sink
    def tag(kind, i): return hashlib.sha256(f'{kind}:{i}'.encode()).hexdigest()
    inbox, delivery, sink = open_pipeline()
    cursor=0; durations=[]; health_times=[]; replayed=False
    began=time.monotonic()
    for start in range(0,tasks,30):
        if guard is not None and start%300==0 and guard() is not True:
            (root/'interrupted.json').write_text(json.dumps({'status':'HOLD','committed_transitions':cursor,'synthetic_source':True,'production_graph':False})+'\n')
            raise RuntimeError('benchmark host pressure HOLD')
        events=[]
        for i in range(start,min(start+30,tasks)):
            for j,(previous,status) in enumerate(((None,'queued'),('queued','running'),('running','completed'))):
                e={'schema':'heavy-execution-transition.v1','event_id':tag('event',3*i+j),'task_ref':tag('task',i),'previous':previous,'status':status,'observed_at':1700000000.0+i+j/10}
                if status=='completed':e.update(artifact_ref=tag('artifact',i),worker_receipt_count=1)
                events.append(e)
        t=time.monotonic();end=cursor+len(events)
        inbox.apply_page(cursor,{'events':events,'next_after':end,'has_more':end<tasks*3,'delivery':'requires_idempotent_destination_ack'})
        batch=delivery.pending(limit=100);ack=sink.accept(batch)
        if not replayed and start>=tasks//2:
            inbox,delivery,sink=open_pipeline()
            assert delivery.pending()==batch and sink.accept(batch)==ack
            replayed=True
        assert delivery.acknowledge(ack)['cursor']==end
        cursor=end;durations.append(time.monotonic()-t)
        t=time.monotonic();health=sink.health();health_times.append(time.monotonic()-t)
        assert health['events']==cursor
    elapsed=time.monotonic()-began
    t=time.monotonic();audit=sink.audit_counts();audit_seconds=time.monotonic()-t
    assert audit['counts']=={'task':tasks,'transition':tasks*3,'artifact':tasks,'edges':tasks*4,'batches':len(durations)}
    assert delivery.pending() is None
    def percentile(seq,p):return sorted(seq)[min(len(seq)-1,int((len(seq)-1)*p))]
    report={'schema':'heavy-graph-staging-benchmark.v1','synthetic_source':True,'production_graph':False,'task_count':tasks,'transition_count':cursor,'nodes':tasks*5,'edges':tasks*4,'batches':len(durations),'elapsed_seconds':elapsed,'transitions_per_second':cursor/elapsed,'batch_seconds_median':statistics.median(durations),'batch_seconds_p95':percentile(durations,.95),'health_seconds_p95':percentile(health_times,.95),'health_seconds_first':health_times[0],'health_seconds_last':health_times[-1],'audit_seconds':audit_seconds,'audit_status':audit['status'],'lost_ack_restart_replayed':replayed,'peak_rss_kib_linux':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,'database_bytes':{p.name:p.stat().st_size for p in root.glob('*.db')}}
    if restore:
        from assistx.heavy_graph_archive import GraphSegmentArchive
        from assistx.heavy_graph_restore import GraphArchiveReader,restore_archive
        archive_root=root/'archive';archive_root.mkdir(mode=0o700);archive_key=secrets.token_bytes(32)
        archive=GraphSegmentArchive(archive_root,source=sink,key=archive_key,authorize=lambda _:True)
        def pressure_check():
            if guard is not None and guard() is not True:raise RuntimeError('archive benchmark host pressure HOLD')
        t=time.monotonic()
        while True:
            pressure_check();r=archive.tick()
            if r['status']=='idle':break
        anchor=archive.audit();archive_seconds=time.monotonic()-t
        pressure_check()
        last_checked=[time.monotonic()]
        def restore_guard(_):
            if time.monotonic()-last_checked[0]>=0.5:
                pressure_check();last_checked[0]=time.monotonic()
            return True
        reader=GraphArchiveReader(archive_root,source_binding=sink.binding,source_key=transport_key,key=archive_key,authorize=restore_guard,expected_cursor=anchor['cursor'],expected_head=anchor['head'])
        # Make the original source unavailable for the actual restore.
        sink.path.rename(root/'staging.offline.db')
        t=time.monotonic()
        restored=restore_archive(reader,root/'restored.db',authorize=lambda *_:True)
        restore_seconds=time.monotonic()-t
        assert restored['cursor']==cursor and restored['counts']==audit['counts']
        report['archive_restore']={'archive_seconds':archive_seconds,'restore_seconds':restore_seconds,'segments':anchor['segments'],'cursor':restored['cursor'],'content_audit':restored['status'],'source_unavailable_during_restore':True,'synthetic_keys_ephemeral':True,'archive_bytes':sum(p.stat().st_size for p in archive_root.glob('segment-*.json')),'restored_db_bytes':(root/'restored.db').stat().st_size,'peak_rss_kib_linux':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}
    (root/'report.json').write_text(json.dumps(report,indent=2,allow_nan=False)+'\n')
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output',type=Path,required=True);parser.add_argument('--tasks',type=int,default=3000);parser.add_argument('--require-x1-pressure-pass',action='store_true');parser.add_argument('--restore',action='store_true');args=parser.parse_args();os.umask(0o077)
    def guard():
        p=subprocess.run(['/usr/bin/python3','/home/scott/.local/libexec/fleet-launch-pressure-guard-v1.py'],capture_output=True,text=True,timeout=5)
        return p.returncode==0 and p.stdout.strip()=='FLEET_LAUNCH_PASS'
    print(json.dumps(run(args.output,args.tasks,guard=guard if args.require_x1_pressure_pass else None,restore=args.restore),sort_keys=True))
