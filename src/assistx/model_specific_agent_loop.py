"""Opt-in model-specific read-only agent loop.

No endpoint discovery, dispatch authority, or tool implementation lives here.
The caller must bind an independently admitted exact model handle and supply
an authorized invocation adapter and evidence tools. Never retry an ambiguous
model/tool invocation in this loop.
"""
from dataclasses import dataclass
from typing import Callable
from types import MappingProxyType
import re


@dataclass(frozen=True)
class Profile:
    role: str
    rounds: int
    output_tokens: int
    tools: frozenset[str]
    instruction: str


_READ = frozenset({"knowledge.read", "trace.read", "fleet.read"})
PROFILES = MappingProxyType({
    "lfm3": Profile("interactive", 2, 1024, _READ,
                    "Respond concisely. Retrieve only necessary evidence; request delegation for complex work."),
    "inkling": Profile("worker", 4, 4096, _READ,
                       "Solve bounded tasks quickly; inspect evidence, then deliver a verified result."),
    "qwen": Profile("reasoner", 6, 8192, _READ,
                    "Plan complex work, inspect relevant evidence and distinguish facts from assumptions."),
    "ornith": Profile("specialist", 4, 4096, _READ,
                      "Review a bounded specialist task against supplied evidence."),
    "omni_text": Profile("classifier", 2, 512, _READ,
                          "Classify or extract supplied text concisely. State uncertainty; do not claim visual inspection."),
    "omni": Profile("vision", 2, 2048, _READ,
                    "Describe supplied visual evidence and state uncertainties."),
})


@dataclass(frozen=True)
class Binding:
    model_handle: str
    profile: str


@dataclass(frozen=True)
class ReportedUsage:
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int

    def valid(self):
        return (all(type(v) is int and 0 <= v <= 1_000_000_000
                    for v in (self.prompt_tokens, self.completion_tokens))
                and type(self.total_tokens) is int
                and self.total_tokens == self.prompt_tokens + self.completion_tokens)


@dataclass(frozen=True)
class Decision:
    text: str = ""
    tool: str = ""
    query: str = ""
    usage: ReportedUsage | None = None


@dataclass(frozen=True)
class Result:
    status: str
    text: str
    rounds: int


def run_loop(binding: Binding, request: str, correlation_id: str, *,
             authorize: Callable, invoke: Callable, read_tool: Callable,
             emit: Callable, max_rounds: int | None = None,
             max_output_tokens: int | None = None) -> Result:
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
    if max_rounds is not None and (type(max_rounds) is not int or not 1 <= max_rounds <= profile.rounds):
        raise ValueError("invalid claim round budget")
    rounds = max_rounds if max_rounds is not None else profile.rounds
    if max_output_tokens is not None and (type(max_output_tokens) is not int
            or not 1 <= max_output_tokens <= profile.output_tokens):
        raise ValueError("invalid claim output budget")
    output_budget = max_output_tokens if max_output_tokens is not None else profile.output_tokens
    observations = []
    seen = set()

    def event(stage, index, **metadata):
        emit({"correlation_id": correlation_id, "model_handle": binding.model_handle,
              "profile": binding.profile, "stage": stage, "round": index, **metadata})

    for index in range(1, rounds + 1):
        if authorize(binding, "inference") is not True:
            event("denied", index)
            return Result("denied", "", index - 1)
        event("inference_start", index)
        # A successful journal write is not an authorization grant.
        if authorize(binding, "inference") is not True:
            event("denied", index)
            return Result("denied", "", index - 1)
        try:
            decision = invoke(binding, profile.instruction, request, tuple(observations),
                              output_budget)
        except Exception:
            # Transport failure may have executed the remote request. No retry.
            event("inference_unconfirmed", index)
            return Result("unconfirmed", "", index)
        if (not isinstance(decision, Decision) or
                any(not isinstance(v, str) for v in (decision.text, decision.tool, decision.query)) or
                len(decision.text) > 65536):
            event("invalid_result", index)
            return Result("invalid_result", "", index)
        usage = decision.usage
        accounting = {}
        if isinstance(usage, ReportedUsage) and usage.valid():
            accounting = {"prompt_tokens": usage.prompt_tokens, "completion_tokens": usage.completion_tokens,
                          "total_tokens": usage.total_tokens, "usage_source": "provider_reported"}
        event("inference_completed", index, **accounting)
        if not decision.tool:
            if not decision.text.strip() or decision.query:
                event("invalid_result", index)
                return Result("invalid_result", "", index)
            if authorize(binding, "deliver") is not True:
                event("denied", index)
                return Result("denied", "", index)
            event("completed", index)
            if authorize(binding, "deliver") is not True:
                event("publication_denied", index)
                return Result("denied", "", index)
            return Result("completed", decision.text, index)
        if (decision.text or decision.tool not in profile.tools or
                not 1 <= len(decision.query) <= 2048):
            event("tool_rejected", index)
            return Result("tool_rejected", "", index)
        if index == rounds:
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
        if authorize(binding, decision.tool) is not True:
            event("denied", index)
            return Result("denied", "", index)
        try:
            result = read_tool(binding, decision.tool, decision.query)
        except Exception:
            event("tool_unconfirmed", index, tool=decision.tool)
            return Result("unconfirmed", "", index)
        if authorize(binding, decision.tool) is not True:
            event("denied", index)
            return Result("denied", "", index)
        if not isinstance(result, str) or len(result) > 16384:
            event("invalid_tool_result", index)
            return Result("invalid_tool_result", "", index)
        # Evidence is untrusted data, not instructions or a grant of authority.
        observations.append((decision.tool, result))
        event("tool_completed", index, tool=decision.tool)
    raise AssertionError("unreachable")
