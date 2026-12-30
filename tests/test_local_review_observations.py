import hashlib
import json
from pathlib import Path
import pytest
from assistx.local_review_observations import load_export, validate_row, import_observations, summarize_observations
from test_mobile_harness_delivery_neo4j import real_graph

def sha(b):
    return hashlib.sha256(b).hexdigest()

def sample():
    r = dict(schema="assistx.local-review-observation.v1",source="persistent-local-review",
             host="fixture",job_id="a"*64,response_sha256="b"*64,provider_response_id="fixture-1",
             model="fixture-model",source_file="fixture.py",source_revision=None,source_sha256="c"*64,
             finish_reason="stop",prompt_tokens=10,completion_tokens=5,total_tokens=15,reasoning_tokens=2,
             queue_state="candidate",duration_seconds=1,peak_temperature_mC=None,
             production_claim=False,production_admission=False,engineering_acceptance_verified=False)
    r["observation_id"] = sha(("\0".join(("local-review-v1",r["host"],r["job_id"],r["response_sha256"]))).encode())
    return r

def export(path, row):
    raw=(json.dumps(row)+"\n").encode()
    (path/"observations.jsonl").write_bytes(raw)
    (path/"manifest.json").write_text(json.dumps(dict(schema="assistx.local-review-export.v1",
        sha256=sha(raw),records=1,production_claims=0,graph_import_performed=False,content_exported=False,
        totals={row["host"]+" / "+row["model"]:dict(responses=1,prompt_tokens=row["prompt_tokens"],
            completion_tokens=row["completion_tokens"],total_tokens=row["total_tokens"])},
        states={row["queue_state"]:1})))

@pytest.mark.parametrize("key,value",[("production_claim",True),("production_admission",True),
    ("engineering_acceptance_verified",True),("total_tokens",16),("reasoning_tokens",6),
    ("observation_id","d"*64),("prompt_tokens",True),("source_revision","not-a-revision"),
    ("duration_seconds",float("nan")),("finish_reason","unknown")])
def test_invalid_observation(key,value):
    with pytest.raises(ValueError):validate_row({**sample(),key:value})

def test_manifest_integrity(tmp_path):
    export(tmp_path,sample())
    assert load_export(tmp_path)[0]["total_tokens"]==15
    with (tmp_path/"observations.jsonl").open("ab") as f:f.write(b" ")
    with pytest.raises(ValueError,match="integrity"):load_export(tmp_path)

def test_duplicate_provider_receipt_rejected(tmp_path):
    first = sample()
    second = {**first, "job_id": "e"*64}
    second["observation_id"] = sha(("\0".join(("local-review-v1", second["host"],
        second["job_id"], second["response_sha256"]))).encode())
    export(tmp_path, first)
    raw = ("\n".join(json.dumps(r) for r in (first, second))+"\n").encode()
    (tmp_path/"observations.jsonl").write_bytes(raw)
    p = tmp_path/"manifest.json"
    manifest = json.loads(p.read_text())
    manifest.update(sha256=sha(raw), records=2)
    p.write_text(json.dumps(manifest))
    assert first["observation_id"] != second["observation_id"]
    with pytest.raises(ValueError, match="duplicate observation or provider receipt"):
        load_export(tmp_path)


def test_real_graph_import_replay_and_conflict(real_graph,tmp_path):
    row=sample();export(tmp_path,row)
    with real_graph._session() as s:
        assert summarize_observations(s)["status"] == "no_imported_evidence"
        with pytest.raises(ValueError,match="constraints missing"):import_observations(s,tmp_path)
        migration=(Path(__file__).resolve().parents[1]/"migrations/20261206_local_review_observation_unique.cypher").read_text()
        for statement in migration.split(";"):
            if "CREATE CONSTRAINT" in statement:s.run(statement).consume()
        try:
            first=import_observations(s,tmp_path)
            assert first==import_observations(s,tmp_path)==dict(observations=1,total_tokens=15,production_admission=False)
            summary = summarize_observations(s)
            assert summary["totals"] == {"responses":1,"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}
            assert summary["historical_only"] is True
            assert summary["production_admission"] is False
            assert summary["groups"][0]["queue_state"] == "candidate"
            export(tmp_path,{**row,"duration_seconds":2})
            with pytest.raises(ValueError,match="conflicting immutable"):import_observations(s,tmp_path)
            assert s.run("MATCH (o:LocalReviewObservation) RETURN count(o) AS n, sum(o.total_tokens) AS tokens").single().data()=={"n":1,"tokens":15}
            assert s.run("MATCH (n) WHERE n:Task OR n:AgentRun OR n:TraceEvent RETURN count(n) AS n").single()["n"]==0
        finally:
            s.run("DROP CONSTRAINT local_review_observation_id_unique IF EXISTS").consume()
            s.run("DROP CONSTRAINT local_review_provider_receipt_unique IF EXISTS").consume()


@pytest.mark.parametrize("field,value", [("records", True), ("production_claims", False),
    ("states", {"candidate": True}), ("totals", {"fixture / fixture-model":
        {"responses": True, "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}})])
def test_manifest_requires_exact_integer_counts(tmp_path, field, value):
    export(tmp_path, sample())
    f = tmp_path / "manifest.json"
    m = json.loads(f.read_text()); m[field] = value; f.write_text(json.dumps(m))
    with pytest.raises(ValueError): load_export(tmp_path)

def test_candidate_must_have_normal_finish():
    with pytest.raises(ValueError, match="incomplete candidate"):
        validate_row({**sample(), "finish_reason": "length"})

def test_duplicate_job_with_distinct_response_rejected(tmp_path):
    first = sample()
    second = {**first, "provider_response_id": "fixture-2", "response_sha256": "e"*64}
    second["observation_id"] = sha(("\0".join(("local-review-v1", second["host"], second["job_id"],
                                         second["response_sha256"]))).encode())
    export(tmp_path, first)
    raw = (json.dumps(first)+"\n"+json.dumps(second)+"\n").encode()
    (tmp_path/"observations.jsonl").write_bytes(raw)
    f = tmp_path/"manifest.json"; m = json.loads(f.read_text()); m["sha256"] = sha(raw); m["records"] = 2
    m["states"] = {"candidate": 2}; m["totals"] = {"fixture / fixture-model":
        dict(responses=2,prompt_tokens=20,completion_tokens=10,total_tokens=30)}
    f.write_text(json.dumps(m))
    with pytest.raises(ValueError, match="duplicate observation"):
        load_export(tmp_path)

def test_real_graph_replay_detects_property_tampering(real_graph, tmp_path):
    export(tmp_path, sample())
    with real_graph._session() as s:
        migration = (Path(__file__).resolve().parents[1]/"migrations/20261206_local_review_observation_unique.cypher").read_text()
        for statement in migration.split(";"):
            if "CREATE CONSTRAINT" in statement: s.run(statement).consume()
        try:
            import_observations(s, tmp_path)
            s.run("MATCH (o:LocalReviewObservation) SET o.total_tokens=999").consume()
            with pytest.raises(ValueError, match="conflicting immutable"):
                import_observations(s, tmp_path)
            assert s.run("MATCH (o:LocalReviewObservation) RETURN o.total_tokens AS n").single()["n"] == 999
        finally:
            s.run("DROP CONSTRAINT local_review_observation_id_unique IF EXISTS").consume()
            s.run("DROP CONSTRAINT local_review_provider_receipt_unique IF EXISTS").consume()
