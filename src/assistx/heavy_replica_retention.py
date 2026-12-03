"""Replica-gated retention for isolated staging stores, not a production grant.

A trusted installer supplies the pinned archive, exact path and replica ID,
separate replica and reclamation authorization, and a current signed receipt.
Readback is verified before work and immediately before the SQLite commit.
Remote availability cannot be made atomic with a local SQLite transaction.
The installer still owns confidentiality, independent failure domains, key
custody and durable storage qualification. This adapter never provisions them.
"""
from pathlib import Path

from .heavy_graph_delivery import GraphDelivery
from .heavy_graph_replica import validate_replica_receipt
from .heavy_graph_restore import GraphArchiveReader
from .heavy_graph_retention import reclaim_archived_inbox_segment
from .heavy_graph_staging_sink import ExecutionGraphStagingSink
from .heavy_staging_retention import reclaim_archived_staging_segment
from .heavy_task_queue import QueueUnavailable


def reclaim_replica_backed_segment(target,reader,*,replica,replica_id,receipt,authorize_replica,authorize_retention,receipt_validator=None,receipt_scope=None):
    """Reclaim one segment in one isolated store, or leave it unchanged.

    The receipt is evidence, not permission. Both independent policy callbacks
    must authorize the exact operation; a signed receipt cannot elevate access.
    Call separately for inbox and staging (not a cross-database transaction).
    """
    if not isinstance(reader,GraphArchiveReader):raise ValueError('invalid archive reader')
    path=Path(replica)
    if not path.is_absolute() or path.resolve()==reader.root.resolve():raise ValueError('independent replica required')
    if isinstance(target,GraphDelivery):
        target_path=target.inbox.path;identity=target.inbox.owner;layer='inbox';binding=target.binding
        reclaim=reclaim_archived_inbox_segment
    elif isinstance(target,ExecutionGraphStagingSink):
        target_path=target.path;identity=target.binding;layer='staging';binding=target.binding
        reclaim=reclaim_archived_staging_segment
    else:raise ValueError('invalid isolated retention target')
    if binding!=reader.source_binding or path.resolve()==target_path.parent.resolve():raise ValueError('retention scope mismatch')
    if receipt_scope is None:
        args=dict(source_binding=reader.source_binding,source_key=reader.source_key,key=reader.key,cursor=reader.cursor,head=reader.head,replica_id=replica_id,authorize=authorize_replica)
        verify_full_suffix=True
    else:
        if not isinstance(receipt_scope,dict) or set(receipt_scope)!={'after','previous','through','digest','encryption_key'} or receipt_validator is None:raise ValueError('invalid per-segment replica receipt scope')
        def segment_authorize(source,path,rid,cursor,head):return authorize_replica(source,path,rid,reader.cursor,reader.head) is True
        args=dict(source_binding=reader.source_binding,source_key=reader.source_key,key=reader.key,replica_id=replica_id,authorize=segment_authorize,**receipt_scope)
        verify_full_suffix=False
    def policy(who,where,archive_binding,cursor,head):
        if (who,where,archive_binding,cursor,head)!=(identity,str(target_path),reader.binding,reader.cursor,reader.head):return False
        return authorize_retention(layer,who,where,archive_binding,cursor,head,str(path),replica_id) is True
    validator=(validate_replica_receipt if receipt_validator is None else receipt_validator) if receipt_scope is None else receipt_validator
    def check():
        if not policy(identity,str(target_path),reader.binding,reader.cursor,reader.head):raise QueueUnavailable('replica-backed retention not authorized')
        try:result=validator(receipt,path,**args)
        except OSError as exc:raise QueueUnavailable('replica unavailable during retention') from exc
        if receipt_scope is None:
            valid=result['status']=='verified' and result['cursor']==reader.cursor and result['head']==reader.head
        else:
            valid=result['status']=='verified' and result['after']==receipt_scope['after'] and result['through']==receipt_scope['through'] and result['digest']==receipt_scope['digest']
        if not valid:raise QueueUnavailable('replica readback unconfirmed')
        return True
    check()
    result=reclaim(target,reader,authorize=policy,verify_before_commit=check,verify_full_suffix=verify_full_suffix)
    return {**result,'replica_readback_verified':True,'replica_id':replica_id,'production_retention_authorized':False}


def reclaim_replica_backed_pair(delivery,sink,reader,*,replica,replica_id,receipt,authorize_replica,authorize_retention,max_segments=1,receipt_validator=None,segment_receipt_provider=None,segment_receipt_validator=None,segment_receipt_context=None):
    """Advance inbox and graph staging over the same sealed segment.

    The two SQLite databases cannot share one atomic commit. This coordinator
    therefore permits only a one-segment lead and resumes the lagging layer on
    retry. It never deletes a second segment until both checkpoints converge.
    """
    from .heavy_graph_archive import ZERO
    from .heavy_graph_delivery import _canonical, _mac
    if not isinstance(delivery,GraphDelivery) or not isinstance(sink,ExecutionGraphStagingSink) or not isinstance(reader,GraphArchiveReader):raise ValueError('invalid paired retention targets')
    if delivery.binding!=sink.binding or delivery.binding!=reader.source_binding or delivery.inbox.path.resolve()==sink.path.resolve():raise ValueError('paired retention identity mismatch')
    if type(max_segments) is not int or not 1<=max_segments<=100:raise ValueError('paired retention segment bound')
    if segment_receipt_provider is not None and (not callable(segment_receipt_provider) or segment_receipt_validator is None or not isinstance(segment_receipt_context,dict) or set(segment_receipt_context)!={'encryption_key'}):raise ValueError('invalid incremental replica receipt provider')
    def state():
        delivery._check();sink._check();reader._check()
        with delivery.inbox._db() as c:ir=dict(delivery.inbox._retention(c))
        with sink._db() as c:sr=dict(sink._retention(c))
        for x in (ir,sr):
            if x['archive_binding'] not in (None,reader.binding) or type(x['through']) is not int or not 0<=x['through']<=reader.cursor:raise QueueUnavailable('paired retention checkpoint outside archive')
        return ir,sr
    def next_segment(after,previous):
        batches=None
        for item in reader.segments(after=after,previous=previous):batches=item;break
        if not batches:raise QueueUnavailable('paired retention archive segment missing')
        payload=reader._payload(after,previous,batches)
        digest=__import__('hashlib').sha256(_canonical({'payload':payload,'mac':_mac(reader.key,'heavy-archive-segment.v1',payload)}).encode()).hexdigest()
        return payload['through'],digest
    completed=0;reconciled=0
    while completed<max_segments:
        ir,sr=state();a,b=ir['through'],sr['through']
        if a==b:
            if a==reader.cursor:
                if (a and (ir['archive_head']!=reader.head or sr['archive_head']!=reader.head)) or (not a and reader.cursor):raise QueueUnavailable('paired retention final head mismatch')
                return {'status':'complete','through':a,'completed_segments':completed,'reconciled_layers':reconciled,'production_retention_authorized':False}
            if ir['archive_head']!=sr['archive_head'] or ir['archive_binding']!=sr['archive_binding']:raise QueueUnavailable('paired retention checkpoint disagreement')
            previous=ir['archive_head'] or ZERO;through,digest=next_segment(a,previous)
            # Each operation independently rechecks the exact NAS receipt.
            active_receipt=receipt;active_validator=receipt_validator;scope=None
            if segment_receipt_provider is not None:
                active_receipt=segment_receipt_provider(a,previous,through,digest);active_validator=segment_receipt_validator
                scope={'after':a,'previous':previous,'through':through,'digest':digest,**segment_receipt_context}
            reclaim_replica_backed_segment(delivery,reader,replica=replica,replica_id=replica_id,receipt=active_receipt,authorize_replica=authorize_replica,authorize_retention=authorize_retention,receipt_validator=active_validator,receipt_scope=scope)
            reclaim_replica_backed_segment(sink,reader,replica=replica,replica_id=replica_id,receipt=active_receipt,authorize_replica=authorize_replica,authorize_retention=authorize_retention,receipt_validator=active_validator,receipt_scope=scope)
            ir2,sr2=state()
            if any(x['through']!=through or x['archive_binding']!=reader.binding or x['archive_head']!=digest for x in (ir2,sr2)):raise QueueUnavailable('paired retention commit did not converge')
            completed+=1
            continue
        # Recover a crash after one local SQLite commit. Only a single sealed
        # segment of lead is acceptable; never skip over a missing segment.
        high=ir if a>b else sr;low=sr if a>b else ir
        expected_through,expected_digest=next_segment(low['through'],low['archive_head'] or ZERO)
        if high['through']!=expected_through or high['archive_binding']!=reader.binding or high['archive_head']!=expected_digest:raise QueueUnavailable('paired retention lead is not the next exact archive segment')
        target=sink if a>b else delivery
        active_receipt=receipt;active_validator=receipt_validator;scope=None
        if segment_receipt_provider is not None:
            active_receipt=segment_receipt_provider(low['through'],low['archive_head'] or ZERO,expected_through,expected_digest);active_validator=segment_receipt_validator
            scope={'after':low['through'],'previous':low['archive_head'] or ZERO,'through':expected_through,'digest':expected_digest,**segment_receipt_context}
        reclaim_replica_backed_segment(target,reader,replica=replica,replica_id=replica_id,receipt=active_receipt,authorize_replica=authorize_replica,authorize_retention=authorize_retention,receipt_validator=active_validator,receipt_scope=scope)
        ir2,sr2=state()
        if ir2['through']!=sr2['through'] or ir2['archive_head']!=sr2['archive_head']:raise QueueUnavailable('paired retention resume failed to converge')
        reconciled+=1
    ir,sr=state()
    if ir['through']==sr['through']==reader.cursor and (not reader.cursor or ir['archive_head']==sr['archive_head']==reader.head):return {'status':'complete','through':reader.cursor,'completed_segments':completed,'reconciled_layers':reconciled,'production_retention_authorized':False}
    return {'status':'partial','through':min(ir['through'],sr['through']),'completed_segments':completed,'reconciled_layers':reconciled,'pending_resume':True,'production_retention_authorized':False}
