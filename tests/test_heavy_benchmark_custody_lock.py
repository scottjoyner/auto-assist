import os
import subprocess
import sys

import pytest

from assistx.heavy_benchmark_custody import BenchmarkKeyCustody
from assistx.heavy_task_queue import QueueUnavailable

PASSPHRASE = "benchmark custody lock test passphrase"


def make_custody(root, replica):
    return BenchmarkKeyCustody.create(
        root / ".benchmark-key-custody.json",
        root=root,
        replica=replica,
        cycles=2,
        tasks_per_cycle=34,
        passphrase=PASSPHRASE,
        local_storage_check=lambda _: True,
    )


def load_custody(root, replica):
    return BenchmarkKeyCustody.load(
        root / ".benchmark-key-custody.json",
        root=root,
        replica=replica,
        cycles=2,
        tasks_per_cycle=34,
        passphrase=PASSPHRASE,
        local_storage_check=lambda _: True,
    )


def test_custody_lease_is_exclusive_and_released_by_process_exit(tmp_path):
    root = tmp_path / "local-root"
    replica = tmp_path / "nas-replica"
    root.mkdir(mode=0o700)
    replica.mkdir(mode=0o700)

    custody = make_custody(root, replica)
    with pytest.raises(QueueUnavailable, match="already in use"):
        load_custody(root, replica)
    custody.close()

    child = r"""
import os
import sys
from pathlib import Path
from assistx.heavy_benchmark_custody import BenchmarkKeyCustody
root = Path(sys.argv[1])
replica = Path(sys.argv[2])
BenchmarkKeyCustody.load(
    root / ".benchmark-key-custody.json",
    root=root, replica=replica, cycles=2, tasks_per_cycle=34,
    passphrase="benchmark custody lock test passphrase",
    local_storage_check=lambda _: True,
)
os._exit(0)
"""
    subprocess.run(
        [sys.executable, "-c", child, str(root), str(replica)],
        check=True,
        env=os.environ.copy(),
        timeout=10,
    )

    reopened = load_custody(root, replica)
    reopened.close()


def test_custody_lease_rejects_linked_or_permissive_lock_file(tmp_path):
    root = tmp_path / "local-root"
    replica = tmp_path / "nas-replica"
    root.mkdir(mode=0o700)
    replica.mkdir(mode=0o700)
    custody = make_custody(root, replica)
    custody.close()

    lock = root / ".benchmark-key-custody.lock"
    os.chmod(lock, 0o640)
    with pytest.raises(QueueUnavailable, match="lock permissions"):
        load_custody(root, replica)

    os.chmod(lock, 0o600)
    linked = root / "lock-hardlink"
    os.link(lock, linked)
    with pytest.raises(QueueUnavailable, match="lock permissions"):
        load_custody(root, replica)
    linked.unlink()
