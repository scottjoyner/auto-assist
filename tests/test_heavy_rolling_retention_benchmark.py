import importlib.util
from pathlib import Path
import pytest


def test_rolling_retention_smoke(tmp_path):
    p=Path(__file__).resolve().parents[1]/'scripts'/'benchmark-heavy-rolling-retention.py';spec=importlib.util.spec_from_file_location('rolling_fixture',p);module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    with pytest.raises(RuntimeError,match='pressure HOLD'):module.run(tmp_path/'denied',cycles=2,tasks_per_cycle=34,guard=lambda:False)
    assert not (tmp_path/'denied').exists()
    r=module.run(tmp_path/'smoke',cycles=2,tasks_per_cycle=34,guard=lambda:True)
    assert r['capacity_multiple']==2 and r['transitions']==204 and r['content_audit']=='verified' and r['inbox_hot_events']==r['staging_hot_events']==0
