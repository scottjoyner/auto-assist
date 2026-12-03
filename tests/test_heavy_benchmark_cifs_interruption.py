"""Opt-in integration test against a dedicated directory on a real CIFS mount.

Set HEAVY_BENCHMARK_LOCAL_TEST_ROOT and HEAVY_BENCHMARK_CIFS_TEST_ROOT to
owner-controlled local storage and a disposable directory under /nas. The test
retains its uniquely named artifacts for inspection and never unmounts /nas.
"""
import importlib.util
import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "benchmark-heavy-encrypted-retention.py"
ENABLED = bool(
    os.environ.get("HEAVY_BENCHMARK_LOCAL_TEST_ROOT")
    and os.environ.get("HEAVY_BENCHMARK_CIFS_TEST_ROOT")
)
def load_benchmark():
    spec = importlib.util.spec_from_file_location("heavy_benchmark_cifs_interruption", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def cifs_guard(path="/nas"):
    result = subprocess.run(
        ["findmnt", "-rn", "-o", "FSTYPE,SOURCE", "-T", str(path)],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    return result.returncode == 0 and any(
        fields[0] == "cifs" and fields[1].startswith("//")
        for fields in (line.split() for line in result.stdout.splitlines())
        if len(fields) == 2
    )


@pytest.mark.skipif(not ENABLED, reason="set both HEAVY_BENCHMARK_*_TEST_ROOT paths to opt in")
def test_real_cifs_replica_path_interruption_survives_process_restart():
    local_base = Path(os.environ["HEAVY_BENCHMARK_LOCAL_TEST_ROOT"])
    nas_base = Path(os.environ["HEAVY_BENCHMARK_CIFS_TEST_ROOT"])
    assert local_base.is_absolute() and local_base.is_dir()
    assert not local_base.is_symlink()
    assert nas_base.is_absolute() and Path("/nas") in nas_base.parents
    assert not nas_base.is_symlink()
    assert cifs_guard(), "/nas is not the expected live CIFS mount"

    from assistx.heavy_benchmark_custody import is_local_persistent_path
    from assistx.heavy_task_queue import QueueUnavailable

    assert is_local_persistent_path(local_base), "local custody root is not persistent local storage"
    local_info = local_base.stat()
    assert local_info.st_uid == os.geteuid()
    assert local_info.st_mode & 0o022 == 0

    nas_base.mkdir(mode=0o700, parents=True, exist_ok=True)
    assert cifs_guard(nas_base), "test replica base is not on the CIFS mount"
    run_id = secrets.token_hex(8)
    root = local_base / f"heavy-cifs-restart-{run_id}"
    replica = nas_base / run_id / "replica"
    passphrase = secrets.token_urlsafe(32)
    module = load_benchmark()

    child = r"""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from assistx.heavy_benchmark_custody import BenchmarkKeyCustody

script, root_arg, replica_arg = map(Path, sys.argv[1:4])
passphrase = sys.stdin.readline().rstrip("\n")
def guard():
    result = subprocess.run(
        ["findmnt", "-rn", "-o", "FSTYPE,SOURCE", "-T", str(replica_arg.parents[1])],
        capture_output=True, text=True, timeout=5, check=False,
    )
    return result.returncode == 0 and any(
        fields[0] == "cifs" and fields[1].startswith("//")
        for fields in (line.split() for line in result.stdout.splitlines())
        if len(fields) == 2
    )

spec = importlib.util.spec_from_file_location("heavy_benchmark_cifs_crash_child", script)
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
original_save = BenchmarkKeyCustody.save
def crash_after_first_cycle(self, create=False):
    original_save(self, create=create)
    if self.payload["progress"]["cursor"] >= 102:
        os._exit(73)
BenchmarkKeyCustody.save = crash_after_first_cycle
module.run(
    root_arg, replica_arg, cycles=2, tasks_per_cycle=34,
    passphrase=passphrase, guard=guard,
)
os._exit(74)
"""
    result = subprocess.run(
        [sys.executable, "-c", child, str(SCRIPT), str(root), str(replica)],
        input=passphrase + "\n",
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=os.environ.copy(),
    )
    assert result.returncode == 73, result.stderr
    assert cifs_guard()
    manifest = root / ".benchmark-key-custody.json"
    assert manifest.is_file()
    envelope = json.loads(manifest.read_bytes())
    assert envelope["aead"] == "AES-256-GCM"
    assert not manifest.is_relative_to(nas_base)
    first_segment = next(replica.glob("segment-*.json"))
    first_bytes = first_segment.read_bytes()
    manifest_before_interruption = manifest.read_bytes()

    offline = replica.with_name("replica-interrupted")
    replica.rename(offline)
    try:
        with pytest.raises(QueueUnavailable, match="existing local root and NAS replica"):
            module.run(
                root, replica, cycles=2, tasks_per_cycle=34,
                passphrase=passphrase, guard=lambda: cifs_guard(nas_base), resume=True,
            )
        assert manifest.read_bytes() == manifest_before_interruption
    finally:
        offline.rename(replica)

    report = module.run(
        root, replica, cycles=2, tasks_per_cycle=34,
        passphrase=passphrase, guard=lambda: cifs_guard(nas_base), resume=True,
    )
    assert report["transitions"] == 204
    assert report["benchmark_resume_count"] == 1
    assert report["benchmark_keys_encrypted_local_only"] is True
    assert first_segment.read_bytes() == first_bytes
    assert cifs_guard()
