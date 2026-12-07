import sqlite3
from pathlib import Path
import pytest
from assistx.hermes_local_usage import read_local_usage, compare_snapshots

MODEL="thinkingmachines/inkling-2-mini"

@pytest.fixture
def db(tmp_path):
    p=tmp_path/"hermes.db"
    with sqlite3.connect(p) as c:
        c.execute("CREATE TABLE session_model_usage(model,billing_provider,billing_base_url,api_call_count,input_tokens,output_tokens,reasoning_tokens,first_seen,last_seen)")
        c.executemany("INSERT INTO session_model_usage VALUES(?,?,?,?,?,?,?,?,?)",[
            (MODEL,"lmstudio","http://127.0.0.1:1234/v1",2,100,20,5,1,2),
            (MODEL,"lmstudio","http://localhost:1234/v1",1,30,10,3,1,3),
            (MODEL,"lmstudio","http://example.invalid:1234/v1",9,900,900,900,1,4),
            ("other","lmstudio","http://127.0.0.1:1234/v1",9,900,900,900,1,4),
            (MODEL,"other","http://127.0.0.1:1234/v1",9,900,900,900,1,4)])
    return p

def read(db):
    return read_local_usage(db,host="xwing",model=MODEL)

def test_exact_route_and_accounting(db):
    r=read(db)
    assert r["counters"]==dict(usage_rows=2,api_calls=3,input_tokens=130,output_tokens=30,reasoning_tokens=8)
    assert r["total_tokens"]==160
    assert r["add_to_receipt_totals"] is False and r["production_admission"] is False
    assert read(db)["snapshot_id"]==r["snapshot_id"]

def test_delta_and_reset(db):
    a=read(db)
    with sqlite3.connect(db) as c:
        c.execute("UPDATE session_model_usage SET input_tokens=input_tokens+10 WHERE billing_base_url LIKE 'http://localhost:%'")
    b=read(db)
    assert compare_snapshots(a,b)["total_tokens"]==10
    assert compare_snapshots(b,b)["total_tokens"]==0
    with sqlite3.connect(db) as c:
        c.execute("UPDATE session_model_usage SET input_tokens=0")
    assert compare_snapshots(b,read(db))["status"]=="counter_reset_or_pruned"

def test_tampered_snapshot(db):
    a=read(db);b={**a,"total_tokens":999}
    with pytest.raises(ValueError,match="integrity"):compare_snapshots(a,b)

def test_invalid_counter(db):
    with sqlite3.connect(db) as c:
        c.execute("UPDATE session_model_usage SET input_tokens=-1")
    with pytest.raises(ValueError,match="counter"):read(db)

def test_missing_db_not_created(tmp_path):
    p=tmp_path/"absent.db"
    with pytest.raises(sqlite3.OperationalError):read(p)
    assert not p.exists()

def test_no_matching_usage(db):
    r=read_local_usage(db,host="xwing",model="missing")
    assert r["status"]=="no_matching_usage" and r["total_tokens"]==0
    assert compare_snapshots(r,r)["delta"] is None


@pytest.mark.parametrize("field,value",[
    ("input_tokens",-1),("input_tokens",None),("api_call_count",1.5),
    ("reasoning_tokens",-1),("first_seen",4),("last_seen",None),
])
def test_bad_individual_row_not_hidden_by_aggregate(db,field,value):
    with sqlite3.connect(db) as c:
        c.execute(f"UPDATE session_model_usage SET {field}=? WHERE billing_base_url='http://localhost:1234/v1'", (value,))
        c.execute("UPDATE session_model_usage SET billing_base_url='http://127.0.0.1:1234/v1' WHERE billing_base_url='http://localhost:1234/v1'")
    with pytest.raises(ValueError,match="counter or timestamp"):
        read(db)
