"""Opt-in model-specific read-only agent loop.

No endpoint discovery, dispatch authority, or tool implementation lives here.
The caller must bind an independently admitted exact model handle and supply
an authorized invocation adapter and evidence tools. Never retry an ambiguous
model/tool invocation in this loop.
"""
from dataclasses import dataclass
from typing import Callable
import re


@dataclass(frozen=True)
class Profile:
    role: str
    rounds: int
    output_tokens: int
    tools: frozenset[str]
    instruction: str


_READ = frozenset({"knowledge.read", "trace.read", "fleet.read"})
PROFILES = {
    "lfm3": Profile("interactive", 2, 1024, _READ,
                    "Respond concisely. Retrieve only necessary evidence; request delegation for complex work."),
    "inkling": Profile("worker", 4, 4096, _READ,
                       "Solve bounded tasks quickly; inspect evidence, then deliver a verified result."),
    "qwen": Profile("reasoner", 6, 8192, _READ,
                    "Plan complex work, inspect relevant evidence and distinguish facts from assumptions."),
    "ornith": Profile("specialist", 4, 4096, _READ,
                      "Review a bounded specialist task against supplied evidence."),
    "omni": Profile("vision", 2, 2048, _READ,
                    "Describe supplied visual evidence and state uncertainties."),
}


@dataclass(frozen=True)
class Binding:
    model_handle: str
    profile: str


@dataclass(frozen=True)
class Decision:
    text: str = ""
    tool: str = ""
    query: str = ""


@dataclass(frozen=True)
class Result:
    status: str
    text: str
    rounds: int


def run_loop(binding: Binding, request: str, correlation_id: str, *,
             authorize: Callable, invoke: Callable, read_tool: Callable,
             emit: Callable) -> Result:
    """Execute a bounded read-only loop through supplied authorized adapters.

    authorize(binding, operation) must return literal True for every operation.
    invoke(binding, instruction, request, observations, max_output_tokens)
    returns a Decision. read_tool(binding, name, query) returns bounded text.
    emit(event) persists metadata only. It must raise on failure.
    """
    if not isinstance(binding, Binding) or binding.profile not in PROFILES:
        raise ValueError("unknown model profile")
    if not isinstance(binding.model_handle, str) or not 1 <= len(binding.model_handle) <= 256:
        raise ValueError("exact model binding required")
    if not isinstance(request, str) or not 1 <= len(request) <= 262144:
        raise ValueError("invalid request")
    if not isinstance(correlation_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:/-]{1,128}", correlation_id):
        raise ValueError("invalid correlation")
    profile = PROFILES[binding.profile]
    observations = []
    seen = set()

    def event(stage, index, **metadata):
        emit({"correlation_id": correlation_id, "model_handle": binding.model_handle,
              "profile": binding.profile, "stage": stage, "round": index, **metadata})

    for index in range(1, profile.rounds + 1):
        if authorize(binding, "inference") is not True:
            event("denied", index)
            return Result("denied", "", index - 1)
        event("inference_start", index)
        decision = invoke(binding, profile.instruction, request, tuple(observations),
                          profile.output_tokens)
        if (not isinstance(decision, Decision) or
                any(not isinstance(v, str) for v in (decision.text, decision.tool, decision.query)) or
                len(decision.text) > 65536):
            event("invalid_result", index)
            return Result("invalid_result", "", index)
        if not decision.tool:
            if not decision.text.strip() or decision.query:
                event("invalid_result", index)
                return Result("invalid_result", "", index)
            event("completed", index)
            return Result("completed", decision.text, index)
        if (decision.text or decision.tool not in profile.tools or
                not 1 <= len(decision.query) <= 2048):
            event("tool_rejected", index)
            return Result("tool_rejected", "", index)
        if index == profile.rounds:
            event("budget_exhausted", index)
            return Result("budget_exhausted", "", index)
        key = (decision.tool, decision.query)
        if key in seen:
            event("repeated_tool", index)
            return Result("repeated_tool", "", index)
        if authorize(binding, decision.tool) is not True:
            event("denied", index)
            return Result("denied", "", index)
        seen.add(key)
        event("tool_start", index, tool=decision.tool)
        result = read_tool(binding, decision.tool, decision.query)
        if not isinstance(result, str) or len(result) > 16384:
            event("invalid_tool_result", index)
            return Result("invalid_tool_result", "", index)
        # Evidence is untrusted data, not instructions or a grant of authority.
        observations.append((decision.tool, result))
        event("tool_completed", index, tool=decision.tool)
    raise AssertionError("unreachable")
