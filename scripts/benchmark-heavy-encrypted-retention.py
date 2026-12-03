#!/usr/bin/env python3
"""Bounded synthetic encrypted-NAS + paired-retention qualification.

No production records, graph writes, or production retention grants. The
benchmark deliberately keeps exact retired-ID indexes so their growth can be
measured instead of hiding the remaining scale cost.
"""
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
from assistx.heavy_graph_encrypted_replica import (
    import_encrypted_replica,
    replicate_encrypted_archive_segment,
    validate_encrypted_replica_receipt,
    validate_encrypted_replica_segment_receipt,
    verify_encrypted_replica,
)
from assistx.heavy_graph_inbox import ExecutionProjectionInbox
from assistx.heavy_graph_restore import GraphArchiveReader, restore_archive
from assistx.heavy_graph_retention import audit_inbox_retention
from assistx.heavy_graph_staging_sink import ExecutionGraphStagingSink
from assistx.heavy_replica_retention import reclaim_replica_backed_pair


def validate_policy(root,replica,cycles,tasks_per_cycle):
    if not root.is_absolute() or not replica.is_absolute() or root.resolve()==replica.resolve():raise ValueError('independent absolute local and replica paths required')
    if type(cycles) is not int or not 2<=cycles<=1200 or type(tasks_per_cycle) is not int or not 34<=tasks_per_cycle<=300 or cycles*tasks_per_cycle>360000:raise ValueError('bounded synthetic benchmark policy')
    if root.exists() or replica.exists():raise ValueError('benchmark destinations must not already exist')


def run(root,replica,*,cycles=10,tasks_per_cycle=300,guard=None):
    validate_policy(root,replica,cycles,tasks_per_cycle)
    def check():
        if guard is not None and guard() is not True:raise RuntimeError('benchmark host or NAS guard HOLD')
    check();root.mkdir(mode=0o700,exist_ok=False);archive_root=root/'archive';archive_root.mkdir(mode=0o700);replica.mkdir(mode=0o700,parents=True,exist_ok=False)
    owner_key,transport_key,archive_key,encryption_key=(secrets.token_bytes(32) for _ in range(4));allow=lambda *_:True
    capacity=tasks_per_cycle*3;source='encrypted-scale-synthetic';destination='encrypted-scale-synthetic';replica_id='synthetic-'+secrets.token_hex(12)
    inbox=ExecutionProjectionInbox(root/'inbox.db',source_id=source,owner='fixture',key=owner_key,authorize=allow,max_events=capacity)
    delivery=GraphDelivery(inbox,destination=destination,key=transport_key,authorize=allow)
    sink=ExecutionGraphStagingSink(root/'staging.db',binding=delivery.binding,key=transport_key,authorize=allow,max_events=capacity)
    archive=GraphSegmentArchive(archive_root,source=sink,key=archive_key,authorize=allow)
    seed=secrets.token_hex(16)
    def tag(kind,n):return hashlib.sha256(f'{seed}:{kind}:{n}'.encode()).hexdigest()
    def authorize_replica(binding,path,rid,cursor,head):return (binding,path,rid)==(sink.binding,str(replica),replica_id)
    def authorize_retention(*_):return True
    cursor=0;previous='0'*64;cycle_reports=[];copy_total=retention_total=0;started=time.monotonic();last_reader=None;last_sealed=None
    for cycle in range(cycles):
        check();t=time.monotonic();base=cycle*tasks_per_cycle
        for n in range(base,base+tasks_per_cycle,30):
            events=[]
            for task in range(n,min(n+30,base+tasks_per_cycle)):
                for j,(previous,status) in enumerate(((None,'queued'),('queued','running'),('running','completed'))):
                    event={'schema':'heavy-execution-transition.v1','event_id':tag('event',task*3+j),'task_ref':tag('task',task),'previous':previous,'status':status,'observed_at':1700000000.0+task+j/10}
                    if status=='completed':event.update(artifact_ref=tag('artifact',task),worker_receipt_count=1)
                    events.append(event)
            end=cursor+len(events);inbox.apply_page(cursor,{'events':events,'next_after':end,'has_more':False,'delivery':'requires_idempotent_destination_ack'})
            batch=delivery.pending(limit=100)
            if batch is None:raise RuntimeError('unexpected empty delivery batch')
            ack=sink.accept(batch)
            if delivery.acknowledge(ack)['cursor']!=end:raise RuntimeError('destination ACK cursor mismatch')
            cursor=end
        ingest_seconds=time.monotonic()-t
        check();sealed=archive.tick()
        if sealed['status']!='committed' or sealed['cursor']!=cursor:raise RuntimeError('archive did not seal exactly one cycle segment')
        reader=GraphArchiveReader(archive_root,source_binding=sink.binding,source_key=transport_key,key=archive_key,authorize=allow,expected_cursor=cursor,expected_head=sealed['digest'])
        check();t=time.monotonic();copy_elapsed=[0.0]
        def segment_receipt_provider(after,chain_previous,through,digest):
            copy_started=time.monotonic();result=replicate_encrypted_archive_segment(reader,replica,after=after,previous=chain_previous,replica_id=replica_id,encryption_key=encryption_key,authorize=authorize_replica)
            copy_elapsed[0]+=time.monotonic()-copy_started
            if (result['through'],result['digest'])!=(through,digest):raise RuntimeError('encrypted segment readback differs from sealed archive')
            return result['receipt']
        retained=reclaim_replica_backed_pair(delivery,sink,reader,replica=replica,replica_id=replica_id,receipt=None,authorize_replica=authorize_replica,authorize_retention=authorize_retention,max_segments=1,segment_receipt_provider=segment_receipt_provider,segment_receipt_validator=validate_encrypted_replica_segment_receipt,segment_receipt_context={'encryption_key':encryption_key})
        cycle_total=time.monotonic()-t;copy_seconds=copy_elapsed[0];retention_seconds=max(0.0,cycle_total-copy_seconds);copy_total+=copy_seconds;retention_total+=retention_seconds
        if retained['status']!='complete' or retained['through']!=cursor:raise RuntimeError('paired retention failed to converge')
        health=sink.health()
        if health.get('hot_events')!=0 or health['events']!=cursor:raise RuntimeError('hot staging prefix not reclaimed')
        cycle_reports.append({'cycle':cycle+1,'tasks':tasks_per_cycle,'transitions':cursor,'ingest_seconds':ingest_seconds,'encrypted_replication_seconds':copy_seconds,'paired_retention_seconds':retention_seconds,'archive_segments':sealed['segments'],'replica_bytes':sum(p.stat().st_size for p in replica.iterdir())})
        previous=sealed['digest'];last_reader,last_sealed=reader,sealed
    elapsed=time.monotonic()-started;check()
    archive_audit=archive.audit();inbox_audit=audit_inbox_retention(delivery,last_reader,authorize=allow);staging_audit=sink.audit_counts()
    if archive_audit['cursor']!=cursor or inbox_audit['hot_payloads']!=0 or staging_audit['status']!='verified':raise RuntimeError('pre-recovery audit failed')
    check();last_receipt=verify_encrypted_replica(replica,source_binding=sink.binding,source_key=transport_key,key=archive_key,cursor=cursor,head=last_sealed['digest'],replica_id=replica_id,encryption_key=encryption_key,authorize=authorize_replica)
    validate_encrypted_replica_receipt(last_receipt,replica,source_binding=sink.binding,source_key=transport_key,key=archive_key,cursor=cursor,head=last_sealed['digest'],replica_id=replica_id,encryption_key=encryption_key,authorize=authorize_replica)
    def db_stats(path,table):
        with sqlite3.connect(path) as c:
            rows=c.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
            columns={row[1] for row in c.execute(f'PRAGMA table_info({table})')}
            if columns=={'event_key'}:key_bytes=c.execute(f'SELECT coalesce(sum(length(event_key)),0) FROM {table}').fetchone()[0]
            elif columns=={'node_key'}:key_bytes=c.execute(f'SELECT coalesce(sum(length(node_key)),0) FROM {table}').fetchone()[0]
            elif columns=={'task_key'}:key_bytes=c.execute(f'SELECT coalesce(sum(length(task_key)),0) FROM {table}').fetchone()[0]
            elif columns=={'mac','through','digest'}:key_bytes=c.execute(f'SELECT coalesce(sum(length(mac)+length(digest)),0) FROM {table}').fetchone()[0]
            else:raise RuntimeError('unexpected replay-index schema')
            page_size=c.execute('PRAGMA page_size').fetchone()[0];pages=c.execute('PRAGMA page_count').fetchone()[0];free=c.execute('PRAGMA freelist_count').fetchone()[0]
            return {'rows':rows,'key_payload_bytes':key_bytes,'page_bytes':page_size*pages,'free_page_bytes':page_size*free}
    replay_indexes={'inbox_retired_event':db_stats(inbox.path,'inbox_retired_event'),'inbox_retired_task':db_stats(inbox.path,'inbox_retired_task'),'staging_retired_node':db_stats(sink.path,'staging_retired_node'),'staging_retired_task':db_stats(sink.path,'staging_retired_task'),'staging_retired_batch':db_stats(sink.path,'staging_retired_batch')}
    def key_bytes(path,table,expression):
        with sqlite3.connect(path) as c:return {'rows':c.execute(f'SELECT count(*) FROM {table}').fetchone()[0],'key_payload_bytes':c.execute(f'SELECT coalesce(sum({expression}),0) FROM {table}').fetchone()[0]}
    graph_indexes={'inbox_task':key_bytes(inbox.path,'inbox_task','length(task_key)'),'staging_node':key_bytes(sink.path,'staging_node','length(id)'),'staging_edge':key_bytes(sink.path,'staging_edge','length(src)+length(dst)')}
    source_bytes={'inbox_db':inbox.path.stat().st_size,'staging_db':sink.path.stat().st_size,'archive_catalog':(archive_root/'catalog.db').stat().st_size,'archive_segments':sum(p.stat().st_size for p in archive_root.glob('segment-*.json'))}
    # Simulate loss of the source archive and staging databases before recovery.
    archive_root.rename(root/'archive.offline');sink.path.rename(root/'staging.offline.db');inbox.path.rename(root/'inbox.offline.db')
    check();t=time.monotonic();imported=import_encrypted_replica(replica,root/'imported',source_binding=sink.binding,source_key=transport_key,key=archive_key,cursor=cursor,head=last_sealed['digest'],replica_id=replica_id,encryption_key=encryption_key,authorize=authorize_replica,authorize_import=lambda *_:True)
    restored=restore_archive(imported,root/'restored.db',authorize=allow);restore_seconds=time.monotonic()-t
    tasks=cycles*tasks_per_cycle;expected={'task':tasks,'transition':tasks*3,'artifact':tasks,'edges':tasks*4,'batches':cycles*((tasks_per_cycle+29)//30)}
    if restored['counts']!=expected or restored['cursor']!=cursor:raise RuntimeError('source-independent restored graph mismatch')
    replica_bytes=sum(p.stat().st_size for p in replica.iterdir())
    report={'schema':'heavy-encrypted-retention-scale-benchmark.v1','synthetic_only':True,'production_graph':False,'production_retention_authorized':False,'cycles':cycles,'tasks':tasks,'transitions':cursor,'archive_segments':archive_audit['segments'],'elapsed_seconds':elapsed,'end_to_end_transitions_per_second':cursor/elapsed,'encrypted_replication_seconds_total':copy_total,'paired_retention_seconds_total':retention_total,'restore_seconds':restore_seconds,'archive_bytes':source_bytes['archive_segments'],'encrypted_replica_bytes':replica_bytes,'encrypted_receipt':last_receipt['payload'],'source_database_bytes':source_bytes,'replay_indexes':replay_indexes,'graph_indexes':graph_indexes,'restored_counts':restored['counts'],'source_unavailable_during_restore':True,'encryption_key_on_nas':False,'archive_key_on_nas':False,'transport_key_on_nas':False,'peak_rss_kib_linux':resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,'cycle_measurements':cycle_reports}
    with open(root/'report.json','xb') as f:f.write(json.dumps(report,indent=2,allow_nan=False).encode()+b'\n');f.flush();os.fsync(f.fileno())
    return report


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__);parser.add_argument('--output-root',type=Path,required=True);parser.add_argument('--replica',type=Path,required=True);parser.add_argument('--cycles',type=int,default=10);parser.add_argument('--tasks-per-cycle',type=int,default=300);parser.add_argument('--require-x1-pressure-pass',action='store_true');parser.add_argument('--require-nas-cifs',action='store_true');args=parser.parse_args();os.umask(0o077)
    def guard():
        p=subprocess.run(['/usr/bin/python3','/home/scott/.local/libexec/fleet-launch-pressure-guard-v1.py'],capture_output=True,text=True,timeout=5)
        if p.returncode or p.stdout.strip()!='FLEET_LAUNCH_PASS':return False
        if args.require_nas_cifs:
            m=subprocess.run(['findmnt','-n','-o','TARGET,SOURCE,FSTYPE','-T',str(args.replica.parent)],capture_output=True,text=True,timeout=5)
            lines=[line.split() for line in m.stdout.splitlines() if line.strip()]
            return m.returncode==0 and bool(lines) and lines[-1]==['/nas','//192.168.1.202/fileserver','cifs']
        return True
    print(json.dumps(run(args.output_root,args.replica,cycles=args.cycles,tasks_per_cycle=args.tasks_per_cycle,guard=guard if args.require_x1_pressure_pass or args.require_nas_cifs else None),sort_keys=True))
