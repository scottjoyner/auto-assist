"""Unit and explicitly isolated real Redis/RQ checks; never target fleet queues."""

import os
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from assistx.rq_publication import (
    PublicationResult,
    marker_key,
    publication_job_id,
    publish_reserved_job,
)


@pytest.mark.parametrize(
    "task,generation",
    [("", 1), (" x", 1), ("x", 0), ("x", True), ("x", 2**63), ("x" * 513, 1)],
)
def test_invalid_identity(task, generation):
    with pytest.raises(ValueError):
        publication_job_id(task, generation)


def test_identity_is_stable_and_generation_scoped():
    assert publication_job_id("x", 1) == publication_job_id("x", 1)
    assert publication_job_id("x", 1) != publication_job_id("x", 2)
    assert publication_job_id("x", 1) != publication_job_id("y", 1)


@pytest.mark.parametrize(
    "status,recorded",
    [
        ("PUBLISHED", True),
        ("REPLAY", True),
        ("HOLD_PREPARED", False),
        ("HOLD_UNCERTAIN", False),
        ("CONFLICT", False),
    ],
)
def test_marker_is_not_general_admission(status, recorded):
    assert PublicationResult("job", "digest", status).publication_recorded is recorded


@pytest.fixture
def isolated_queue():
    if os.getenv("ASSISTX_PUBLICATION_FIXTURE") != "1":
        pytest.skip("requires private disposable Redis fixture")
    redis = pytest.importorskip("redis")
    rq = pytest.importorskip("rq")
    # Fixed private fixture hostname; no environment-provided endpoint.
    client = redis.Redis(host="redis-fixture", port=6379, socket_timeout=2)
    client.ping()
    queue = rq.Queue("fixture-" + uuid.uuid4().hex, connection=client)
    return queue


def publish(queue, task, values=(1, 2, 3)):
    return publish_reserved_job(
        queue, task_id=task, generation=1, function="builtins.sum", args=(list(values),)
    )


def test_real_serialization_and_replay(isolated_queue):
    q = isolated_queue
    task = uuid.uuid4().hex
    p = publish(q, task)
    assert p.disposition == "PUBLISHED"
    assert publish(q, task).disposition == "REPLAY"
    assert q.job_ids == [p.job_id]
    assert q.fetch_job(p.job_id).args == ([1, 2, 3],)
    assert publish(q, task, (9,)).disposition == "CONFLICT"
    assert q.connection.lpop(q.key).decode() == p.job_id
    assert publish(q, task).disposition == "REPLAY"
    assert q.count == 0


def test_real_concurrent_publication(isolated_queue):
    q = isolated_queue
    task = uuid.uuid4().hex
    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(lambda _: publish(q, task), range(12)))
    statuses = [r.disposition for r in results]
    assert statuses.count("PUBLISHED") == 1
    assert statuses.count("REPLAY") == 11
    assert q.count == 1


def test_real_prepared_marker_holds(isolated_queue):
    q = isolated_queue
    task = uuid.uuid4().hex
    p = publish(q, task)
    q.connection.set(marker_key(p.job_id), "PREPARED:" + p.digest)
    assert publish(q, task).disposition == "HOLD_PREPARED"
    assert q.count == 1


def test_real_orphan_entry_holds(isolated_queue):
    q = isolated_queue
    task = uuid.uuid4().hex
    key = publication_job_id(task, 1)
    q.connection.rpush(q.key, key)
    assert publish(q, task).disposition == "HOLD_ORPHAN_ENTRY"
    assert q.count == 1
    assert not q.connection.exists(marker_key(key))


def test_real_missing_job_holds(isolated_queue):
    q = isolated_queue
    task = uuid.uuid4().hex
    p = publish(q, task)
    q.connection.delete(q.fetch_job(p.job_id).key)
    assert publish(q, task).disposition == "HOLD_MISSING_JOB"


def test_real_wrong_type_before_writes(isolated_queue):
    q = isolated_queue
    task = uuid.uuid4().hex
    q.connection.set(q.key, "wrong type")
    p = publish(q, task)
    assert p.disposition == "WRONG_TYPE"
    assert not q.connection.exists(marker_key(p.job_id))


def test_real_runtime_error_after_append_holds(isolated_queue, monkeypatch):
    from assistx import rq_publication

    q = isolated_queue
    task = uuid.uuid4().hex
    original = rq_publication.PUBLICATION_SCRIPT
    # Inject a deterministic runtime error after RPUSH but before final marker.
    needle = "redis.call('SET',KEYS[1],published)"
    assert original.count(needle) == 1
    broken = original.replace(needle, "redis.call('INCR',KEYS[3])\n" + needle)
    monkeypatch.setattr(rq_publication, "PUBLICATION_SCRIPT", broken)
    first = publish(q, task)
    assert first.disposition == "HOLD_UNCERTAIN"
    assert q.job_ids == [first.job_id]
    assert (
        q.connection.get(marker_key(first.job_id)).decode()
        == "PREPARED:" + first.digest
    )
    monkeypatch.setattr(rq_publication, "PUBLICATION_SCRIPT", original)
    assert publish(q, task).disposition == "HOLD_PREPARED"
    assert q.job_ids == [first.job_id]


def test_real_orphan_job_holds(isolated_queue):
    q = isolated_queue
    task = uuid.uuid4().hex
    key = publication_job_id(task, 1)
    q.create_job("builtins.sum", args=([1, 2, 3],), job_id=key).save()
    assert publish(q, task).disposition == "HOLD_ORPHAN_JOB"
    assert q.count == 0
    assert not q.connection.exists(marker_key(key))


def test_real_queue_depth_guard(isolated_queue):
    q = isolated_queue
    task = uuid.uuid4().hex
    q.connection.rpush(q.key, *["synthetic-other"] * 10001)
    p = publish(q, task)
    assert p.disposition == "HOLD_QUEUE_DEPTH"
    assert q.count == 10001
    assert not q.connection.exists(marker_key(p.job_id))
