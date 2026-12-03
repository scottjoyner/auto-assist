import importlib.util
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "benchmark-heavy-encrypted-retention.py"
SPEC = importlib.util.spec_from_file_location("heavy_benchmark_guard_retry", SCRIPT)
benchmark = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = benchmark
SPEC.loader.exec_module(benchmark)


def test_guard_retry_resumes_existing_checkpoint_after_stable_pass(tmp_path):
    root = tmp_path / "local-root"
    root.mkdir(mode=0o700)
    replica = tmp_path / "nas-replica"
    manifest = root / ".benchmark-key-custody.json"
    calls = []
    verdicts = iter((True, False, True))
    sleeps = []

    def guard():
        return next(verdicts, True)

    def fake_run(root_arg, replica_arg, **kwargs):
        calls.append(kwargs["resume"])
        if len(calls) == 1:
            manifest.write_text("synthetic checkpoint", encoding="utf-8")
            raise RuntimeError("benchmark guard rejected run")
        return {"status": "complete"}

    result = benchmark.run_with_guard_retry(
        root,
        replica,
        cycles=2,
        tasks_per_cycle=34,
        passphrase="test-only synthetic benchmark phrase",
        guard=guard,
        stable_seconds=0,
        poll_seconds=1,
        sleep_fn=sleeps.append,
        run_fn=fake_run,
        local_storage_check=lambda _: True,
    )
    assert result == {"status": "complete"}
    assert calls == [False, True]
    assert sleeps == [1]


def test_guard_retry_does_not_resume_without_a_manifest(tmp_path):
    root = tmp_path / "local-root"
    root.mkdir(mode=0o700)
    replica = tmp_path / "nas-replica"
    calls = []
    verdicts = iter((False, True))

    def guard():
        return next(verdicts, True)

    def fake_run(root_arg, replica_arg, **kwargs):
        calls.append(kwargs["resume"])
        if len(calls) == 1:
            raise RuntimeError("benchmark guard rejected run")
        return {"status": "complete"}

    result = benchmark.run_with_guard_retry(
        root,
        replica,
        cycles=2,
        tasks_per_cycle=34,
        passphrase="test-only synthetic benchmark phrase",
        guard=guard,
        stable_seconds=0,
        poll_seconds=1,
        sleep_fn=lambda _: None,
        run_fn=fake_run,
        local_storage_check=lambda _: True,
    )
    assert result == {"status": "complete"}
    assert calls == [False, False]


def test_guard_retry_does_not_retry_non_guard_failures(tmp_path):
    root = tmp_path / "local-root"
    root.mkdir(mode=0o700)
    calls = []

    def fake_run(root_arg, replica_arg, **kwargs):
        calls.append(True)
        raise RuntimeError("database integrity failure")

    with pytest.raises(RuntimeError, match="database integrity failure"):
        benchmark.run_with_guard_retry(
            root,
            tmp_path / "nas-replica",
            cycles=2,
            tasks_per_cycle=34,
            passphrase="test-only synthetic benchmark phrase",
            guard=lambda: True,
            stable_seconds=0,
            poll_seconds=1,
            sleep_fn=lambda _: None,
            run_fn=fake_run,
            local_storage_check=lambda _: True,
        )
    assert len(calls) == 1


def test_guard_retry_waits_for_continuous_pass_window(tmp_path):
    root = tmp_path / "local-root"
    root.mkdir(mode=0o700)
    now = [0.0]
    run_times = []

    def sleep(seconds):
        now[0] += seconds

    def fake_run(root_arg, replica_arg, **kwargs):
        run_times.append(now[0])
        return {"status": "complete"}

    result = benchmark.run_with_guard_retry(
        root,
        tmp_path / "nas-replica",
        cycles=2,
        tasks_per_cycle=34,
        passphrase="test-only synthetic benchmark phrase",
        guard=lambda: True,
        stable_seconds=3,
        poll_seconds=1,
        sleep_fn=sleep,
        clock_fn=lambda: now[0],
        run_fn=fake_run,
        local_storage_check=lambda _: True,
    )
    assert result == {"status": "complete"}
    assert run_times == [3.0]



def test_guard_retry_recovers_real_benchmark_after_guard_hold(tmp_path,monkeypatch):
    original_save=benchmark.BenchmarkKeyCustody.save
    checkpointed={'value':False}
    tripped={'value':False}

    def save_after_checkpoint(self,*args,**kwargs):
        result=original_save(self,*args,**kwargs)
        if self.payload['progress']['cursor']>=102:
            checkpointed['value']=True
        return result

    def guard():
        if checkpointed['value'] and not tripped['value']:
            tripped['value']=True
            return False
        return True

    monkeypatch.setattr(benchmark.BenchmarkKeyCustody,'save',save_after_checkpoint)
    report=benchmark.run_with_guard_retry(
        tmp_path/'local-root',tmp_path/'nas-replica',
        cycles=2,tasks_per_cycle=34,
        passphrase='test-test-test-test',
        guard=guard,stable_seconds=0,poll_seconds=1,
        sleep_fn=lambda _:None,local_storage_check=lambda _:True,
    )
    assert tripped['value'] is True
    assert report['transitions']==204
    assert report['benchmark_resume_count']==1
    assert len(report['cycle_measurements'])==2
