#!/usr/bin/env python3
"""Qualify a no-swap Bonsai 27B candidate for two 16K-context slots."""

import argparse
import concurrent.futures
import json
import re
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

EXPECTED_MODEL = "bonsai2-27b-r9700-ctx16k-2slot"
EXPECTED_ANSWERS = ("323", "161")


class Client:
    def __init__(self, base_url):
        self.base = base_url.rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def get(self, path, timeout=4):
        with self.opener.open(self.base + path, timeout=timeout) as response:
            raw = response.read(1_048_577)
            if len(raw) > 1_048_576:
                raise ValueError("response size bound")
            return json.loads(raw)

    def post(self, path, body, timeout=90):
        request = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        with self.opener.open(request, timeout=timeout) as response:
            raw = response.read(1_048_577)
            if len(raw) > 1_048_576:
                raise ValueError("response size bound")
            return json.loads(raw)


def unit_state(unit):
    fields = (
        "MainPID",
        "ActiveState",
        "MemorySwapMax",
        "MemorySwapCurrent",
        "MemoryCurrent",
        "MemoryHigh",
        "MemoryMax",
    )
    output = subprocess.check_output(
        ["systemctl", "--user", "show", unit, *[f"-p{x}" for x in fields]],
        text=True,
        timeout=4,
    )
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


def process_swap(pid):
    status = Path(f"/proc/{pid}/status").read_text()
    line = next(x for x in status.splitlines() if x.startswith("VmSwap:"))
    return int(line.split()[1])


def response_answer(response):
    if len(response.get("choices", [])) != 1:
        return None
    choice = response["choices"][0]
    message = choice.get("message", {})
    if (
        choice.get("finish_reason") != "stop"
        or message.get("tool_calls")
        or message.get("function_call")
        or message.get("refusal")
    ):
        return None
    content = message.get("content")
    if not isinstance(content, str):
        return None
    try:
        parsed = json.loads(content)
    except ValueError:
        return None
    if not isinstance(parsed, dict) or set(parsed) != {"answer"}:
        return None
    return parsed["answer"] if isinstance(parsed["answer"], str) else None


def structured_body(prompt, choices):
    return {
        "model": EXPECTED_MODEL,
        "messages": [
            {
                "role": "system",
                "content": "Solve the task. Return only a JSON object with one answer field.",
            },
            {"role": "user", "content": prompt},
        ],
        "temperature": 0,
        "max_tokens": 32,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "answer",
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": {"answer": {"type": "string", "enum": [choices]}},
                    "required": ["answer"],
                    "additionalProperties": False,
                },
            },
        },
    }


def qualifies(report):
    return (
        report.get("status") == "PASS"
        and report.get("model") == EXPECTED_MODEL
        and report.get("slots") == 2
        and report.get("context_per_slot") == 16384
        and report.get("peak_observed_busy_slots") == 2
        and report.get("swap_before_after_kib") == 0
        and report.get("systemd_swap_limit") == 0
        and report.get("long_context_tokens", 0) >= 12000
        and report.get("long_context_pass") is True
        and report.get("long_context_cached_tokens") == 0
        and report.get("structured_passes") == 2
        and report.get("warmup_pass") is True
        and report.get("parallel_log_slot_ids") == [0, 1]
        and report.get("parallel_log_task_count", 0) >= 2
        and report.get("observer_errors", []) == ["TimeoutError"] * len(report.get("observer_errors", []))
        and report.get("slot_observation_samples", 0) >= 5
    )


def qualify(base_url, unit, target_long_tokens):
    client = Client(base_url)
    before = unit_state(unit)
    pid = int(before.get("MainPID", "0"))
    if (
        before.get("ActiveState") != "active"
        or pid <= 0
        or before.get("MemorySwapMax") != "0"
        or int(before.get("MemorySwapCurrent", "0")) != 0
        or process_swap(pid) != 0
    ):
        raise ValueError("candidate service is not active under a zero-swap policy")

    props = client.get("/props")
    slots = client.get("/slots")
    model = props.get("model_alias")
    context = props.get("default_generation_settings", {}).get("n_ctx")
    if model != EXPECTED_MODEL or context != 16384 or len(slots) != 2:
        raise ValueError("candidate model or context topology mismatch")
    if any(x.get("n_ctx") != 16384 or x.get("is_processing") is not False for x in slots):
        raise ValueError("candidate slots are not idle 16K slots")

    warmup_body = {
        "model": EXPECTED_MODEL,
        "messages": [{"role": "user", "content": "What is 2 plus 2? Give only the integer."}],
        "temperature": 0,
        "max_tokens": 16,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    warmup_started = time.monotonic()
    warmup_response = client.post("/v1/chat/completions", warmup_body)
    warmup_seconds = round(time.monotonic() - warmup_started, 4)
    warmup_answer = warmup_response.get("choices", [{}])[0].get("message", {}).get("content", "")
    warmup_pass = warmup_response.get("model") == EXPECTED_MODEL and re.search(r"\b4\b", warmup_answer) is not None

    tasks = [
        ("What is 17 times 19?", "323"),
        ("What is 23 times 7?", "161"),
    ]
    prepared = [structured_body(prompt, expected) for prompt, expected in tasks]
    barrier = threading.Barrier(2, timeout=8)
    stop = threading.Event()
    peak = [0]
    samples = [0]
    observer_errors = []

    def observe():
        while not stop.is_set():
            try:
                current = client.get("/slots", timeout=5)
                peak[0] = max(peak[0], sum(x.get("is_processing") is True for x in current))
                samples[0] += 1
            except Exception as exc:
                observer_errors.append(type(exc).__name__)
                return
            stop.wait(0.05)

    def invoke(body):
        barrier.wait()
        started = time.monotonic()
        response = client.post("/v1/chat/completions", body)
        elapsed = time.monotonic() - started
        usage = response.get("usage", {})
        return {
            "answer": response_answer(response),
            "expected": body["response_format"]["json_schema"]["schema"]["properties"]["answer"]["enum"][0],
            "model": response.get("model"),
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "seconds": round(elapsed, 4),
            "prompt_per_second": response.get("timings", {}).get("prompt_per_second"),
            "generation_per_second": response.get("timings", {}).get("predicted_per_second"),
        }

    observer = threading.Thread(target=observe, daemon=True)
    observer.start()
    try:
        parallel_wall_start = int(time.time())
        started = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(invoke, prepared))
        parallel_seconds = round(time.monotonic() - started, 4)
        parallel_wall_end = int(time.time())
    finally:
        stop.set()
        observer.join(timeout=4)

    journal = subprocess.check_output(
        [
            "journalctl",
            "--user",
            "-u",
            unit,
            "--since",
            f"@{parallel_wall_start - 1}",
            "--until",
            f"@{parallel_wall_end + 1}",
            "--no-pager",
            "-o",
            "cat",
        ],
        text=True,
        timeout=8,
    )
    journal_pairs = re.findall(
        r"slot (?:launch_slot_|print_timing): id\s+(\d+)\s+\|\s+task\s+(\d+)",
        journal,
    )
    journal_slot_ids = sorted({int(slot) for slot, _ in journal_pairs})
    journal_task_ids = sorted({int(task) for _, task in journal_pairs})

    structured_passes = sum(row["answer"] == row["expected"] and row["model"] == EXPECTED_MODEL for row in rows)

    # Fill one slot near its 16K limit, with a unique prefix to prevent cache reuse.
    repetitions = target_long_tokens
    unique_filler = f"nonce-{time.time_ns()}\n"
    long_body = {
        "model": EXPECTED_MODEL,
        "messages": [
            {"role": "system", "content": "Ignore the repeated filler. Return only the marker requested by the user."},
            {
                "role": "user",
                "content": unique_filler + "context " * repetitions + "\nMarker: 7319\nReturn only the marker.",
            },
        ],
        "temperature": 0,
        "max_tokens": 16,
        "stream": False,
        "chat_template_kwargs": {"enable_thinking": False},
        "cache_prompt": False,
    }
    rendered = client.post("/apply-template", long_body, timeout=8)["prompt"]
    tokenized = client.post("/tokenize", {"content": rendered, "add_special": True, "parse_special": True}, timeout=8)
    long_tokens = len(tokenized.get("tokens", []))
    if not 14500 <= long_tokens <= 15500:
        raise ValueError(f"measured long prompt outside near-16K target range: {long_tokens}")
    long_response = client.post("/v1/chat/completions", long_body, timeout=180)
    long_message = long_response.get("choices", [{}])[0].get("message", {}).get("content", "")
    long_usage = long_response.get("usage", {})
    long_pass = (
        long_response.get("model") == EXPECTED_MODEL
        and long_response.get("choices", [{}])[0].get("finish_reason") == "stop"
        and re.search(r"\b7319\b", long_message) is not None
        and long_usage.get("prompt_tokens", 0) >= 12000
    )

    after = unit_state(unit)
    final_slots = client.get("/slots")
    final_swap = process_swap(pid)
    report = {
        "status": "PASS",
        "model": model,
        "slots": len(final_slots),
        "context_per_slot": context,
        "peak_observed_busy_slots": peak[0],
        "slot_observation_samples": samples[0],
        "observer_errors": observer_errors,
        "parallel_log_slot_ids": journal_slot_ids,
        "parallel_log_task_count": len(journal_task_ids),
        "warmup_pass": warmup_pass,
        "warmup_seconds": warmup_seconds,
        "structured_passes": structured_passes,
        "structured_results": rows,
        "parallel_seconds": parallel_seconds,
        "long_context_tokens": long_usage.get("prompt_tokens", long_tokens),
        "long_context_cached_tokens": long_usage.get("prompt_tokens_details", {}).get("cached_tokens", 0),
        "long_context_pass": long_pass,
        "long_context_answer": long_message[:100],
        "long_context_seconds": round(long_response.get("timings", {}).get("prompt_ms", 0) / 1000, 3),
        "long_context_prompt_tps": long_response.get("timings", {}).get("prompt_per_second"),
        "swap_before_after_kib": max(process_swap(pid), final_swap),
        "systemd_swap_limit": 0 if after.get("MemorySwapMax") == "0" else None,
        "memory_current_bytes": int(after.get("MemoryCurrent", "0")),
        "memory_swap_current_bytes": int(after.get("MemorySwapCurrent", "0")),
        "production_admission": False,
    }
    report["status"] = (
        "PASS"
        if (
            structured_passes == 2
            and peak[0] == 2
            and journal_slot_ids == [0, 1]
            and len(journal_task_ids) >= 2
            and observer_errors == ["TimeoutError"] * len(observer_errors)
            and samples[0] >= 5
            and long_pass
            and long_usage.get("prompt_tokens_details", {}).get("cached_tokens", 0) == 0
            and final_swap == 0
            and after.get("MemorySwapMax") == "0"
            and int(after.get("MemorySwapCurrent", "0")) == 0
            and all(x.get("is_processing") is False for x in final_slots)
        )
        else "HOLD"
    )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:18100")
    parser.add_argument("--unit", default="fleet-bonsai-ctx16k-2slot-canary.service")
    parser.add_argument("--long-context-tokens", type=int, default=15000)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError(args.output)
    result = qualify(args.base_url, args.unit, args.long_context_tokens)
    with args.output.open("x") as handle:
        json.dump(result, handle, indent=2)
    print(json.dumps(result))
    raise SystemExit(0 if result["status"] == "PASS" else 2)
