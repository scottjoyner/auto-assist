import os
import stat

import pytest

from assistx.heavy_benchmark_custody import BenchmarkKeyCustody
from assistx.heavy_task_queue import QueueUnavailable


def test_key_custody_is_encrypted_private_and_restart_loadable(tmp_path):
    root=tmp_path/'local-root'
    replica=tmp_path/'replica'
    root.mkdir(mode=0o700)
    replica.mkdir(mode=0o700)
    manifest=root/'.benchmark-key-custody.json'
    check=lambda _:True
    custody=BenchmarkKeyCustody.create(
        manifest,root=root,replica=replica,cycles=2,tasks_per_cycle=34,
        passphrase='a-long-benchmark-passphrase',local_storage_check=check,
    )
    raw=manifest.read_bytes()
    assert stat.S_IMODE(manifest.stat().st_mode)==0o600
    assert stat.S_IMODE(root.stat().st_mode)==0o700
    assert custody.key('owner').hex().encode() not in raw
    assert custody.key('encryption').hex().encode() not in raw
    custody.close()
    loaded=BenchmarkKeyCustody.load(
        manifest,root=root,replica=replica,cycles=2,tasks_per_cycle=34,
        passphrase='a-long-benchmark-passphrase',local_storage_check=check,
    )
    for name in ('owner','transport','archive','encryption'):
        assert loaded.key(name)==custody.key(name)
    loaded.close()
    with pytest.raises(QueueUnavailable,match='authentication'):
        BenchmarkKeyCustody.load(
            manifest,root=root,replica=replica,cycles=2,tasks_per_cycle=34,
            passphrase='wrong-benchmark-passphrase',local_storage_check=check,
        )


def test_key_custody_rejects_nonlocal_storage_and_scope_changes(tmp_path):
    root=tmp_path/'local-root'
    replica=tmp_path/'replica'
    root.mkdir(mode=0o700)
    replica.mkdir(mode=0o700)
    with pytest.raises(QueueUnavailable,match='local persistent'):
        BenchmarkKeyCustody.create(
            root/'.benchmark-key-custody.json',root=root,replica=replica,
            cycles=2,tasks_per_cycle=34,passphrase='a-long-benchmark-passphrase',
            local_storage_check=lambda _:False,
        )
    custody=BenchmarkKeyCustody.create(
        root/'.benchmark-key-custody.json',root=root,replica=replica,
        cycles=2,tasks_per_cycle=34,passphrase='a-long-benchmark-passphrase',
        local_storage_check=lambda _:True,
    )
    custody.close()
    with pytest.raises(QueueUnavailable,match='scope mismatch'):
        BenchmarkKeyCustody.load(
            root/'.benchmark-key-custody.json',root=root,replica=replica,
            cycles=3,tasks_per_cycle=34,passphrase='a-long-benchmark-passphrase',
            local_storage_check=lambda _:True,
        )
