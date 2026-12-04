import hashlib,json
from dataclasses import replace
import pytest
from assistx.heavy_agent_exact_filter import ExactFilter,select,FilterHold

def fixture():
    rows=[{"id":j,"batch":"T" if j in (0,119,239) else "O",
           "units":{0:113,119:229,239:347}.get(j,(j*17+31)%997)} for j in range(240)]
    raw=json.dumps(rows).encode()
    return raw,ExactFilter(hashlib.sha256(raw).hexdigest(),240,"T")

def test_full_evidence_filter_without_inference():
    raw,c=fixture();r=select(raw,c)
    assert r["selection"]=={"records":[{"id":0,"units":113},{"id":119,"units":229},{"id":239,"units":347}]}
    assert r["total_units"]==689 and r["inference_calls"]==0
    assert r["source_rows"]==240 and not r["admission_granted"]

def test_missing_wrong_or_duplicate_source_is_held():
    raw,c=fixture()
    with pytest.raises(FilterHold):select(raw,replace(c,source_sha256="0"*64))
    rows=json.loads(raw)
    for bad in (rows[:-1], rows[:-1]+[rows[0]], [dict(rows[0],units=True)]+rows[1:]):
        payload=json.dumps(bad).encode()
        with pytest.raises(FilterHold):select(payload,replace(c,source_sha256=hashlib.sha256(payload).hexdigest()))

def test_valid_empty_exact_match():
    raw,c=fixture()
    assert select(raw,replace(c,batch="ABSENT"))["selection"]=={"records":[]}
