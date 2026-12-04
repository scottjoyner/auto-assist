import hashlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from assistx.heavy_agent_exact_filter import ExactFilter
from assistx.lfm3_exact_receipts import ReceiptStore, key
from assistx.lfm3_exact_tools import ExactToolHold, ExactTools, FilterGrant

RAW=b'[{"id":0,"batch":"T","units":42}]'
G=FilterGrant("p","r","source",ExactFilter(hashlib.sha256(RAW).hexdigest(),1,"T"),1000,2000)

@pytest.fixture
def root(tmp_path):
    d=tmp_path/"private";d.mkdir(mode=0o700);return d

def registry(root,loader=lambda _:RAW,auth=lambda *_:True,clock=lambda:1500):
    return ExactTools(authorize=auth,load_source=loader,clock=clock,receipt_store=ReceiptStore(root))

def test_durable_exact_receipt_reopen_and_no_source_reread(root):
    fresh=registry(root).filter("p",G)
    history=registry(root,loader=lambda _:pytest.fail("source reread")).historical_filter("p",G)
    assert history["receipt"]==fresh and history["fresh_source_read"] is False
    assert history["model_calls"]==0
    assert len(list(root.iterdir()))==1

def test_receipt_scope_and_revocation(root):
    registry(root).filter("p",G)
    for reg,p,g in ((registry(root),"other",G),
                    (registry(root,auth=lambda *_:False),"p",G),
                    (registry(root,clock=lambda:2000),"p",G),
                    (registry(root),"p",replace(G,source_id="other"))):
        with pytest.raises(ExactToolHold):reg.historical_filter(p,g)
    with pytest.raises(ExactToolHold):registry(root).filter("p",replace(G,contract=replace(G.contract,batch="O")))

def test_tampered_and_replaced_directory_held(root):
    reg=registry(root);reg.filter("p",G)
    path=root/key(G);d=json.loads(path.read_bytes())
    d["response"]["result"]["total_units"]=999
    path.write_text(json.dumps(d,sort_keys=True,separators=(",",":")))
    with pytest.raises(ExactToolHold):reg.historical_filter("p",G)
    root.rename(root.with_name("old"));root.mkdir(mode=0o700)
    with pytest.raises(ExactToolHold):reg.filter("p",G)

def test_concurrent_idempotent_publication(root):
    with ThreadPoolExecutor(max_workers=4) as pool:
        results=list(pool.map(lambda _:registry(root).filter("p",G),range(8)))
    assert all(r==results[0] for r in results)
    assert len(list(root.iterdir()))==1

def test_history_rechecks_auth_and_never_falls_back(root):
    registry(root).filter("p",G)
    flags=iter((True,False))
    with pytest.raises(ExactToolHold):registry(root,auth=lambda *_:next(flags)).historical_filter("p",G)
    with pytest.raises(ExactToolHold):
        registry(root,loader=lambda _:pytest.fail("read")).historical_filter(
            "p",replace(G,request_id="missing"))

def test_failed_source_does_not_publish(root):
    with pytest.raises(ExactToolHold):registry(root,loader=lambda _:b"[]").filter("p",G)
    assert not list(root.iterdir())

def test_directory_missing_is_not_a_cache_miss(root):
    store=ReceiptStore(root)
    root.rmdir()
    with pytest.raises(ExactToolHold):store.get(G)

def test_symlink_receipt_is_rejected(root):
    registry(root).filter("p",G)
    path=root/key(G);path.rename(root/"actual")
    path.symlink_to(root/"actual")
    with pytest.raises(ExactToolHold):registry(root).historical_filter("p",G)


def test_cross_process_idempotent_publication(root):
    source = str(Path(__file__).resolve())
    code = (
        "import runpy,sys; from pathlib import Path; "
        "ns=runpy.run_path(sys.argv[2]); "
        "ns['registry'](Path(sys.argv[1])).filter('p',ns['G'])"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

    def publish(_):
        return subprocess.run(
            [sys.executable, "-c", code, str(root), source],
            env=env, capture_output=True, text=True, timeout=10,
        )

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(publish, range(8)))
    assert all(result.returncode == 0 for result in results), [
        result.stderr for result in results if result.returncode
    ]
    assert len(list(root.iterdir())) == 1
