"""Offline synthetic recording for the AssistX capacity forecast Rust port."""
import argparse
import hashlib
import importlib.util
import json
import random
from pathlib import Path

PIN = "46d2cd1aae2bf5cfdf23a0584280a8c27e3eb5d2"


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def cases():
    yield "empty", [], [], {}, 2048
    yield "blocked_online", [{"id": "u", "status": "READY"}], [{"online": True, "is_blocked": True, "max_concurrent": 4}], {}, 2048
    yield "maintenance_online", [], [{"online": True, "control_mode": "maintenance", "max_concurrent": 3}], {}, 2048
    yield "duplicate_tps", [], [], {"entries": [{"node_id": "n", "model_id": "m", "loaded": True, "online": True, "tokens_per_second": 20}] * 2}, 2048
    yield "invalid_queue", [{"status": "READY", "payload_json": "{bad"}], [], {}, 2048
    yield "zero_token_target", [], [], {"entries": [{"loaded": True, "online": True, "tokens_per_second": 2.5}]}, 0
    yield "negative_tps", [{"status": "READY"}], [], {"entries": [{"loaded": True, "online": True, "tokens_per_second": -3}]}, 2048
    yield "equal_timestamp", [{"id": "u", "status": "READY"}] + [{"id": x, "status": "RUNNING", "created_at_ts": 5, "queue_class": "batch"} for x in ("a", "b")], [{"online": True}], {}, 2048
    rng = random.Random(20261221)
    for i in range(256):
        tasks = []
        for j in range(rng.randrange(12)):
            payload = {"queue_class": rng.choice(["critical", "interactive", "batch", "unknown"]), "task_family": rng.choice(["coding", "reasoning", "extraction", "summarization", "tool_use", "long_context", "other"])}
            tasks.append({"id": f"task-{j}", "status": rng.choice(["READY", "CLAIMED", "RUNNING", "DONE"]), "payload": payload if j % 2 else canonical(payload), "created_at_ts": rng.randrange(5), "claimed_by": f"node-{j % 3}"})
        nodes = [{"online": rng.choice([True, False]), "service_ok": rng.choice([True, False]), "max_concurrent": rng.randrange(5), "weight": rng.randrange(5)} for _ in range(rng.randrange(6))]
        entries = [{"loaded": rng.choice([True, False]), "online": rng.choice([True, False]), "tokens_per_second": rng.choice([0, 0.125, 3.5, 19.25, 50])} for _ in range(rng.randrange(6))]
        yield f"seeded-{i:03}", tasks, nodes, {"entries": entries}, rng.choice([0, 128, 512, 2048, 8192])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", type=Path, default=Path("src/assistx/capacity_forecast.py"))
    p.add_argument("--output", type=Path, required=True)
    a = p.parse_args()
    b = a.source.read_bytes()
    if hashlib.sha1(f"blob {len(b)}\0".encode() + b).hexdigest() != PIN:
        raise SystemExit("source blob mismatch; review and repin explicitly")
    spec = importlib.util.spec_from_file_location("capacity_oracle", a.source)
    oracle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(oracle)
    count = 0
    with a.output.open("x", encoding="utf-8") as out:
        for name, tasks, nodes, values, target in cases():
            def run():
                return oracle.build_capacity_forecast(tasks, nodes, values, target_tokens=target)
            result = run()
            assert canonical(result) == canonical(run()), name
            assert result["summary"]["available_slots"] >= 0, name
            assert result["admission_policy"]["force_kill"] is False, name
            assert all(x["executable"] is False for x in result["preemption_plan"]), name
            row = {"id": name, "input": {"tasks": tasks, "nodes": nodes, "value_matrix": values, "target_tokens": target}, "expected": result}
            out.write(canonical(row) + "\n")
            count += 1
    print(canonical({"source_git_blob": PIN, "cases": count, "determinism": count, "nonnegative_slots": count, "no_force_kill": count, "nonexecuting_preemption": count, "fixture_sha256": hashlib.sha256(a.output.read_bytes()).hexdigest()}))


if __name__ == "__main__":
    main()
