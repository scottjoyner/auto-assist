import errno
import fcntl
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import assistx.heavy_cold_tombstone as cold_module
import assistx.heavy_cold_tombstone_replica as replica_module
from assistx.heavy_cold_tombstone import compact_partitioned_index_to_cold
from assistx.heavy_cold_tombstone_replica import (
    replicate_cold_snapshot,
    restore_cold_replica,
    verify_cold_replica,
)
from assistx.heavy_partitioned_tombstone import PartitionedExactTombstoneIndex
from assistx.heavy_task_queue import QueueUnavailable

NAMESPACE = "inbox_retired_event"
BINDING = "ab" * 32
KEY_EPOCH = "cd" * 32


def key(partition, number):
    suffix = hashlib.sha256(f"key:{partition}:{number}".encode()).digest()[1:]
    return bytes((partition,)) + suffix


def make_index(path, keys):
    connection = sqlite3.connect(path)
    index = PartitionedExactTombstoneIndex(NAMESPACE)
    connection.execute("BEGIN")
    index.bind(connection, binding=BINDING)
    index.insert_many(connection, keys)
    connection.commit()
    return connection, index


def snapshot(root, connection, index):
    connection.execute("BEGIN")
    result = compact_partitioned_index_to_cold(
        root, index, connection, key_epoch=KEY_EPOCH
    )
    connection.commit()
    return result


def build_two_generations(tmp_path):
    old_keys = [key(0x10, 1), key(0x10, 2), key(0x20, 3)]
    first_connection, first_index = make_index(tmp_path / "first.db", old_keys)
    first = snapshot(tmp_path / "cold", first_connection, first_index)
    first_connection.close()

    delta_keys = [old_keys[1], key(0x10, 4), key(0x30, 5)]
    second_connection, second_index = make_index(tmp_path / "delta.db", delta_keys)
    second = snapshot(tmp_path / "cold", second_connection, second_index)
    second_connection.close()
    return first, second, old_keys + delta_keys



def _run_killed_child(mode, *arguments):
    source_root = Path(__file__).resolve().parents[1] / "src"
    script = r"""
import os
import sys
import types
from pathlib import Path

source_root = Path(sys.argv[1])
mode = sys.argv[2]
arguments = sys.argv[3:]
package = types.ModuleType("assistx")
package.__path__ = [str(source_root / "assistx")]
sys.modules["assistx"] = package
from assistx import heavy_cold_tombstone_replica as replica

namespace = "inbox_retired_event"
binding = "ab" * 32
key_epoch = "cd" * 32

if mode == "replicate-after-first-object":
    source, root, replica_id = Path(arguments[0]), Path(arguments[1]), arguments[2]
    original = replica._copy_atomic
    def terminate_after_copy(*args, **kwargs):
        original(*args, **kwargs)
        os._exit(86)
    replica._copy_atomic = terminate_after_copy
    replica.replicate_cold_snapshot(
        source, root, namespace=namespace, binding=binding,
        key_epoch=key_epoch, replica_id=replica_id,
    )
elif mode == "replicate-before-receipt":
    source, root, replica_id = Path(arguments[0]), Path(arguments[1]), arguments[2]
    original = replica._write_atomic
    def terminate_before_receipt(destination, content, **kwargs):
        if destination.name == "RECEIPT.json":
            os._exit(87)
        return original(destination, content, **kwargs)
    replica._write_atomic = terminate_before_receipt
    replica.replicate_cold_snapshot(
        source, root, namespace=namespace, binding=binding,
        key_epoch=key_epoch, replica_id=replica_id,
    )
elif mode == "restore-after-first-object":
    root, replica_id, destination = Path(arguments[0]), arguments[1], Path(arguments[2])
    expected_manifest, expected_receipt = arguments[3], arguments[4]
    original = replica._copy_atomic
    def terminate_after_copy(*args, **kwargs):
        original(*args, **kwargs)
        os._exit(88)
    replica._copy_atomic = terminate_after_copy
    replica.restore_cold_replica(
        root, replica_id, destination,
        expected_manifest_sha256=expected_manifest,
        expected_receipt_sha256=expected_receipt,
    )
else:
    raise SystemExit("unknown process-kill mode")
"""
    completed = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            str(source_root),
            mode,
            *map(str, arguments),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return completed.returncode

def test_replica_readback_restore_and_exact_content_match(tmp_path):
    _, source, expected_keys = build_two_generations(tmp_path)
    replica_root = tmp_path / "nas"
    replica_root.mkdir()

    verified = replicate_cold_snapshot(
        tmp_path / "cold",
        replica_root,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        replica_id="a" * 32,
    )
    assert verified.freshness_anchored is False
    assert verified.manifest_sha256 == source.manifest_digest_sha256
    assert verified.object_count >= 4

    reverified = verify_cold_replica(
        replica_root,
        verified.replica_id,
        expected_receipt_sha256=verified.receipt_sha256,
    )
    assert reverified == verified
    anchored = verify_cold_replica(
        replica_root,
        verified.replica_id,
        expected_manifest_sha256=source.manifest_digest_sha256,
    )
    assert anchored.freshness_anchored is True

    restored = restore_cold_replica(
        replica_root,
        verified.replica_id,
        tmp_path / "restored",
        expected_manifest_sha256=source.manifest_digest_sha256,
        expected_receipt_sha256=verified.receipt_sha256,
    )
    assert restored.manifest_digest_sha256 == source.manifest_digest_sha256
    assert restored.audit()["content_root_sha256"] == source.audit()["content_root_sha256"]
    assert restored.audit()["rows"] == len(set(expected_keys))
    assert all(restored.contains(item) for item in set(expected_keys))
    assert not restored.contains(key(0x10, 99))


def test_replication_does_not_require_hardlinks_locks_or_posix_modes(
    tmp_path, monkeypatch
):
    connection, index = make_index(
        tmp_path / "source.db", [key(0x01, 1), key(0x02, 2)]
    )
    cold = snapshot(tmp_path / "cold", connection, index)
    connection.close()
    replica_root = tmp_path / "nas"
    replica_root.mkdir()

    def unsupported(*_args, **_kwargs):
        raise OSError(errno.EINVAL, "operation not supported by CIFS")

    def denied_lock(*_args, **_kwargs):
        raise OSError(errno.EACCES, "lock denied by CIFS")

    monkeypatch.setattr(cold_module.os, "link", unsupported)
    monkeypatch.setattr(fcntl, "flock", denied_lock)

    verified = replicate_cold_snapshot(
        tmp_path / "cold",
        replica_root,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        replica_id="b" * 32,
    )
    replica_dir = replica_root / "replicas" / verified.replica_id
    receipt_path = replica_dir / "RECEIPT.json"
    os.chmod(receipt_path, 0o444)
    for path in (replica_dir / "objects").iterdir():
        os.chmod(path, 0o555)

    assert verify_cold_replica(
        replica_root,
        verified.replica_id,
        expected_manifest_sha256=cold.manifest_digest_sha256,
    ).receipt_sha256 == verified.receipt_sha256


def test_interrupted_new_replica_does_not_damage_previous_verified_copy(
    tmp_path, monkeypatch
):
    connection, index = make_index(
        tmp_path / "source.db", [key(0x01, 1), key(0x02, 2)]
    )
    snapshot(tmp_path / "cold", connection, index)
    connection.close()
    replica_root = tmp_path / "nas"
    replica_root.mkdir()

    good = replicate_cold_snapshot(
        tmp_path / "cold",
        replica_root,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        replica_id="c" * 32,
    )
    original_copy = replica_module._copy_atomic
    calls = 0

    def fail_second_copy(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise QueueUnavailable("simulated transfer interruption")
        return original_copy(*args, **kwargs)

    monkeypatch.setattr(replica_module, "_copy_atomic", fail_second_copy)
    with pytest.raises(QueueUnavailable, match="simulated transfer interruption"):
        replicate_cold_snapshot(
            tmp_path / "cold",
            replica_root,
            namespace=NAMESPACE,
            binding=BINDING,
            key_epoch=KEY_EPOCH,
            replica_id="d" * 32,
        )

    failed_dir = replica_root / "replicas" / ("d" * 32)
    assert failed_dir.is_dir()
    assert not (failed_dir / "RECEIPT.json").exists()
    still_good = verify_cold_replica(
        replica_root,
        good.replica_id,
        expected_manifest_sha256=good.manifest_sha256,
    )
    assert still_good.receipt_sha256 == good.receipt_sha256
    assert still_good.manifest_sha256 == good.manifest_sha256


def test_replica_rejects_corrupt_object_and_stale_manifest_anchor(tmp_path):
    _, source, _ = build_two_generations(tmp_path)
    replica_root = tmp_path / "nas"
    replica_root.mkdir()
    verified = replicate_cold_snapshot(
        tmp_path / "cold",
        replica_root,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        replica_id="e" * 32,
    )

    with pytest.raises(QueueUnavailable, match="trusted witness head"):
        verify_cold_replica(
            replica_root,
            verified.replica_id,
            expected_manifest_sha256="00" * 32,
        )

    receipt = json.loads(
        (replica_root / "replicas" / verified.replica_id / "RECEIPT.json").read_text()
    )
    segment = next(item for item in receipt["objects"] if item["kind"] == "segment")
    object_path = (
        replica_root
        / "replicas"
        / verified.replica_id
        / "objects"
        / f"segment-{segment['sha256']}.blob"
    )
    os.chmod(object_path, 0o644)
    raw = object_path.read_bytes()
    object_path.write_bytes(bytes((raw[0] ^ 0xFF,)) + raw[1:])
    with pytest.raises(QueueUnavailable):
        verify_cold_replica(
            replica_root,
            verified.replica_id,
            expected_manifest_sha256=source.manifest_digest_sha256,
        )


def test_replica_requires_complete_manifest_ancestry(tmp_path):
    _, source, _ = build_two_generations(tmp_path)
    replica_root = tmp_path / "nas"
    replica_root.mkdir()
    verified = replicate_cold_snapshot(
        tmp_path / "cold",
        replica_root,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        replica_id="f" * 32,
    )
    receipt = json.loads(
        (replica_root / "replicas" / verified.replica_id / "RECEIPT.json").read_text()
    )
    old_manifest = next(
        item
        for item in receipt["objects"]
        if item["kind"] == "manifest"
        and item["sha256"] != source.manifest_digest_sha256
    )
    old_path = (
        replica_root
        / "replicas"
        / verified.replica_id
        / "objects"
        / f"manifest-{old_manifest['sha256']}.blob"
    )
    old_path.unlink()
    with pytest.raises(QueueUnavailable):
        verify_cold_replica(
            replica_root,
            verified.replica_id,
            expected_manifest_sha256=source.manifest_digest_sha256,
        )


def test_restore_requires_new_destination_and_trusted_manifest_digest(tmp_path):
    _, source, _ = build_two_generations(tmp_path)
    replica_root = tmp_path / "nas"
    replica_root.mkdir()
    verified = replicate_cold_snapshot(
        tmp_path / "cold",
        replica_root,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        replica_id="1" * 32,
    )
    with pytest.raises(QueueUnavailable, match="already exists"):
        restore_cold_replica(
            replica_root,
            verified.replica_id,
            tmp_path / "cold",
            expected_manifest_sha256=source.manifest_digest_sha256,
            expected_receipt_sha256=verified.receipt_sha256,
        )
    with pytest.raises(QueueUnavailable, match="trusted witness head"):
        restore_cold_replica(
            replica_root,
            verified.replica_id,
            tmp_path / "wrong-anchor-restore",
            expected_manifest_sha256="00" * 32,
            expected_receipt_sha256=verified.receipt_sha256,
        )

    restored = restore_cold_replica(
        replica_root,
        verified.replica_id,
        tmp_path / "restored",
        expected_manifest_sha256=source.manifest_digest_sha256,
        expected_receipt_sha256=verified.receipt_sha256,
    )
    assert restored.manifest_digest_sha256 == source.manifest_digest_sha256


def test_segment_verifier_returns_and_binds_partition_root(tmp_path):
    connection, index = make_index(
        tmp_path / "source.db", [key(0x21, 1), key(0x21, 2)]
    )
    cold = snapshot(tmp_path / "cold", connection, index)
    connection.close()
    manifest = cold.manifest
    descriptor = manifest["segments"]["21"]
    segment_path = tmp_path / "cold" / "segments" / f"{descriptor['sha256']}.keys"

    actual_root = replica_module._verify_segment(
        segment_path,
        digest=descriptor["sha256"],
        partition=0x21,
        descriptor=descriptor,
        manifest=manifest,
    )
    assert actual_root == manifest["partition_roots_sha256"]["21"]

    altered = dict(manifest)
    altered_roots = dict(manifest["partition_roots_sha256"])
    altered_roots["21"] = "ff" * 32
    altered["partition_roots_sha256"] = altered_roots
    with pytest.raises(QueueUnavailable, match="does not match its manifest"):
        replica_module._verify_segment(
            segment_path,
            digest=descriptor["sha256"],
            partition=0x21,
            descriptor=descriptor,
            manifest=altered,
        )


def test_interruption_before_receipt_publication_leaves_unselectable_orphan(
    tmp_path, monkeypatch
):
    connection, index = make_index(
        tmp_path / "source.db", [key(0x01, 1), key(0x02, 2)]
    )
    snapshot(tmp_path / "cold", connection, index)
    connection.close()
    replica_root = tmp_path / "nas"
    replica_root.mkdir()

    def interrupt_receipt(*_args, **_kwargs):
        raise QueueUnavailable("simulated interruption before receipt publication")

    monkeypatch.setattr(replica_module, "_write_atomic", interrupt_receipt)
    with pytest.raises(QueueUnavailable, match="before receipt publication"):
        replicate_cold_snapshot(
            tmp_path / "cold",
            replica_root,
            namespace=NAMESPACE,
            binding=BINDING,
            key_epoch=KEY_EPOCH,
            replica_id="2" * 32,
        )

    replica_dir = replica_root / "replicas" / ("2" * 32)
    assert len(list((replica_dir / "objects").glob("*.blob"))) == 3
    assert not (replica_dir / "RECEIPT.json").exists()
    with pytest.raises(QueueUnavailable):
        verify_cold_replica(replica_root, "2" * 32)


def test_interrupted_restore_removes_staging_and_preserves_replica(
    tmp_path, monkeypatch
):
    connection, index = make_index(
        tmp_path / "source.db", [key(0x01, 1), key(0x02, 2)]
    )
    cold = snapshot(tmp_path / "cold", connection, index)
    connection.close()
    replica_root = tmp_path / "nas"
    replica_root.mkdir()
    verified = replicate_cold_snapshot(
        tmp_path / "cold",
        replica_root,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        replica_id="3" * 32,
    )

    original_copy = replica_module._copy_atomic
    calls = 0

    def interrupt_restore(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise QueueUnavailable("simulated restore interruption")
        return original_copy(*args, **kwargs)

    monkeypatch.setattr(replica_module, "_copy_atomic", interrupt_restore)
    destination = tmp_path / "interrupted-restore"
    with pytest.raises(QueueUnavailable, match="restore interruption"):
        restore_cold_replica(
            replica_root,
            verified.replica_id,
            destination,
            expected_manifest_sha256=cold.manifest_digest_sha256,
            expected_receipt_sha256=verified.receipt_sha256,
        )

    assert not destination.exists()
    assert not list(tmp_path.glob(".cold-restore-*"))
    assert verify_cold_replica(
        replica_root,
        verified.replica_id,
        expected_receipt_sha256=verified.receipt_sha256,
    ) == verified


def test_objects_directory_fsync_failure_blocks_receipt_publication(
    tmp_path, monkeypatch
):
    connection, index = make_index(
        tmp_path / "source.db", [key(0x01, 1), key(0x02, 2)]
    )
    snapshot(tmp_path / "cold", connection, index)
    connection.close()
    replica_root = tmp_path / "nas"
    replica_root.mkdir()
    original_fsync = replica_module._fsync_directory

    def fail_objects_barrier(path):
        if path.name == "objects":
            raise QueueUnavailable("simulated objects directory fsync failure")
        return original_fsync(path)

    monkeypatch.setattr(replica_module, "_fsync_directory", fail_objects_barrier)
    with pytest.raises(QueueUnavailable, match="objects directory fsync failure"):
        replicate_cold_snapshot(
            tmp_path / "cold",
            replica_root,
            namespace=NAMESPACE,
            binding=BINDING,
            key_epoch=KEY_EPOCH,
            replica_id="4" * 32,
        )

    replica_dir = replica_root / "replicas" / ("4" * 32)
    assert len(list((replica_dir / "objects").glob("*.blob"))) == 3
    assert not (replica_dir / "RECEIPT.json").exists()


def test_restore_destination_race_cannot_replace_existing_directory(
    tmp_path, monkeypatch
):
    connection, index = make_index(
        tmp_path / "source.db", [key(0x01, 1), key(0x02, 2)]
    )
    cold = snapshot(tmp_path / "cold", connection, index)
    connection.close()
    replica_root = tmp_path / "nas"
    replica_root.mkdir()
    verified = replicate_cold_snapshot(
        tmp_path / "cold",
        replica_root,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        replica_id="5" * 32,
    )

    destination = tmp_path / "raced-restore"
    marker = destination / "owned-by-concurrent-creator"
    original_publish = replica_module._rename_noreplace

    def race_destination(stage, target):
        target.mkdir()
        marker.write_text("preserve-existing-owner-data", encoding="utf-8")
        return original_publish(stage, target)

    monkeypatch.setattr(replica_module, "_rename_noreplace", race_destination)
    with pytest.raises(QueueUnavailable, match="destination already exists"):
        restore_cold_replica(
            replica_root,
            verified.replica_id,
            destination,
            expected_manifest_sha256=cold.manifest_digest_sha256,
            expected_receipt_sha256=verified.receipt_sha256,
        )

    assert marker.read_text(encoding="utf-8") == "preserve-existing-owner-data"
    assert not list(tmp_path.glob(".cold-restore-*"))


def test_real_process_termination_preserves_replica_and_never_publishes_partial_restore(
    tmp_path,
):
    connection, index = make_index(
        tmp_path / "source.db", [key(0x01, 1), key(0x02, 2)]
    )
    cold = snapshot(tmp_path / "cold", connection, index)
    connection.close()
    replica_root = tmp_path / "nas"
    replica_root.mkdir()

    previous = replicate_cold_snapshot(
        tmp_path / "cold",
        replica_root,
        namespace=NAMESPACE,
        binding=BINDING,
        key_epoch=KEY_EPOCH,
        replica_id="7" * 32,
    )

    partial_id = "8" * 32
    assert (
        _run_killed_child(
            "replicate-after-first-object",
            tmp_path / "cold",
            replica_root,
            partial_id,
        )
        == 86
    )
    partial_dir = replica_root / "replicas" / partial_id
    assert len(list((partial_dir / "objects").glob("*.blob"))) == 1
    assert not (partial_dir / "RECEIPT.json").exists()
    with pytest.raises(QueueUnavailable):
        verify_cold_replica(replica_root, partial_id)

    receipt_kill_id = "9" * 32
    assert (
        _run_killed_child(
            "replicate-before-receipt",
            tmp_path / "cold",
            replica_root,
            receipt_kill_id,
        )
        == 87
    )
    receipt_kill_dir = replica_root / "replicas" / receipt_kill_id
    assert len(list((receipt_kill_dir / "objects").glob("*.blob"))) == 3
    assert not (receipt_kill_dir / "RECEIPT.json").exists()
    with pytest.raises(QueueUnavailable):
        verify_cold_replica(replica_root, receipt_kill_id)

    destination = tmp_path / "killed-restore"
    assert (
        _run_killed_child(
            "restore-after-first-object",
            replica_root,
            previous.replica_id,
            destination,
            cold.manifest_digest_sha256,
            previous.receipt_sha256,
        )
        == 88
    )

    assert not destination.exists()
    assert len(list(tmp_path.glob(".cold-restore-*"))) == 1
    assert verify_cold_replica(
        replica_root,
        previous.replica_id,
        expected_receipt_sha256=previous.receipt_sha256,
    ) == previous
