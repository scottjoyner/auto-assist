"""Deterministic verification for a deliberately narrow, typed arithmetic task.

Unsupported requests remain not_checked. The verifier never certifies arbitrary
free-form prose. For recognized requests, replace synthesized arithmetic with
a trusted calculation; verify the worker's typed integer against that result.
"""
import re

from .lfm3_standard_agent import Verification
from .lfm3_agent_canary import parse_json, ToolUnavailable

_RANGE = re.compile(
    r"(?:(?P<health>check inference endpoint health and )?delegate this calculation "
    r"to the other worker:\s*)?sum(?: of)? integers(?: from)? "
    r"(?P<first>-?\d{1,9}) to (?P<last>-?\d{1,9})[.?!]?",
    re.IGNORECASE,
)


def integer_range_task(query: str):
    match = _RANGE.fullmatch(query.strip())
    if match is None:
        return None
    first, last = int(match["first"]), int(match["last"])
    if first > last:
        return None
    return first, last, bool(match["health"]), query.strip().lower().startswith(("delegate", "check "))


def parse_integer_result(raw: str) -> int:
    try:
        value = parse_json(raw)
        if set(value) != {"integer_result"} or type(value["integer_result"]) is not int:
            raise ValueError("not a typed integer")
        if abs(value["integer_result"]) > 10**20:
            raise ValueError("integer outside budget")
        return value["integer_result"]
    except (ValueError, TypeError) as exc:
        raise ToolUnavailable("invalid_response") from exc


def verify_integer_range(query: str, observations: list[dict], _answer: str) -> Verification:
    task = integer_range_task(query)
    if task is None:
        return Verification()
    first, last, health_requested, delegate_requested = task
    expected = (last - first + 1) * (first + last) // 2
    result = f"The inclusive sum of integers from {first:,} to {last:,} is **{expected:,}**."
    issues = []
    if delegate_requested:
        delegated = next((x for x in observations if x.get("action") == "delegate"), {})
        data = delegated.get("data", {})
        worker_value = data.get("integer_result") if isinstance(data, dict) else None
        if delegated.get("status") != "ok" or type(worker_value) is not int:
            issues.append("delegate_unverified")
            result += "\n\nThe delegated result was unavailable or not a valid integer. The arithmetic above was computed independently."
        elif worker_value != expected:
            issues.append("delegate_mismatch")
            result += "\n\nThe delegated result disagreed with the independent calculation and was not used."
        else:
            result += "\n\nThe delegated integer result agrees with the independent calculation."
    if health_requested:
        obs = next((x for x in observations if x.get("action") == "runtime_health"), {})
        data = obs.get("data", {})
        endpoints = data.get("endpoints", []) if isinstance(data, dict) else []
        roles = {}
        if obs.get("status") == "ok" and isinstance(endpoints, list):
            for item in endpoints:
                if isinstance(item, dict) and item.get("role") in {"controller", "worker"} and item.get("health") in {"healthy", "unverified", "unreachable"}:
                    roles[item["role"]] = item["health"]
        if set(roles) != {"controller", "worker"}:
            issues.append("health_unverified")
        result += "\n\nHTTP endpoint health (not admission): " + "; ".join(
            f"{role}: {roles.get(role, 'unverified')}" for role in ("controller", "worker")) + "."
    return Verification("corrected" if issues else "verified", "inclusive_integer_sum",
                        ",".join(issues) if issues else None, result)
