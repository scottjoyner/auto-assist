import importlib.util
from pathlib import Path


def benchmark():
    path=Path(__file__).resolve().parents[1]/'scripts'/'benchmark-heavy-encrypted-retention.py'
    spec=importlib.util.spec_from_file_location('encrypted_retention_fixture',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


def test_encrypted_retention_benchmark_small_end_to_end(tmp_path):
    m=benchmark();report=m.run(tmp_path/'local',tmp_path/'replica',cycles=2,tasks_per_cycle=34)
    assert report['synthetic_only'] and report['production_retention_authorized'] is False
    assert report['tasks']==68 and report['transitions']==204 and report['archive_segments']==2
    assert report['source_unavailable_during_restore'] is True
    assert report['restored_counts']=={'task':68,'transition':204,'artifact':68,'edges':272,'batches':4}
    assert report['replay_indexes']['inbox_retired_event']['rows']==204
    assert report['replay_indexes']['inbox_retired_event']['key_payload_bytes']==204*32
    assert report['replay_indexes']['staging_retired_node']['rows']==272
    assert report['replay_indexes']['inbox_retired_task']['rows']==68
    assert report['replay_indexes']['inbox_retired_task']['key_payload_bytes']==68*32
    assert report['replay_indexes']['staging_retired_node']['key_payload_bytes']==272*32
    assert report['replay_indexes']['staging_retired_task']['rows']==68
    assert report['replay_indexes']['staging_retired_task']['key_payload_bytes']==68*32
    assert report['replay_indexes']['staging_retired_batch']['rows']==4
    assert report['replay_indexes']['staging_retired_batch']['key_payload_bytes']==4*64
    assert report['graph_indexes']['inbox_task']['rows']==0
    assert report['graph_indexes']['inbox_task']['key_payload_bytes']==0
    assert report['graph_indexes']['staging_node']['rows']==0
    assert report['graph_indexes']['staging_node']['key_payload_bytes']==0
    assert report['graph_indexes']['staging_edge']['rows']==0
    assert report['graph_indexes']['staging_edge']['key_payload_bytes']==0
    assert (tmp_path/'local'/'report.json').exists()


def test_encrypted_retention_benchmark_refuses_unbounded_or_existing_destinations(tmp_path):
    m=benchmark()
    for cycles,tasks in ((1,300),(1201,300),(1200,301),(1200,3000)):
        try:m.validate_policy(tmp_path/'local',tmp_path/'replica',cycles,tasks)
        except ValueError:pass
        else:raise AssertionError('invalid benchmark policy admitted')
    (tmp_path/'local').mkdir()
    try:m.validate_policy(tmp_path/'local',tmp_path/'replica',2,34)
    except ValueError:pass
    else:raise AssertionError('existing benchmark destination admitted')


def test_encrypted_retention_benchmark_accepts_one_million_transition_policy(tmp_path):
    m=benchmark()
    assert m.validate_policy(tmp_path/'local-1m',tmp_path/'replica-1m',1112,300) is None
