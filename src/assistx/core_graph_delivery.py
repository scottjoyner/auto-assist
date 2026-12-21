"""One-shot core Task publication under graph writer locks.

The canonical projection writer already serializes updates on its state node.
Acquire that lock first, then the supply and Task locks, before reading their
authorization properties. A missing or ambiguous row aborts; no retry on an
unknown commit acknowledgement. A single exact readback may confirm an already
committed result without writing or repeating inference. This is not a new
source of inference authority.
"""
import hashlib
import json
import re
import uuid

from .work_supply import STATE_FRESHNESS_SECONDS

_LOCK_PROJECTION = """
MATCH (n:FleetProjectionState {name:'canonical'})
WITH collect(n) AS nodes WHERE size(nodes)=1
UNWIND nodes AS n
WITH n WHERE n._assistx_core_delivery_lock IS NULL
SET n._assistx_core_delivery_lock=$nonce
REMOVE n._assistx_core_delivery_lock
RETURN elementId(n) AS id
"""
_LOCK_SUPPLY = """
MATCH (n:WorkSupplyState {name:'canonical'})
WITH collect(n) AS nodes WHERE size(nodes)=1
UNWIND nodes AS n
WITH n WHERE n._assistx_core_delivery_lock IS NULL
SET n._assistx_core_delivery_lock=$nonce
REMOVE n._assistx_core_delivery_lock
RETURN elementId(n) AS id
"""
_LOCK_TASK = """
MATCH (n:Task {id:$task_id})
WITH collect(n) AS nodes WHERE size(nodes)=1
UNWIND nodes AS n
WITH n WHERE n._assistx_core_delivery_lock IS NULL
SET n._assistx_core_delivery_lock=$nonce
REMOVE n._assistx_core_delivery_lock
RETURN elementId(n) AS id
"""
_STATE = """
MATCH (p:FleetProjectionState), (w:WorkSupplyState), (t:Task)
WHERE elementId(p)=$projection_id AND elementId(w)=$supply_id AND elementId(t)=$task_node_id
RETURN p.generation AS generation, p.revision AS revision, p.status AS approval,
       p.expires_at_ts AS approval_expiry, p.owner_approval_receipt_sha256 AS owner_receipt,
       w.projection_generation AS supply_generation, w.total_slots AS supply_slots,
       w.generated_at_ts AS supply_time, t.status AS task_status,
       t.claim_id AS claim_id, t.claimed_by AS agent_id,
       t.execution_attempt AS execution_attempt, t.lease_expires_at_ts AS task_expiry,
       t.owner_issuer AS owner_issuer, t.owner_subject AS owner_subject,
       coalesce(t.stale_claim_retry_hold,false) AS retry_hold,
       datetime.realtime().epochMillis AS now_ms
"""
_COMMIT = """
MATCH (p:FleetProjectionState), (w:WorkSupplyState), (t:Task)
WHERE elementId(p)=$projection_id AND elementId(w)=$supply_id AND elementId(t)=$task_node_id
WITH p,w,t,datetime.realtime().epochMillis AS now
WHERE p.name='canonical' AND w.name='canonical' AND t.id=$task_id
  AND p.generation=$generation AND p.revision=$revision AND p.status='approved'
  AND p.owner_approval_receipt_sha256=$owner_receipt AND p.expires_at_ts > now
  AND $projection_expiry > now
  AND w.projection_generation=$generation AND w.total_slots=$slots
  AND w.generated_at_ts <= now + 5000 AND w.generated_at_ts >= now - $freshness_ms
  AND t.claim_id=$claim_id AND t.claimed_by=$agent_id
  AND t.execution_attempt > 0 AND t.lease_expires_at_ts > now
  AND t.status IN ['CLAIMED','RUNNING']
  AND coalesce(t.stale_claim_retry_hold,false)=false
  AND (NOT $recovery OR (t.owner_issuer=$recovery_owner_issuer
       AND t.owner_subject=$recovery_owner_subject AND $recovery_expiry > now
       AND $recovery_expiry <= t.lease_expires_at_ts))
  AND NOT EXISTS { MATCH (t)-[:EXECUTED_BY]->(r:AgentRun {completion_id:$completion_id}) }
SET t.status='DONE', t.completed_by=$agent_id, t.result_summary=$summary,
    t.result_json=$result_json, t.completed_at=datetime(), t.completed_at_ts=now,
    t.updated_at=datetime(), t.updated_at_ts=now
CREATE (r:AgentRun {id:$run_id, task_id:$task_id, agent:$agent_id,
    completion_id:$completion_id, claim_id:$claim_id, status:'DONE',
    summary:$summary, result_json:$result_json, projection_generation:$generation,
    projection_revision:$revision, owner_approval_receipt_sha256:$owner_receipt,
    started_at_ts:coalesce(t.claimed_at_ts,now), ended_at:datetime(), ended_at_ts:now,
    created_at:datetime(), created_at_ts:now, updated_at:datetime(), updated_at_ts:now})
CREATE (t)-[:EXECUTED_BY]->(r)
CREATE (m:MemoryItem {id:$memory_id, kind:'outcome', text:$summary, source:$agent_id,
    metadata_json:$memory_json, created_at:datetime(), created_at_ts:now,
    updated_at:datetime(), updated_at_ts:now})
CREATE (t)-[:RELATED_MEMORY]->(m)
RETURN t, r.id AS run_id, m.id AS memory_item_id
"""

_READBACK = """
MATCH (t:Task {id:$task_id})
WITH collect(t) AS tasks WHERE size(tasks)=1
UNWIND tasks AS t
MATCH (t)-[:EXECUTED_BY]->(r:AgentRun {completion_id:$completion_id})
WITH t,collect(r) AS runs WHERE size(runs)=1
UNWIND runs AS r
MATCH (t)-[:RELATED_MEMORY]->(m:MemoryItem {id:$memory_id})
WITH t,r,collect(m) AS memories WHERE size(memories)=1
UNWIND memories AS m
WITH t,r,m
WHERE t.status='DONE' AND t.claim_id=$claim_id AND t.completed_by=$agent_id
  AND t.result_json=$result_json AND t.result_summary=$summary
  AND (NOT $recovery OR (t.owner_issuer=$recovery_owner_issuer AND t.owner_subject=$recovery_owner_subject))
  AND r.id=$run_id AND r.task_id=$task_id AND r.agent=$agent_id
  AND r.claim_id=$claim_id AND r.status='DONE'
  AND r.result_json=$result_json AND r.summary=$summary
  AND r.projection_generation=$generation AND r.projection_revision=$revision
  AND r.owner_approval_receipt_sha256=$owner_receipt
  AND m.kind='outcome' AND m.source=$agent_id AND m.text=$summary
  AND m.metadata_json=$memory_json
RETURN t,r.id AS run_id,m.id AS memory_item_id
"""

def _reconcile_commit(neo, params):
    """Confirm only this invocation's exact Task, run, and memory; no mutations."""
    with neo._session() as session:
        row=session.run(_READBACK,params).single(strict=True)
        if (row is None or row["run_id"]!=params["run_id"]
                or row["memory_item_id"]!=params["memory_id"]):
            return None
        result=dict(row["t"])
        if (result.get("id")!=params["task_id"] or result.get("status")!="DONE"
                or result.get("completed_by")!=params["agent_id"]
                or result.get("claim_id")!=params["claim_id"]
                or result.get("result_json")!=params["result_json"]):
            return None
        result.update(run_id=row["run_id"],memory_item_id=row["memory_item_id"],
                      reconciled_acknowledgement=True)
        return result

def _positive(value):
    return type(value) is int and value > 0

def _state_valid(s,params):
    now=s.get("now_ms")
    if not _positive(now):
        return False
    if s.get("retry_hold",False) is not False:
        return False
    if params.get("recovery") and (s.get("owner_issuer")!=params["recovery_owner_issuer"]
            or s.get("owner_subject")!=params["recovery_owner_subject"]
            or not _positive(s.get("task_expiry"))
            or not now<params["recovery_expiry"]<=s["task_expiry"]):
        return False
    return (all(_positive(s.get(k)) for k in ("generation","supply_generation","supply_slots","approval_expiry","supply_time","execution_attempt","task_expiry"))
            and s["generation"]==s["supply_generation"]==params["generation"]
            and s["revision"]==params["revision"] and s["approval"]=="approved"
            and s["supply_slots"]==params["slots"]
            and isinstance(s.get("owner_receipt"),str) and re.fullmatch(r"[0-9a-f]{64}",s["owner_receipt"]) is not None
            and min(s["approval_expiry"],params["projection_expiry"],s["task_expiry"])>now
            and now-params["freshness_ms"]<=s["supply_time"]<=now+5000
            and s["claim_id"]==params["claim_id"] and s["agent_id"]==params["agent_id"]
            and s["task_status"] in ("CLAIMED","RUNNING"))

def complete_core_task(neo, *, task_id, agent_id, claim_id, projection, result):
    if isinstance(result,dict) and ("recovered_response" in result or "recovery_evidence" in result):
        raise ValueError("recovered response requires independent recovery entrypoint")
    return _complete_core_task(neo,task_id=task_id,agent_id=agent_id,claim_id=claim_id,projection=projection,result=result)


def _complete_core_task(neo, *, task_id, agent_id, claim_id, projection, result, recovery=None):
    """Commit once; confirm a lost acknowledgement only by exact readback."""
    from .core_endpoint_harnesses import resolve_projected_endpoint
    if not all(isinstance(x,str) and 1<=len(x)<=256 for x in (task_id,agent_id,claim_id)):
        raise ValueError("exact core claim required")
    if not isinstance(result,dict):
        raise ValueError("core result required")
    ep=resolve_projected_endpoint(projection,result.get("model"))
    content=result.get("content")
    expected={"model":ep.alias,"provider_model":ep.policy.provider_model,"node_id":ep.policy.node_id,
              "runtime_instance_id":ep.runtime_id,"model_instance_id":ep.model_instance_id,
              "artifact_fingerprint":ep.artifact_fingerprint,"execution_path":"claim_bound_core_harness"}
    if (not isinstance(content,str) or not content.strip()
            or any(result.get(k)!=v for k,v in expected.items())
            or result.get("content_sha256")!=hashlib.sha256(content.encode()).hexdigest()
            or type(result.get("exit_code")) is not int or result["exit_code"]!=0
            or type(result.get("harness_rounds")) is not int or not 1<=result["harness_rounds"]<=ep.policy.rounds
            or not _positive(projection.total_slots) or not isinstance(projection.revision,str) or not projection.revision):
        raise ValueError("core delivery identity mismatch")
    bound={**result,"projection_generation":projection.generation,
           "projection_revision":projection.revision,"claim_id":claim_id}
    params=dict(task_id=task_id,agent_id=agent_id,claim_id=claim_id,generation=projection.generation,
                revision=projection.revision,slots=projection.total_slots,projection_expiry=projection.expires_at_ms,
                freshness_ms=min(STATE_FRESHNESS_SECONDS,120)*1000,nonce=uuid.uuid4().hex,
                summary=content[:1000],result_json=json.dumps(bound,allow_nan=False),
                memory_json=json.dumps({"result":bound,"status":"DONE"},allow_nan=False),
                completion_id=f"safe-fleet/complete/{task_id}/{claim_id}",run_id=uuid.uuid4().hex,memory_id=uuid.uuid4().hex)
    params.update(recovery=recovery is not None,
                  recovery_owner_issuer=recovery["owner_issuer"] if recovery else "",
                  recovery_owner_subject=recovery["owner_subject"] if recovery else "",
                  recovery_expiry=recovery["expiry"] if recovery else 0)
    commit_attempted=False
    try:
        with neo._session() as session:
            with session.begin_transaction(timeout=10) as tx:
                for key,query in (("projection_id",_LOCK_PROJECTION),("supply_id",_LOCK_SUPPLY),("task_node_id",_LOCK_TASK)):
                    row=tx.run(query,params).single()
                    if row is None:
                        tx.rollback()
                        return None
                    params[key]=row["id"]
                state=tx.run(_STATE,params).single()
                if state is None or not _state_valid(dict(state),params):
                    tx.rollback()
                    return None
                params["owner_receipt"]=state["owner_receipt"]
                row=tx.run(_COMMIT,params).single()
                if row is None:
                    tx.rollback()
                    return None
                delivered=dict(row["t"])
                delivered.update(run_id=row["run_id"],memory_item_id=row["memory_item_id"])
                commit_attempted=True
                tx.commit()
                return delivered
    except Exception:
        if commit_attempted:
            # The write transaction context has exited. Do not retry it or
            # re-enter a model loop. Unknown/failed readback preserves HOLD.
            try:
                confirmed=_reconcile_commit(neo,params)
            except Exception:
                confirmed=None
            if confirmed is not None:
                return confirmed
        raise


def complete_recovered_core_task(neo, *, store, attempt, terminal, token, projection,
                                 validate_answer, verify_slot_reconciled):
    """Trusted opt-in composition; never reopen an expired or held Task.

    Both callbacks must be independently owned, read-only verifiers returning
    literal True for the exact attempt/terminal/candidate. No default verifier,
    credential issuer, slot release, or new inference is provided. The existing
    graph transaction rechecks owner, lease, projection and supply under locks.
    """
    from .core_witnessed_terminal import CoreWitnessedTerminalStore
    from .core_physical_broker import CoreAttempt,digest
    from .core_endpoint_harnesses import resolve_projected_endpoint
    from .owner_identity import canonical_identity
    from .inference_attempt_ledger import AttemptDenied
    if (type(store) is not CoreWitnessedTerminalStore or not isinstance(attempt,CoreAttempt)
            or not callable(validate_answer) or not callable(verify_slot_reconciled)):
        raise AttemptDenied("independent recovery authority required")
    claims=store.authority.verifier.decode(token,audience="assistx-executor")
    owner=canonical_identity(claims)
    if (any(claims.get(k)!=getattr(attempt,k) for k in ("task_id","claim_id","agent_id","projection_generation"))
            or not isinstance(claims.get("scopes"),list) or "complete" not in claims["scopes"]
            or not isinstance(claims.get("allowed_model_aliases"),list) or attempt.alias not in claims["allowed_model_aliases"]
            or type(claims.get("exp")) is not int
            or attempt.stable_request_id!="core-round:"+digest("core-round-v1",[owner,attempt.task_id,attempt.round])
            or attempt.attempt_id!=digest("core-attempt-v1",[owner,attempt.task_id,attempt.claim_id,
                          attempt.projection_generation,attempt.correlation_id,attempt.round])):
        raise AttemptDenied("recovery publication scope mismatch")
    candidate=store.recover_answer_candidate(attempt,terminal,projection=projection,task_id=attempt.task_id,
                   claim_id=attempt.claim_id,agent_id=attempt.agent_id)
    # Give each verifier a detached copy. Neither can substitute the result
    # being committed by mutating the candidate dictionary.
    if validate_answer(attempt,terminal,dict(candidate)) is not True:
        raise AttemptDenied("independent answer validation required")
    if verify_slot_reconciled(attempt,terminal,dict(candidate)) is not True:
        raise AttemptDenied("independent slot reconciliation required")
    if store.authority.verifier.decode(token,audience="assistx-executor")!=claims:
        raise AttemptDenied("recovery credential changed")
    if store.recover_answer_candidate(attempt,terminal,projection=projection,task_id=attempt.task_id,
                   claim_id=attempt.claim_id,agent_id=attempt.agent_id)!=candidate:
        raise AttemptDenied("recovery evidence changed")
    ep=resolve_projected_endpoint(projection,attempt.alias)
    result=dict(model=ep.alias,provider_model=ep.policy.provider_model,node_id=ep.policy.node_id,
                runtime_instance_id=ep.runtime_id,model_instance_id=ep.model_instance_id,
                artifact_fingerprint=ep.artifact_fingerprint,execution_path="claim_bound_core_harness",
                content=candidate["answer"],content_sha256=candidate["answer_sha256"],exit_code=0,harness_rounds=1,
                recovered_response=True,recovery_evidence={k:candidate[k] for k in
                    ("correlation_id","request_sha256","physical_execution_id","response_sha256","answer_sha256")})
    return _complete_core_task(neo,task_id=attempt.task_id,agent_id=attempt.agent_id,claim_id=attempt.claim_id,
              projection=projection,result=result,recovery={**owner,"expiry":claims["exp"]*1000})
