"""Opt-in targeted foreground pressure, limited to witnessed bound-loop claims.

This is a cooperative PAUSING request, not proof of physical cancellation,
a task migration, or a grant to reuse the occupied inference slot.
Untargeted requests and cross-owner tasks never trigger this path.
"""
from .owner_identity import canonical_identity

_SELECT = """
MATCH (p:FleetProjectionState {name:'canonical'})
WHERE p.generation=$generation AND p.status='approved'
  AND p.expires_at_ts > timestamp()
MATCH (f:Task {status:'READY'})
WHERE toLower(toString(f.priority)) IN ['interactive','high','critical']
  AND 'llm' IN coalesce(f.required_capabilities,[])
  AND coalesce(f.requires_approval,false)=false
  AND f.target_agent_id IS NOT NULL
  AND f.owner_issuer IS NOT NULL AND f.owner_subject IS NOT NULL
  AND f.foreground_pause_claim IS NULL
MATCH (t:Task)<-[:FOR_TASK]-(g:TraceGroup)
WHERE t.status IN ['CLAIMED','RUNNING']
  AND toLower(toString(t.priority)) IN ['background','batch','low']
  AND t.preemptible=true
  AND t.owner_issuer=f.owner_issuer AND t.owner_subject=f.owner_subject
  AND t.claimed_by=f.target_agent_id
  AND t.claim_id IS NOT NULL AND t.lease_expires_at_ts > timestamp()
  AND g.agent_loop_claim=t.claim_id AND g.agent_loop_generation=$generation
  AND g.current_state='running'
  AND g.correlation_id STARTS WITH 'agentloop:'
RETURN f.id AS foreground_id,t.id AS task_id,t.claim_id AS claim_id,
       t.claimed_by AS agent_id,t.owner_issuer AS owner_issuer,t.owner_subject AS owner_subject,
       g.correlation_id AS cid
ORDER BY coalesce(f.created_at_ts,0), f.id, coalesce(t.created_at_ts,0), t.id
LIMIT 1
"""

_REQUEST = """
MATCH (f:Task {id:$foreground_id}), (t:Task {id:$task_id})
// Acquire write locks before rechecking the candidate. No release operation.
SET f.foreground_pause_serial=coalesce(f.foreground_pause_serial,0)+1
SET t.foreground_pause_serial=coalesce(t.foreground_pause_serial,0)+1
WITH f,t
MATCH (p:FleetProjectionState {name:'canonical'})
MATCH (g:TraceGroup {correlation_id:$cid})-[:FOR_TASK]->(t)
WHERE p.generation=$generation AND p.status='approved' AND p.expires_at_ts>timestamp()
  AND f.status='READY' AND f.foreground_pause_claim IS NULL
  AND toLower(toString(f.priority)) IN ['interactive','high','critical']
  AND 'llm' IN coalesce(f.required_capabilities,[])
  AND coalesce(f.requires_approval,false)=false
  AND f.target_agent_id=$agent_id
  AND t.status IN ['CLAIMED','RUNNING'] AND t.preemptible=true
  AND toLower(toString(t.priority)) IN ['background','batch','low']
  AND t.claim_id=$claim_id AND t.claimed_by=$agent_id
  AND t.lease_expires_at_ts>timestamp()
  AND f.owner_issuer=$owner_issuer AND f.owner_subject=$owner_subject
  AND t.owner_issuer=$owner_issuer AND t.owner_subject=$owner_subject
  AND g.agent_loop_claim=$claim_id AND g.agent_loop_generation=$generation
  AND g.current_state='running'
SET f.foreground_pause_claim=$claim_id,
    t.status='PAUSING',
    t.foreground_pause_request_id=f.id,
    t.foreground_pause_generation=$generation,
    t.foreground_pause_cid=$cid,
    t.preemption_requested_at_ts=timestamp(),
    t.preemption_requested_by='work-supply-arbiter',
    t.preemption_reason='foreground_bound_loop_hold',
    t.updated_at_ts=timestamp()
CREATE (e:TaskMigrationEvent {id:randomUUID(),task_id:t.id,action:'preemption_requested',
    actor:'work-supply-arbiter',reason:'foreground_bound_loop_hold',
    from_agent_id:t.claimed_by,created_at_ts:timestamp()})
MERGE (t)-[:HAS_MIGRATION_EVENT]->(e)
RETURN t.id AS task_id
"""


def request_targeted_foreground_pause(neo,decision):
    """At most one explicit same-owner, same-agent pause per controller cycle.

    Saturation is necessary but not sufficient; the graph selection and
    fenced recheck must both establish current targeted foreground pressure.
    """
    if (type(decision.projection_generation) is not int or decision.projection_generation<1
            or type(decision.total_slots) is not int or decision.total_slots<1
            or type(decision.active_tasks) is not int or decision.active_tasks<decision.total_slots
            or type(decision.priority_ready) is not int or decision.priority_ready<1):
        return False
    with neo._session() as session:
        row=session.run(_SELECT,{"generation":decision.projection_generation}).single()
        if row is None:return False
        params=dict(row)
        if not all(type(params.get(k)) is str and 0<len(params[k])<=256
                   for k in ("foreground_id","task_id","claim_id","agent_id","cid")):
            return False
        if params["foreground_id"]==params["task_id"]:
            return False
        canonical_identity(params)
        params["generation"]=decision.projection_generation
        result=session.run(_REQUEST,params).single()
        return result is not None and result["task_id"]==params["task_id"]
