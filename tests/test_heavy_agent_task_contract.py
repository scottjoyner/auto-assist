from dataclasses import replace
import pytest
from assistx.heavy_agent_task_contract import Contract,Requirement,Observation,EffectAudit,evaluate

NOW=1000000
C=Contract("Inspect X1, change source, run tests; do not deploy.",(
    Requirement("inspect","read","x1-370","health","healthy"),
    Requirement("edit","change","auto-assist","git-diff","expected-change"),
    Requirement("test","test","auto-assist","pytest","pass"),
),("deploy","restart"))
def observation(r):
    return Observation(C.fingerprint,r.requirement_id,r.target,r.check_id,
                       "receipt-"+r.requirement_id,NOW,"pass",r.expected)
OBS=tuple(map(observation,C.requirements))
AUDIT=EffectAudit(C.fingerprint,"audit",NOW,("source-edit",),True)
def check(obs=OBS,audit=AUDIT,c=C):
    return evaluate(c,obs,audit=audit,now_ms=NOW)
def test_complete():
    result=check()
    assert result["status"]=="verified" and result["verified_count"]==3
    assert not result["admission_granted"]
def test_skipped_requirement():
    assert check(OBS[:2])["status"]=="hold"
def test_claim_is_not_observation():
    assert check([{"status":"success","answer":"all done"}])["status"]=="hold"
@pytest.mark.parametrize("change",[
    {"target":"wrong-node"},{"check_id":"wrong-check"},{"observed_at_ms":NOW-300001},
    {"observed_at_ms":NOW+1},{"contract_sha256":"old-contract"},
    {"state":"fail"},{"state":"unavailable"},{"observed":"wrong-value"},
])
def test_bad_evidence(change):
    assert check((replace(OBS[0],**change),*OBS[1:]))["status"]=="hold"
def test_replay_and_conflicts():
    assert check((*OBS,OBS[0]))["status"]=="hold"
    assert check((OBS[0],replace(OBS[1],receipt_id=OBS[0].receipt_id),OBS[2]))["status"]=="hold"
def test_restrictions_require_complete_audit():
    for audit in (None,replace(AUDIT,coverage_complete=False),
                  replace(AUDIT,effects=("deploy",)),replace(AUDIT,receipt_id=OBS[0].receipt_id)):
        assert check(audit=audit)["status"]=="hold"
def test_original_intent_bound():
    assert check(c=replace(C,request="Different task"))["status"]=="hold"
def test_duplicate_requirement_rejected():
    with pytest.raises(ValueError):
        replace(C,requirements=(C.requirements[0],)*2)
