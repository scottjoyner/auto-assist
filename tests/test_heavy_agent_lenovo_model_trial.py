import importlib.util
from pathlib import Path
from copy import deepcopy

spec=importlib.util.spec_from_file_location("model_trial",Path(__file__).parents[1]/"scripts/heavy_agent_lenovo_model_trial.py")
trial=importlib.util.module_from_spec(spec);spec.loader.exec_module(trial)

def evidence():
    row=dict(pid=42,invocation="a"*32,members=[42],listener_inode=1234,
        swap_max="0",swap_bytes=0,process_swap_kib=0,memory_current=100,
        memory_peak=200,memory_max=3*2**30,available_bytes=5*2**30)
    return dict(status="pass",functional_pass=True,fixture_stopped=True,
        production_identity_unchanged=True,admission_granted=False,inference_attempts=1,
        loaded=row,after=deepcopy(row),context_per_slot=2048,load_seconds=27.0,inference_seconds=.9,
        usage={"prompt_tokens":19,"completion_tokens":7})

def test_verified_trial_requires_actual_function_and_resources():
    assert trial.verified(evidence())
    for k,v in (("functional_pass",False),("fixture_stopped",False),
        ("production_identity_unchanged",False),("inference_attempts",True),("admission_granted",True),
        ("load_seconds",float("nan"))):
        r=evidence();r[k]=v
        assert not trial.verified(r)
    for k,v in (("pid",43),("invocation","b"*32),("listener_inode",1235),("swap_bytes",1),
        ("process_swap_kib",False),("available_bytes",1),("memory_peak",99),("swap_max","max")):
        r=evidence();r["after"][k]=v
        assert not trial.verified(r)

def test_usage_is_bounded_and_exact_integer():
    for k,v in (("prompt_tokens",0),("completion_tokens",65),("completion_tokens",True)):
        r=evidence();r["usage"][k]=v
        assert not trial.verified(r)


def test_long_context_requires_counted_prompt_and_matching_usage():
    r=evidence();r.update(context_per_slot=8192,evidence_mode="baseline",counted_prompt_tokens=4000,prompt_sha256="c"*64,terminal={"stop":True,"stop_type":"eos","truncated":False})
    r["usage"]={"prompt_tokens":4000,"completion_tokens":100}
    assert trial.verified(r)
    r["usage"]["prompt_tokens"]=3999
    assert not trial.verified(r)
    r["usage"]["prompt_tokens"]=4000;r["counted_prompt_tokens"]=True
    assert not trial.verified(r)


def test_long_grade_retains_usage_on_bad_output_and_limit():
    expected={"records":[{"id":1,"units":42}]}
    r={"model":"assistx-isolated-cpu","id_slot":0,"stop":True,"truncated":False,
       "stop_type":"eos","tokens_evaluated":3403,"tokens_predicted":20,
       "content":'{"records":[{"id":1,"units":42}]}'}
    assert trial.grade_long(r,expected,3403)["functional_pass"]
    r["content"]="not json"
    bad=trial.grade_long(r,expected,3403)
    assert bad["reason"]=="invalid_structured_output" and bad["usage"]["prompt_tokens"]==3403
    r.update(stop_type="limit",tokens_predicted=128)
    bad=trial.grade_long(r,expected,3403)
    assert bad["reason"]=="output_budget_exhausted" and bad["usage"]["completion_tokens"]==128

def test_embedded_remote_program_compiles():
    import inspect
    remote=trial.remote_program(8192,"compact")
    compile(remote.split("\n",1)[1].rsplit("\nREMOTE",1)[0],"remote-trial","exec")


def test_compact_evidence_preserves_all_rows_and_expected_answer():
    a,expected=trial.evidence_case("baseline")
    b,other=trial.evidence_case("compact")
    assert expected==other and len(b)<len(a)/2
    rows=[line.split() for line in b.splitlines()[1:]]
    assert len(rows)==240 and [int(r[0]) for r in rows]==list(range(240))
    assert [{"id":int(i),"units":int(v)} for i,batch,v in rows if batch=="T"]==expected["records"]
    assert all(int(v)==(int(i)*17+31)%997 for i,batch,v in rows if batch=="O")

def test_compact_acceptance_requires_exact_grammar_digest():
    import hashlib
    r=evidence();r.update(context_per_slot=8192,evidence_mode="compact",counted_prompt_tokens=1400,
        prompt_sha256="a"*64,terminal={"stop":True,"stop_type":"eos","truncated":False},
        grammar_sha256=hashlib.sha256(trial.EXTRACT_GRAMMAR.encode()).hexdigest())
    r["usage"]={"prompt_tokens":1400,"completion_tokens":30}
    assert trial.verified(r)
    r["grammar_sha256"]="b"*64
    assert not trial.verified(r)


def test_ids_selection_resolves_from_source_and_rejects_incomplete_or_wrong():
    prompt,expected=trial.evidence_case("ids")
    assert len(prompt.splitlines())==241
    assert expected==trial.evidence_case("baseline")[1]
    base={"model":"assistx-isolated-cpu","id_slot":0,"stop":True,"truncated":False,
       "stop_type":"eos","tokens_evaluated":1250,"tokens_predicted":12}
    def grade(content,source=prompt):
        return trial.grade_long({**base,"content":content},expected,1250,mode="ids",source=source)
    good=grade('{"ids":[0,119,239]}')
    assert good["functional_pass"] and good["selection"]=={"selected":3,"missing":0,"unexpected":0}
    bad=grade('{"ids":[0,119]}')
    assert bad["reason"]=="incorrect_selection" and bad["selection"]["missing"]==1
    bad=grade('{"ids":[0,120,239]}')
    assert bad["selection"]=={"selected":3,"missing":1,"unexpected":1}
    for content in ('{"ids":[0,0,239]}','{"ids":[true,119,239]}','{"ids":[239,119,0]}','{"ids":[0,119,240]}','{"ids":[0],"ids":[0,119,239]}'):
        assert not grade(content)["functional_pass"]
    assert not grade('{"ids":[0,119,239]}',prompt.replace("0 T 113","0 T 114",1))["functional_pass"]


def test_ids_report_requires_exact_source_grammar_and_selection():
    import hashlib
    r=evidence();r.update(context_per_slot=8192,evidence_mode="ids",counted_prompt_tokens=1250,
        prompt_sha256=hashlib.sha256(trial.evidence_case("ids")[0].encode()).hexdigest(),
        terminal={"stop":True,"stop_type":"eos","truncated":False},
        grammar_sha256=hashlib.sha256(trial.IDS_GRAMMAR.encode()).hexdigest(),
        selection={"selected":3,"missing":0,"unexpected":0})
    r["usage"]={"prompt_tokens":1250,"completion_tokens":12}
    assert trial.verified(r)
    r["selection"]["missing"]=1
    assert not trial.verified(r)
    remote=trial.remote_program(8192,"ids")
    compile(remote.split("\n",1)[1].rsplit("\nREMOTE",1)[0],"remote-trial","exec")
