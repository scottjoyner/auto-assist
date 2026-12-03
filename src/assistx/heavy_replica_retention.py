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
from .heavy_graph_staging_sink import ExecutionGraphStagingSink
from .heavy_graph_restore import GraphArchiveReader
from .heavy_graph_replica import validate_replica_receipt
from .heavy_graph_retention import reclaim_archived_inbox_segment
from .heavy_staging_retention import reclaim_archived_staging_segment
from .heavy_task_queue import QueueUnavailable


def reclaim_replica_backed_segment(target,reader,*,replica,replica_id,receipt,authorize_replica,authorize_retention):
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
    args=dict(source_binding=reader.source_binding,source_key=reader.source_key,key=reader.key,cursor=reader.cursor,head=reader.head,replica_id=replica_id,authorize=authorize_replica)
    def policy(who,where,archive_binding,cursor,head):
        if (who,where,archive_binding,cursor,head)!=(identity,str(target_path),reader.binding,reader.cursor,reader.head):return False
        return authorize_retention(layer,who,where,archive_binding,cursor,head,str(path),replica_id) is True
    def check():
        if not policy(identity,str(target_path),reader.binding,reader.cursor,reader.head):raise QueueUnavailable('replica-backed retention not authorized')
        try:result=validate_replica_receipt(receipt,path,**args)
        except OSError as exc:raise QueueUnavailable('replica unavailable during retention') from exc
        if result['status']!='verified' or result['cursor']!=reader.cursor or result['head']!=reader.head:raise QueueUnavailable('replica readback unconfirmed')
        return True
    check()
    result=reclaim(target,reader,authorize=policy,verify_before_commit=check)
    return {**result,'replica_readback_verified':True,'replica_id':replica_id,'production_retention_authorized':False}
