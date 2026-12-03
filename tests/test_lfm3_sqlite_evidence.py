import hashlib,json,sqlite3
import pytest
from dataclasses import replace
from assistx.lfm3_sqlite_evidence import SnapshotPin,SQLiteEvidence
from assistx.lfm3_exact_tools import ExactTools,FilterGrant,ExactToolHold
from assistx.heavy_agent_exact_filter import ExactFilter

ROWS=[{"id":0,"batch":"T","units":113},{"id":1,"batch":"O","units":999},{"id":2,"batch":"T","units":229}]
PAYLOAD=json.dumps(ROWS,separators=(",",":")).encode()
def sha(x):return hashlib.sha256(x).hexdigest()
def db(rows=ROWS,ddl="CREATE TABLE evidence_records(id INTEGER,batch TEXT,units INTEGER)"):
    with sqlite3.connect(":memory:") as c:
        c.execute(ddl)
        if rows:c.executemany("INSERT INTO evidence_records VALUES(?,?,?)",[(r["id"],r["batch"],r["units"]) for r in rows])
        return c.serialize()
def loader(raw,pin=None):
    return SQLiteEvidence({"snapshot":pin or SnapshotPin(sha(raw),sha(PAYLOAD),3)},lambda _:raw)
def test_real_sqlite_snapshot_through_authorized_registry():
    raw=db(list(reversed(ROWS)))
    source=loader(raw)
    g=FilterGrant("p","r","snapshot",ExactFilter(sha(PAYLOAD),3,"T"),1000,2000)
    result=ExactTools(authorize=lambda p,x:p=="p" and x==g,load_source=source,clock=lambda:1500).filter("p",g)
    assert result["result"]["total_units"]==342 and result["model_calls"]==0
    assert source("snapshot")==PAYLOAD
def test_missing_extra_duplicate_wrong_schema_and_digest():
    for raw in (db(ROWS[:-1]),db(ROWS+[ROWS[0]]),db([ROWS[0],ROWS[0],ROWS[2]]),
                db(ddl="CREATE TABLE evidence_records(id INTEGER,batch TEXT,units TEXT)")):
        with pytest.raises(ExactToolHold):loader(raw)("snapshot")
    raw=db()
    with pytest.raises(ExactToolHold):loader(raw,SnapshotPin("0"*64,sha(PAYLOAD),3))("snapshot")
    with pytest.raises(ExactToolHold):loader(raw,SnapshotPin(sha(raw),"0"*64,3))("snapshot")
def test_view_and_wal_header_rejected():
    raw=db([],ddl="CREATE VIEW evidence_records AS SELECT 0 id,'T' batch,42 units")
    with pytest.raises(ExactToolHold):loader(raw)("snapshot")
    raw=db();bad=raw[:18]+b"\x02\x02"+raw[20:]
    with pytest.raises(ExactToolHold):loader(bad)("snapshot")
def test_unknown_id_never_loads():
    source=SQLiteEvidence({"snapshot":SnapshotPin("a"*64,"b"*64,3)},lambda _:pytest.fail("read"))
    with pytest.raises(ExactToolHold):source("arbitrary")
