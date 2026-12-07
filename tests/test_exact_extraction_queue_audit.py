import importlib.util
import json
from pathlib import Path
import sqlite3

import pytest

path = Path(__file__).resolve().parents[1] / "scripts" / "audit-exact-extraction-queue.py"
spec = importlib.util.spec_from_file_location("exact_audit", path)
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


def fixture(root, *, expected="ok", answer="ok", response_id="r1", state="accepted"):
    root.mkdir(exist_ok=True)
    (root.parent / "queue.lock").touch()
    source = 'raise ValueError("ok")'
    j = dict(source_file="src/example.py", source_revision="a"*40, source=source,
             source_sha256=m.sha(source.encode()), question="Extract.", expected=expected)
    j["id"] = m.sha(json.dumps(j, sort_keys=True).encode())
    u = dict(prompt_tokens=8, completion_tokens=1, total_tokens=9)
    raw = json.dumps(dict(model=m.MODEL, id=response_id, usage=u,
                         choices=[dict(message=dict(content=answer), finish_reason="stop")])).encode()
    wire = json.dumps(dict(model=m.MODEL, messages=[dict(role="user",
        content=j["question"]+" Return only the requested value. Source:\n"+source)],
        max_tokens=32, temperature=0, stream=False,
        chat_template_kwargs={"enable_thinking":False})).encode()
    r = dict(job_id=j["id"], source_revision=j["source_revision"], source_sha256=j["source_sha256"],
             wire_sha256=m.sha(wire), response_sha256=m.sha(raw), response_id=response_id,
             usage=u, answer=answer, finish="stop", passed=answer==expected,
             production_claim=False, before=dict(pid="1",swap_kib=0,temperature_mC=40000),
             after=dict(pid="1",swap_kib=0,temperature_mC=50000), peak_mC=50000)
    (root/"jobs.json").write_text(json.dumps([j]))
    (root/(j["id"]+".response.json")).write_bytes(raw)
    with sqlite3.connect(root/"queue.sqlite3") as db:
        db.execute("CREATE TABLE jobs(id TEXT PRIMARY KEY,payload TEXT,state TEXT,receipt TEXT)")
        db.execute("INSERT INTO jobs VALUES(?,?,?,?)",(j["id"],json.dumps(j),state,json.dumps(r)))
    return j,r


def test_valid(tmp_path):
    root=tmp_path/"queue"
    fixture(root)
    result=m.audit(root)
    assert result["verified_terminal_responses"]==1
    assert result["tokens"]["total_tokens"]==9
    assert result["production_admission"] is False


def test_rejected(tmp_path):
    root=tmp_path/"queue"
    fixture(root,answer="wrong",state="rejected")
    assert m.audit(root)["queue_counts"]=={"rejected":1}


@pytest.mark.parametrize("field,value",[
    ("wire_sha256","x"),("response_sha256","x"),("production_claim",True),
    ("passed",False),("peak_mC",71000),("response_id","x"),
])
def test_tampered_receipt(tmp_path,field,value):
    root=tmp_path/"queue"
    j,r=fixture(root)
    r[field]=value
    with sqlite3.connect(root/"queue.sqlite3") as db:
        db.execute("UPDATE jobs SET receipt=?",(json.dumps(r),))
    with pytest.raises(ValueError):
        m.audit(root)


def test_manifest_divergence(tmp_path):
    root=tmp_path/"queue"
    fixture(root)
    with sqlite3.connect(root/"queue.sqlite3") as db:
        db.execute("DELETE FROM jobs")
    with pytest.raises(ValueError,match="divergence"):
        m.audit(root)


def test_unresolved_is_not_completion(tmp_path):
    root=tmp_path/"queue"
    fixture(root,state="uncertain")
    result=m.audit(root)
    assert result["unresolved_attempts"]==1
    assert result["verified_terminal_responses"]==0


def test_raw_symlink_rejected(tmp_path):
    root=tmp_path/"queue"
    j,_=fixture(root)
    p=root/(j["id"]+".response.json")
    other=tmp_path/"other.json"
    p.rename(other)
    p.symlink_to(other)
    with pytest.raises(OSError):
        m.audit(root)
