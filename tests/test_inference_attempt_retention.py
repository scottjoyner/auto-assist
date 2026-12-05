import sqlite3

import pytest

from assistx.inference_attempt_ledger import AttemptDenied
from assistx.inference_attempt_retention import prune_capsules
from assistx.inference_attempt_witness import state_root
from test_inference_attempt_recovery import recoverable  # noqa: F401
from test_inference_attempt_witness import anchored  # noqa: F401
from test_inference_dispatch_fence import args, lab  # noqa: F401


@pytest.fixture
def populated(recoverable):
    ledger, token, grant, binding, witness, capsules = recoverable
    ledger.reserve(token, **args(binding))
    ledger.consume_dispatch(token, **args(binding))
    ledger.reserve(token, **args(binding, request_id="r2"))
    ledger.consume_dispatch(token, **args(binding, request_id="r2"))
    ledger.revoke(grant)
    assert witness.generation == 5
    return recoverable


def names(capsules):
    return {p.name for p in capsules.iterdir()}


def test_dry_run_then_bounded_apply(populated):
    ledger, _, _, _, witness, capsules = populated
    before = names(capsules)
    original = ledger.path.read_bytes()
    report = prune_capsules(ledger, keep_previous=2, max_delete=1)
    assert report.dry_run and not report.deleted and len(report.eligible) == 1
    assert report.eligible[0].startswith("1-")
    assert names(capsules) == before
    applied = prune_capsules(ledger, keep_previous=2, max_delete=1, dry_run=False)
    assert applied.deleted == report.eligible
    assert len(names(capsules)) == 4
    second = prune_capsules(ledger, keep_previous=2, dry_run=False)
    assert len(second.deleted) == 1 and second.deleted[0].startswith("2-")
    assert {p.split("-")[0] for p in names(capsules)} == {"3", "4", "5"}
    assert ledger.path.read_bytes() == original
    assert witness.generation == 5


def test_future_and_unknown_entries_preserved(populated):
    ledger, _, _, _, witness, capsules = populated
    future = capsules / f"6-{'a'*64}.sqlite"
    unknown = capsules / "unrelated-backup"
    future.write_bytes(b"staged")
    unknown.write_bytes(b"keep")
    prune_capsules(ledger, dry_run=False)
    assert future.read_bytes() == b"staged" and unknown.read_bytes() == b"keep"
    assert (capsules / ledger._name(5, witness.root)).exists()


def test_missing_current_capsule_denies_all_deletion(populated):
    ledger, _, _, _, witness, capsules = populated
    (capsules / ledger._name(5, witness.root)).unlink()
    before = names(capsules)
    with pytest.raises(AttemptDenied):
        prune_capsules(ledger, dry_run=False)
    assert names(capsules) == before


def test_rollback_live_state_denies_retention(populated):
    ledger, _, _, _, witness, capsules = populated
    with sqlite3.connect(ledger.path) as conn:
        conn.execute("UPDATE grants SET spent=0")
        assert state_root(conn) != witness.root
    before = names(capsules)
    with pytest.raises(AttemptDenied, match="retention_live_state_mismatch"):
        prune_capsules(ledger, dry_run=False)
    assert names(capsules) == before


def test_witness_changed_before_deletion(populated, monkeypatch):
    ledger, _, _, _, witness, capsules = populated
    original = witness.read
    count = 0

    def changed(authority, nonce):
        nonlocal count
        count += 1
        if count == 2:
            witness.generation += 1
        return original(authority, nonce)

    monkeypatch.setattr(witness, "read", changed)
    before = names(capsules)
    with pytest.raises(AttemptDenied, match="retention_witness_changed"):
        prune_capsules(ledger, dry_run=False)
    assert names(capsules) == before


def test_old_symlink_or_corrupt_entry_denies_batch(populated):
    ledger, _, _, _, _, capsules = populated
    oldest = min(capsules.iterdir())
    oldest.unlink()
    oldest.symlink_to(ledger.path)
    before = names(capsules)
    with pytest.raises(AttemptDenied):
        prune_capsules(ledger, dry_run=False)
    assert names(capsules) == before


def test_scan_limit_denies_all_deletion(populated, monkeypatch):
    ledger, _, _, _, _, capsules = populated
    monkeypatch.setattr("assistx.inference_attempt_retention.MAX_SCAN", 3)
    before = names(capsules)
    with pytest.raises(AttemptDenied, match="retention_scan_limit"):
        prune_capsules(ledger, dry_run=False)
    assert names(capsules) == before


@pytest.mark.parametrize("options", [dict(keep_previous=0), dict(max_delete=65), dict(dry_run=1)])
def test_invalid_limits_denied(populated, options):
    ledger, _, _, _, _, capsules = populated
    before = names(capsules)
    with pytest.raises(AttemptDenied, match="retention_arguments_invalid"):
        prune_capsules(ledger, **options)
    assert names(capsules) == before
