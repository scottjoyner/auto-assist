from concurrent.futures import ThreadPoolExecutor
import threading
from uuid import uuid4

import pytest

from assistx.location_device_registry import LocationDeviceRegistry
from assistx import location_device_registry as module

OWNER = "operator@example.test"


def allowed(registry, grant, *, owner=OWNER, now=1000, key=None):
    return registry.authorize(owner, grant.handle, clock_ms=lambda: now,
                              check=lambda value: value == (grant.key if key is None else key))


def test_owner_binding_rotation_revision_revocation_and_restart(tmp_path):
    path = tmp_path / "devices.sqlite"
    registry = LocationDeviceRegistry.provision(path)
    grant = registry.enroll(OWNER, now_ms=1000, expires_ms=2000)
    assert grant.key.hex() not in repr(grant)
    assert len(grant.key) == 32
    reopened = LocationDeviceRegistry(path, registry.expected_id)
    assert allowed(reopened, grant)
    assert not allowed(reopened, grant, owner="other@example.test")
    assert not allowed(reopened, grant, now=2000)
    replacement = reopened.rotate(OWNER, grant.handle, expected_revision=grant.revision,
                                  now_ms=1100, expires_ms=3000)
    assert replacement.handle == grant.handle
    assert replacement.key != grant.key
    assert not allowed(reopened, grant)
    assert allowed(reopened, replacement, now=1100)
    with pytest.raises(ValueError):
        reopened.revoke(OWNER, grant.handle, expected_revision=grant.revision)
    reopened.revoke(OWNER, replacement.handle, expected_revision=replacement.revision)
    assert not allowed(registry, replacement, now=1100)
    with pytest.raises(ValueError):
        reopened.rotate(OWNER, replacement.handle, expected_revision=replacement.revision,
                        now_ms=1100, expires_ms=3000)


def test_identity_missing_corrupt_and_permissions_fail_closed(tmp_path):
    path = tmp_path / "devices.sqlite"
    registry = LocationDeviceRegistry.provision(path)
    grant = registry.enroll(OWNER, now_ms=1000, expires_ms=2000)
    assert not allowed(LocationDeviceRegistry(path, uuid4()), grant)
    assert not allowed(LocationDeviceRegistry(tmp_path / "missing.sqlite", uuid4()), grant)
    path.chmod(0o644)
    assert not allowed(registry, grant)
    path.chmod(0o600)
    path.write_bytes(b"corrupt")
    assert not allowed(registry, grant)
    assert path.read_bytes() == b"corrupt"


def test_revocation_serializes_with_authorization_and_denies_later_requests(tmp_path):
    registry = LocationDeviceRegistry.provision(tmp_path / "devices.sqlite")
    grant = registry.enroll(OWNER, now_ms=1000, expires_ms=2000)
    entered, release = threading.Event(), threading.Event()
    def check(key):
        entered.set()
        assert release.wait(2)
        return key == grant.key
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(registry.authorize, OWNER, grant.handle, clock_ms=lambda:1000, check=check)
        try:
            assert entered.wait(2)
            # Another writer must not revoke while credential check is active.
            import sqlite3
            with pytest.raises(sqlite3.OperationalError):
                registry.revoke(OWNER, grant.handle, expected_revision=grant.revision)
        finally:
            release.set()
        assert future.result(timeout=2)
    registry.revoke(OWNER, grant.handle, expected_revision=grant.revision)
    assert not allowed(registry, grant)


def test_capacity_includes_revoked_tombstones_and_lifetime_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "MAX_DEVICES", 1)
    registry = LocationDeviceRegistry.provision(tmp_path / "devices.sqlite")
    with pytest.raises(ValueError):
        registry.enroll(OWNER, now_ms=1000, expires_ms=1000+module.MAX_LIFETIME_MS+1)
    grant = registry.enroll(OWNER, now_ms=1000, expires_ms=2000)
    registry.revoke(OWNER, grant.handle, expected_revision=grant.revision)
    with pytest.raises(ValueError):
        registry.enroll(OWNER, now_ms=1000, expires_ms=2000)
