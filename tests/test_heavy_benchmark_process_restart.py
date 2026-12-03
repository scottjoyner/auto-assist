import importlib.util
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "benchmark-heavy-encrypted-retention.py"
TEST_PHRASE = "test-test-test-test"


def load_benchmark():
    spec = importlib.util.spec_from_file_location("heavy_encrypted_benchmark_restart_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_process_death_after_durable_cycle_checkpoint_resumes_without_recopy(tmp_path):
    root = tmp_path / "local-root"
    replica = tmp_path / "nas-replica"
    module = load_benchmark()

    child = r"""
import importlib.util
import os
import sys
from pathlib import Path
from assistx.heavy_benchmark_custody import BenchmarkKeyCustody

script = Path(sys.argv[1])
root = Path(sys.argv[2])
replica = Path(sys.argv[3])
passphrase = sys.argv[4]
spec = importlib.util.spec_from_file_location("heavy_encrypted_benchmark_crash_child", script)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)

original_save = BenchmarkKeyCustody.save
def crash_after_checkpoint(self, create=False):
    original_save(self, create=create)
    if self.payload["progress"]["cursor"] >= 102:
        os._exit(73)

BenchmarkKeyCustody.save = crash_after_checkpoint
module.run(
    root, replica, cycles=2, tasks_per_cycle=34,
    passphrase=passphrase, local_storage_check=lambda _: True,
)
os._exit(74)
"""
    result = subprocess.run(
        [sys.executable, "-c", child, str(SCRIPT), str(root), str(replica), TEST_PHRASE],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 73, result.stderr

    with sqlite3.connect(root / "inbox.db") as connection:
        assert connection.execute("SELECT through FROM inbox_retention").fetchone()[0] == 102
    with sqlite3.connect(root / "staging.db") as connection:
        assert connection.execute("SELECT through FROM staging_retention").fetchone()[0] == 102

    first_segment = next(replica.glob("segment-*.json"))
    first_segment_bytes = first_segment.read_bytes()

    report = module.run(
        root,
        replica,
        cycles=2,
        tasks_per_cycle=34,
        passphrase=TEST_PHRASE,
        local_storage_check=lambda _: True,
        resume=True,
    )
    assert report["transitions"] == 204
    assert report["restored_counts"]["transition"] == 204
    assert report["benchmark_resume_count"] == 1
    assert first_segment.read_bytes() == first_segment_bytes
    assert len(report["cycle_measurements"]) == 2
    assert report["source_unavailable_during_restore"] is True



def test_sigkill_after_durable_cycle_checkpoint_resumes_without_recopy(tmp_path):
    root = tmp_path / "local-root"
    replica = tmp_path / "nas-replica"
    marker = tmp_path / "durable-checkpoint.ready"
    module = load_benchmark()

    child = r"""
import importlib.util
import sys
import time
from pathlib import Path
from assistx.heavy_benchmark_custody import BenchmarkKeyCustody

script, root, replica, marker = map(Path, sys.argv[1:5])
passphrase = sys.stdin.readline().rstrip("\n")
spec = importlib.util.spec_from_file_location("heavy_encrypted_benchmark_sigkill_child", script)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)

original_save = BenchmarkKeyCustody.save
def pause_after_durable_checkpoint(self, create=False):
    original_save(self, create=create)
    if self.payload["progress"]["cursor"] >= 102:
        marker.write_text("durable", encoding="ascii")
        while True:
            time.sleep(1)

BenchmarkKeyCustody.save = pause_after_durable_checkpoint
module.run(
    root, replica, cycles=2, tasks_per_cycle=34,
    passphrase=passphrase, local_storage_check=lambda _: True,
)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", child, str(SCRIPT), str(root), str(replica), str(marker)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=os.environ.copy(),
    )
    assert process.stdin is not None
    process.stdin.write(TEST_PHRASE + "\n")
    process.stdin.flush()
    process.stdin.close()
    # communicate() flushes stdin unless the closed pipe reference is cleared.
    process.stdin = None

    deadline = time.monotonic() + 30
    while not marker.is_file():
        if process.poll() is not None:
            stdout, stderr = process.communicate()
            raise AssertionError(f"child exited before durable checkpoint: {stdout} {stderr}")
        if time.monotonic() >= deadline:
            process.kill()
            stdout, stderr = process.communicate()
            raise AssertionError(f"timed out waiting for durable checkpoint: {stdout} {stderr}")
        time.sleep(0.05)

    os.kill(process.pid, signal.SIGKILL)
    returncode = process.wait(timeout=10)
    stdout, stderr = process.communicate()
    assert returncode == -signal.SIGKILL, (stdout, stderr)

    with sqlite3.connect(root / "inbox.db") as connection:
        assert connection.execute("SELECT through FROM inbox_retention").fetchone()[0] == 102
    with sqlite3.connect(root / "staging.db") as connection:
        assert connection.execute("SELECT through FROM staging_retention").fetchone()[0] == 102

    first_segment = next(replica.glob("segment-*.json"))
    first_segment_bytes = first_segment.read_bytes()
    report = module.run(
        root,
        replica,
        cycles=2,
        tasks_per_cycle=34,
        passphrase=TEST_PHRASE,
        local_storage_check=lambda _: True,
        resume=True,
    )
    assert report["transitions"] == 204
    assert report["benchmark_resume_count"] == 1
    assert first_segment.read_bytes() == first_segment_bytes
    assert report["source_unavailable_during_restore"] is True
