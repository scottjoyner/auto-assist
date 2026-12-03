import importlib.util
import os
import subprocess
import sys
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "benchmark-heavy-encrypted-retention.py"
PASSPHRASE = "benchmark process restart passphrase"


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
        [sys.executable, "-c", child, str(SCRIPT), str(root), str(replica), PASSPHRASE],
        env=os.environ.copy(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 73, result.stderr

    import sqlite3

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
        passphrase=PASSPHRASE,
        local_storage_check=lambda _: True,
        resume=True,
    )
    assert report["transitions"] == 204
    assert report["restored_counts"]["transition"] == 204
    assert report["benchmark_resume_count"] == 1
    assert first_segment.read_bytes() == first_segment_bytes
    assert len(report["cycle_measurements"]) == 2
    assert report["source_unavailable_during_restore"] is True
