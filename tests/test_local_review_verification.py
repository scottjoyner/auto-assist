import hashlib
import json
import pytest

from assistx.local_review_verification import verify_export, _decode


def row():
    r = dict(schema="assistx.local-review-observation.v1", source="persistent-local-review",
             host="test-node", job_id="a"*64, response_sha256="b"*64,
             provider_response_id="test-response", model="test-model",
             source_file="example.py", source_revision=None, source_sha256="c"*64,
             finish_reason="stop", prompt_tokens=5, completion_tokens=3, total_tokens=8,
             reasoning_tokens=None, queue_state="candidate", duration_seconds=1.2,
             peak_temperature_mC=None, production_claim=False, production_admission=False,
             engineering_acceptance_verified=False)
    r["observation_id"] = hashlib.sha256(("local-review-v1\0"+r["host"]+"\0"+
                                          r["job_id"]+"\0"+r["response_sha256"]).encode()).hexdigest()
    return r


def package(rows):
    raw = b"".join(json.dumps(r).encode()+b"\n" for r in rows)
    m = dict(schema="assistx.local-review-export.v1", records=len(rows),
             sha256=hashlib.sha256(raw).hexdigest(), graph_import_performed=False,
             content_exported=False, production_claims=0,
             states={"candidate": len(rows)},
             totals={"test-node / test-model": dict(responses=len(rows), prompt_tokens=5*len(rows),
                     completion_tokens=3*len(rows), total_tokens=8*len(rows))})
    return raw, m


def test_valid_receipt_is_nonadmitting():
    result = verify_export(*package([row()]))
    assert result["records"] == 1
    assert result["export_integrity_verified"] is True
    assert result["original_responses_verified"] is False
    assert result["engineering_acceptance_verified"] is False
    assert result["production_claims"] == 0
    assert result["production_admission"] is False
    assert result["graph_import_performed"] is False


@pytest.mark.parametrize("field,value", [
    ("production_claim", True), ("production_admission", 0),
    ("engineering_acceptance_verified", True), ("total_tokens", 9),
    ("prompt_tokens", True), ("reasoning_tokens", 4),
    ("observation_id", "d"*64), ("finish_reason", "length"),
    ("duration_seconds", -1), ("source_sha256", "bad"),
    ("provider_response_id", ""), ("extra_payload", "untrusted"),
])
def test_invalid_record_rejected(field, value):
    r = row()
    r[field] = value
    with pytest.raises(ValueError):
        verify_export(*package([r]))


def test_duplicate_record_rejected():
    with pytest.raises(ValueError, match="duplicate receipt"):
        verify_export(*package([row(), row()]))


def test_manifest_mismatch_and_authority_rejected():
    raw, manifest = package([row()])
    for key, value in [("sha256", "bad"), ("records", 2), ("totals", {}),
                       ("production_claims", False), ("graph_import_performed", True)]:
        with pytest.raises(ValueError):
            verify_export(raw, {**manifest, key: value})


def test_duplicate_json_key_rejected():
    with pytest.raises(ValueError, match="duplicate JSON key"):
        _decode(b'{"a":1,"a":2}')



def test_boolean_manifest_tally_rejected():
    raw, manifest = package([row()])
    manifest["states"]["candidate"] = True
    with pytest.raises(ValueError, match="tally types"):
        verify_export(raw, manifest)


def test_malformed_state_rejected():
    r = row()
    r["queue_state"] = []
    with pytest.raises(ValueError, match="response state"):
        verify_export(*package([r]))


@pytest.mark.parametrize("duration", [None, 0, 1.2, 86400])
def test_optional_duration_matches_import_contract(duration):
    r = row()
    r["duration_seconds"] = duration
    result = verify_export(*package([r]))
    assert result["export_integrity_verified"]
    assert not result["production_admission"]


@pytest.mark.parametrize("duration", [True, "1", -0.01, 86400.01, 10**400])
def test_invalid_duration_matches_import_contract(duration):
    r = row()
    r["duration_seconds"] = duration
    with pytest.raises(ValueError, match="invalid duration"):
        verify_export(*package([r]))
