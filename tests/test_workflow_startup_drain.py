from pathlib import Path
import pytest
from assistx.workflow_drain import startup_workflow_mode, queue_class, permits_new_claim


def test_startup_default_and_explicit_drain(monkeypatch):
    monkeypatch.delenv('ASSISTX_WORKFLOW_STARTUP_MODE', raising=False)
    assert startup_workflow_mode() == 'resume'
    monkeypatch.setenv('ASSISTX_WORKFLOW_STARTUP_MODE', 'drain')
    assert startup_workflow_mode() == 'drain'
    monkeypatch.setenv('ASSISTX_WORKFLOW_STARTUP_MODE', 'unknown')
    with pytest.raises(ValueError): startup_workflow_mode()


@pytest.mark.parametrize('task,allowed', [
    ({'kind':'signal_request','priority':'HIGH'},False),
    ({'priority':'CRITICAL','queue_class':'interactive'},False),
    ({'payload_json':'{"queue_class":"critical"}'},True),
    ({'queue_class':'critical','payload_json':'{"queue_class":"batch"}'},False),
    ({'queue_class':'critical','payload_json':'bad'},True),
    ({'payload_json':'[]'},False),
    ({'queue_class':'background'},False),
])
def test_drain_claim_listing_same_policy(task,allowed):
    assert permits_new_claim('drain',task) is allowed
    assert permits_new_claim('resume',task)


def test_api_integration_uses_shared_policy():
    source=(Path(__file__).resolve().parents[1]/'src'/'assistx'/'api.py').read_text()
    assert '"mode": startup_workflow_mode()' in source
    assert source.count('permits_new_claim(mode, task)')==2
