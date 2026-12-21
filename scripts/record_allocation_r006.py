#!/usr/bin/env python3
"""Record pinned AssistX allocation behavior for the R006 Rust port."""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import types
from pathlib import Path

ALLOC_BLOB = "8c3113c44f65349b333767c195bf517c04d072bd"
CACHE_BLOB = "232b7e2b76243169cf174db1d70c562eb2cd7f90"
SOURCE_COMMIT = "8db21b197c0f1da20953fa11d008d97068865aee"
FUTURE = 9_999_999_999_999
PREFIX = "prefix-" + "a" * 64
FINGERPRINT = "b" * 64


def blob_sha(path: Path) -> str:
    raw = path.read_bytes()
    return hashlib.sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest()


def task(task_id="t1", *, status="READY", priority="MEDIUM", kind="coding",
         queue="interactive", payload=None, required=None):
    value = {"id": task_id, "title": "synthetic allocation input", "status": status,
             "priority": priority, "kind": kind}
    if payload is not None:
        value["payload"] = payload
    if required is not None:
        value["required_capabilities"] = required
    if queue is not None:
        value.setdefault("payload", {})["queue_class"] = queue
    return value


def node(name="n1", *, models=None, online=True, service_ok=False, blocked=False,
         mode="normal", caps=("llm",), capacity=2, inflight=0, transfer=100):
    return {"hostname": name, "online": online, "service_ok": service_ok,
            "is_blocked": blocked, "control_mode": mode,
            "capabilities": list(caps), "loaded_models": ["m1"] if models is None else models,
            "max_concurrent": capacity, "inflight_tasks": inflight,
            "cache_transfer_mib_per_second": transfer}


def metric(host, model="m1", *, quality=.8, confidence=.8, tps=50, prefill=None):
    row = {"node_id": host, "model_id": model, "quality_score": quality,
           "confidence": confidence, "tokens_per_second": tps}
    if prefill is not None:
        row["prefill_tokens_per_second"] = prefill
    return row


def cache_request(*, prefix=PREFIX, fingerprint=FINGERPRINT,
                  privacy="project", scope="auto-assist", affinity=None,
                  query_hash=None):
    result = {"prefix_id": prefix, "compatibility_fingerprint": fingerprint,
              "privacy_scope": privacy, "scope_id": scope}
    if affinity is not None:
        result["affinity_node_id"] = affinity
    if query_hash is not None:
        result["query_hash"] = query_hash
    return result


def cache_manifest(*, cache_id="cache-1", host="n1", model="m1", status="READY",
                   expires=FUTURE, portable=False, tier="gpu", distributed=False,
                   prefix=PREFIX, fingerprint=FINGERPRINT, privacy="project",
                   scope="auto-assist", tokens=20_000, size=100):
    return {"cache_id": cache_id, "prefix_id": prefix,
            "compatibility_fingerprint": fingerprint, "privacy_scope": privacy,
            "scope_id": scope, "node_id": host, "model_id": model,
            "status": status, "expires_at_ts": expires, "token_count": tokens,
            "bytes": size, "portable": portable, "storage_tier": tier,
            "capabilities": {"distributed_restore": distributed}}


def packet(packet_id="packet-1", *, prefix=PREFIX, query_hash="", privacy="project",
           scope="auto-assist", status="READY", expires=FUTURE, model="m1", tokens=40_000):
    return {"id": packet_id, "prefix_id": prefix, "query_hash": query_hash,
            "privacy_scope": privacy, "scope_id": scope, "status": status,
            "expires_at_ts": expires, "model_id": model, "token_count": tokens}


def fixed_cases():
    yield "empty", {"tasks": [], "nodes": [], "value_matrix": {}}
    yield "not_ready_only", {"tasks": [task(status="PENDING")], "nodes": [node()], "value_matrix": {}}
    yield "offline_node", {"tasks": [task()], "nodes": [node(online=False)], "value_matrix": {}}
    yield "service_ok_node", {"tasks": [task()], "nodes": [node(online=False, service_ok=True)], "value_matrix": {}}
    yield "operator_blocked", {"tasks": [task()], "nodes": [node(blocked=True)], "value_matrix": {}}
    yield "maintenance_and_quarantine", {"tasks": [task()], "nodes": [node("m", mode="maintenance"), node("q", mode="quarantined")], "value_matrix": {}}
    yield "capability_mismatch", {"tasks": [task(required=["gpu", "nvme"])], "nodes": [node(caps=["cpu"])], "value_matrix": {}}
    yield "implicit_llm_capability", {"tasks": [task(required=["llm"])], "nodes": [node(caps=["cpu"])], "value_matrix": {}}
    yield "empty_loaded_models", {"tasks": [task()], "nodes": [node(models=[])], "value_matrix": {"entries": [metric("n1", quality=.9)]}}
    yield "priority_and_load", {"tasks": [task(priority="CRITICAL", queue="batch")], "nodes": [node(inflight=9, capacity=2)], "value_matrix": {"entries": [metric("n1")]}}
    yield "metric_defaults", {"tasks": [task(priority="unknown")], "nodes": [node()], "value_matrix": {"entries": [{"node_id": "n1", "model_id": "m1"}]}}
    yield "metric_bounds", {"tasks": [task(priority="LOW")], "nodes": [node()], "value_matrix": {"entries": [metric("n1", quality=0, confidence=0, tps=1000)]}}
    yield "reliability_with_contract", {"tasks": [task(payload={"execution_contract": {"kind": "bounded"}})], "nodes": [node(models=["m1", "m2"])], "value_matrix": {"entries": [metric("n1", "m1"), metric("n1", "m2")]}, "skill_profiles": [{"model_id": "m1", "task_family": "coding", "attempts": 8, "verified_successes": 8}]}
    yield "reliability_without_contract", {"tasks": [task()], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}, "skill_profiles": [{"model_id": "m1", "task_family": "coding", "attempts": 8, "verified_successes": 0}]}
    yield "cache_local_hit", {"tasks": [task(payload={"kv_cache": cache_request()})], "nodes": [node("cached"), node("uncached")], "value_matrix": {"entries": [metric("cached"), metric("uncached")]}, "cache_manifests": [cache_manifest(host="cached")]}
    yield "cache_restoring_local", {"tasks": [task(payload={"kv_cache": cache_request()})], "nodes": [node("cached")], "value_matrix": {"entries": [metric("cached")]}, "cache_manifests": [cache_manifest(host="cached", status="RESTORING")]}
    yield "cache_remote_distributed_restore", {"tasks": [task(payload={"kv_cache": cache_request()})], "nodes": [node("target")], "value_matrix": {"entries": [metric("target")]}, "cache_manifests": [cache_manifest(host="remote", portable=True, tier="distributed", distributed=True)]}
    yield "cache_remote_nonportable_miss", {"tasks": [task(payload={"kv_cache": cache_request()})], "nodes": [node("target")], "value_matrix": {"entries": [metric("target")]}, "cache_manifests": [cache_manifest(host="remote", portable=False, tier="distributed", distributed=True)]}
    yield "cache_fingerprint_mismatch", {"tasks": [task(payload={"kv_cache": cache_request()})], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}, "cache_manifests": [cache_manifest(fingerprint="c" * 64)]}
    yield "cache_privacy_mismatch", {"tasks": [task(payload={"kv_cache": cache_request(privacy="private")})], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}, "cache_manifests": [cache_manifest(privacy="project")]}
    yield "cache_scope_mismatch", {"tasks": [task(payload={"kv_cache": cache_request(scope="private-project")})], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}, "cache_manifests": [cache_manifest(scope="another-project")]}
    yield "cache_expired", {"tasks": [task(payload={"kv_cache": cache_request()})], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}, "cache_manifests": [cache_manifest(expires=0)]}
    yield "context_packet_prefix", {"tasks": [task(payload={"kv_cache": cache_request()})], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}, "context_packets": [packet()]}
    yield "context_packet_query_hash", {"tasks": [task(payload={"kv_cache": cache_request(prefix="", fingerprint="", query_hash="q-1")})], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}, "context_packets": [packet(prefix="", query_hash="q-1")]}
    yield "context_packet_expired", {"tasks": [task(payload={"kv_cache": cache_request()})], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}, "context_packets": [packet(expires=0)]}
    yield "context_packet_wrong_scope", {"tasks": [task(payload={"kv_cache": cache_request()})], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}, "context_packets": [packet(privacy="private")]}
    yield "session_affinity_same_node", {"tasks": [task(payload={"kv_cache": cache_request(affinity="n1")})], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}}
    yield "session_affinity_other_node", {"tasks": [task(payload={"kv_cache": cache_request(affinity="n2")})], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}}
    yield "opportunity_cost_four_nodes", {"tasks": [task()], "nodes": [node("a"), node("b"), node("c"), node("d"), node("e")], "value_matrix": {"entries": [metric("a", quality=.95), metric("b", quality=.9), metric("c", quality=.8), metric("d", quality=.7), metric("e", quality=.6)]}}
    yield "candidate_tie_stable_order", {"tasks": [task()], "nodes": [node("first"), node("second")], "value_matrix": {"entries": [metric("first"), metric("second")]}}
    yield "rejected_reason_order", {"tasks": [task(required=["gpu"])], "nodes": [node("blocked", blocked=True), node("offline", online=False), node("maint", mode="maintenance"), node("cpu", caps=["cpu"])], "value_matrix": {}}
    yield "node_id_fallback", {"tasks": [task()], "nodes": [{"id": "fallback-id", "online": True, "loaded_models": ["m1"]}], "value_matrix": {"entries": [metric("fallback-id")]}}
    yield "multiple_ready_tasks", {"tasks": [task("a", priority="HIGH"), task("b", priority="LOW", queue="batch"), task("c", status="PENDING")], "nodes": [node("n1"), node("n2")], "value_matrix": {"entries": [metric("n1"), metric("n2")]}}
    yield "first_duplicate_metric_wins", {"tasks": [task()], "nodes": [node()], "value_matrix": {"entries": [metric("n1", quality=.95), metric("n1", quality=.1)]}}
    yield "invalid_payload_json_fallback", {"tasks": [{"id": "bad", "status": "READY", "payload": "{bad-json"}], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}}
    yield "payload_json_string", {"tasks": [{"id": "json", "status": "READY", "payload_json": json.dumps({"queue_class": "batch", "execution_contract": {"kind": "code"}})}], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}}
    yield "profile_family_match", {"tasks": [task(kind="reasoning", payload={"execution_contract": {"type": "reasoning"}})], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}, "skill_profiles": [{"model_id": "m1", "task_family": "reasoning", "attempts": 9, "verified_successes": 7}]}
    yield "cache_then_context_not_used", {"tasks": [task(payload={"kv_cache": cache_request()})], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}, "cache_manifests": [cache_manifest(host="n1")], "context_packets": [packet()]}
    yield "context_packet_tie_first", {"tasks": [task(payload={"kv_cache": cache_request()})], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}, "context_packets": [packet(packet_id="first", tokens=500), packet(packet_id="second", tokens=500)]}
    yield "queue_class_unknown", {"tasks": [task(payload={"queue_class": "urgent-custom"})], "nodes": [node()], "value_matrix": {"entries": [metric("n1")]}}
    yield "no_eligible_node", {"tasks": [task()], "nodes": [node(online=False), node("blocked", blocked=True)], "value_matrix": {}}


def random_cases():
    rng = random.Random(20261221)
    models = ["m1", "m2", "m3"]
    hosts = ["x1", "xwing", "optiplex", "deathstar", "beelink"]
    caps = ["llm", "gpu", "cpu", "nvme", "audio"]
    priorities = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "unknown"]
    families = ["coding", "reasoning", "extraction", "summarization", "tool_use", "long_context", "other"]
    queues = ["critical", "interactive", "batch", "unknown"]
    for index in range(224):
        node_rows = []
        value_rows = []
        for host in rng.sample(hosts, rng.randrange(1, len(hosts) + 1)):
            loaded = rng.sample(models, rng.randrange(0, len(models) + 1))
            node_rows.append(node(host, models=loaded, online=rng.choice([True, True, False]),
                                  service_ok=rng.choice([True, False]), blocked=rng.choice([False, False, True]),
                                  mode=rng.choice(["normal", "normal", "maintenance", "quarantined"]),
                                  caps=rng.sample(caps, rng.randrange(1, len(caps) + 1)),
                                  capacity=rng.randrange(1, 5), inflight=rng.randrange(0, 7),
                                  transfer=rng.choice([25, 50, 100, 250])))
            for model in loaded or [None]:
                value_rows.append(metric(host, model or "m1", quality=rng.choice([0, .2, .5, .75, .95]),
                                         confidence=rng.choice([0, .25, .5, .9]),
                                         tps=rng.choice([0, 1, 10, 50, 100]),
                                         prefill=rng.choice([0, 10, 25, 75])))
        tasks = []
        for task_index in range(rng.randrange(0, 5)):
            queue = rng.choice(queues)
            payload = {"queue_class": queue}
            if rng.random() < .45:
                payload["execution_contract"] = {"kind": "synthetic"}
            if rng.random() < .50:
                request = cache_request(
                    privacy=rng.choice(["private", "project", "fleet"]),
                    scope=rng.choice(["auto-assist", "project-1"]),
                    affinity=rng.choice(hosts) if rng.random() < .5 else None,
                )
                payload["kv_cache"] = request
            if rng.random() < .15:
                payload = json.dumps(payload, sort_keys=True)
            tasks.append({"id": f"r{index}-t{task_index}", "status": rng.choice(["READY", "READY", "PENDING"]),
                          "priority": rng.choice(priorities), "kind": rng.choice(families),
                          "payload": payload, "required_capabilities": rng.sample(caps, rng.randrange(0, 3))})
        skills = []
        for _ in range(rng.randrange(0, 5)):
            skills.append({"model_id": rng.choice(models), "task_family": rng.choice(families),
                           "attempts": rng.randrange(0, 20), "verified_successes": rng.randrange(0, 20)})
        caches = []
        for _ in range(rng.randrange(0, 5)):
            host = rng.choice(hosts)
            model = rng.choice(models)
            distributed = rng.choice([True, False])
            caches.append(cache_manifest(
                cache_id=f"r{index}-c{_}", host=host, model=model,
                status=rng.choice(["READY", "RESTORING", "EXPIRED"]),
                expires=rng.choice([FUTURE, FUTURE, 0]),
                portable=distributed, tier="distributed" if distributed else "gpu",
                distributed=distributed,
                privacy=rng.choice(["private", "project", "fleet"]),
                scope=rng.choice(["auto-assist", "project-1"]),
                tokens=rng.randrange(100, 50_000), size=rng.randrange(1, 2_000_000)))
        packets = []
        for _ in range(rng.randrange(0, 5)):
            packets.append(packet(packet_id=f"r{index}-p{_}", prefix=rng.choice([PREFIX, "", "prefix-other"]),
                                  query_hash=rng.choice(["", "q-1", "q-2"]),
                                  privacy=rng.choice(["private", "project", "fleet"]),
                                  scope=rng.choice(["auto-assist", "project-1"]),
                                  status=rng.choice(["READY", "ACTIVE", "EXPIRED"]),
                                  expires=rng.choice([FUTURE, FUTURE, 0]),
                                  model=rng.choice(["", *models]), tokens=rng.randrange(0, 100_000)))
        yield f"seeded-{index:03}", {
            "tasks": tasks, "nodes": node_rows, "value_matrix": {"entries": value_rows},
            "skill_profiles": skills, "cache_manifests": caches, "context_packets": packets,
        }


def cases():
    yield from fixed_cases()
    yield from random_cases()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    allocation = args.repo_root / "src/assistx/allocation_engine.py"
    cache = args.repo_root / "src/assistx/kv_cache.py"
    hashes = {"allocation_engine.py": blob_sha(allocation), "kv_cache.py": blob_sha(cache)}
    if hashes["allocation_engine.py"] != ALLOC_BLOB or hashes["kv_cache.py"] != CACHE_BLOB:
        raise SystemExit(f"source pin mismatch: {hashes}")
    source_root = args.repo_root / "src"
    sys.path.insert(0, str(source_root))
    # Bypass assistx/__init__.py: it imports optional service dependencies
    # that are irrelevant to this pure, stdlib-only allocation function.
    package = types.ModuleType("assistx")
    package.__path__ = [str(source_root / "assistx")]
    sys.modules["assistx"] = package
    from assistx.allocation_engine import build_allocation_plan

    count = 0
    with args.output.open("x", encoding="utf-8") as out:
        for case_id, value in cases():
            expected = build_allocation_plan(
                value["tasks"], value["nodes"], value["value_matrix"],
                value.get("skill_profiles", ()), value.get("cache_manifests", ()),
                value.get("context_packets", ()),
            )
            if any(row["executable"] is not False for row in expected["recommendations"]):
                raise SystemExit(f"unsafe recommendation in {case_id}")
            row = {"id": case_id, "input": value, "expected": expected}
            out.write(json.dumps(row, sort_keys=True, separators=(",", ":"),
                                 ensure_ascii=False, allow_nan=False) + "\n")
            count += 1
    raw = args.output.read_bytes()
    print(json.dumps({"source_commit": SOURCE_COMMIT, "source_blobs": hashes,
                      "cases": count, "fixture_sha256": hashlib.sha256(raw).hexdigest(),
                      "bytes": len(raw), "advisory_only": count}, sort_keys=True))


if __name__ == "__main__":
    main()