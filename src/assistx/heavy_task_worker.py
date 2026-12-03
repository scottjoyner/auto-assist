"""Single-claim consumer for the durable read-only heavy request queue.

The installer supplies a current owner/worker authorization check and an
admission-aware executor. No background loop, runtime grants, or direct
provider access is created here. A transport exception is ambiguous: retain
its running claim for reconciliation rather than replaying it.
"""
import time
from .heavy_task_queue import QueueUnavailable


def run_one(queue, worker, *, authorize_worker, authorize_owner, ready, execute, task_id=None,resource_group=None,group_budget=None,exploration_candidates=None):
    if authorize_worker(worker) is not True or ready() is not True:
        raise QueueUnavailable('worker not ready')
    claim=queue.claim(worker,authorize=authorize_worker,allow_dependencies=getattr(execute,"dependency_aware",False) is True,capabilities=getattr(execute,"capabilities",None),priority_age_seconds=getattr(execute,"priority_age_seconds",None),task_id=task_id,authorize_owner=authorize_owner if task_id is not None else None,resource_group=resource_group,group_budget=group_budget,exploration_candidates=exploration_candidates)
    if claim is None:return None
    task_id=claim['task_id']
    def hold(reason):
        try:
            queue.hold(worker,task_id,claim['claim_token'],authorize=authorize_worker)
            return {'task_id':task_id,'status':'hold','reason':reason}
        except Exception:
            # Do not claim durable HOLD when the write could not be confirmed.
            return {'task_id':task_id,'status':'unconfirmed','reason':reason}
    try:
        if authorize_worker(worker) is not True or authorize_owner(claim['owner']) is not True or ready() is not True:
            return hold('authorization_or_readiness_changed')
        remaining=claim['deadline_at']-time.time()
        if remaining<=0:return hold('deadline')
        # The executor must recheck owner/runtime authority and enforce its
        # own deadline before every tool and physical inference call.
        result=execute(claim['owner'],task_id,claim['query'],remaining)
        if authorize_owner(claim['owner']) is not True:
            return hold('authorization_changed')
        if isinstance(result,tuple) and len(result)==2:
            result,artifact=result
            return queue.finish(worker,task_id,claim['claim_token'],result,authorize=authorize_worker,artifact=artifact)
        return hold('missing_durable_artifact')
    except Exception:
        # No prompt, exception, or token returned to caller. Keep the original
        # claim and record HOLD when the queue remains reachable.
        return hold('execution_unconfirmed')
