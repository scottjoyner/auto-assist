"""Narrow server-owned read-only intent rules; never authorizes a new tool.

Recognition is intentionally incomplete, not general semantic verification.
No external mutations are available through this policy.
"""
import re

from .lfm3_agent_verification import integer_range_task
from .lfm3_fleet_evidence import operational_requirements

# Only bounded lexical rules, not a general-purpose intent classifier.
_DOMAINS = {
    "delegate": r"\b(?:delegat\w*|specialists?|other worker)\b",
    "fleet_status": r"\b(?:nodes|machines|hosts|fleet status)\b",
    "runtime_health": r"\b(?:inference endpoints?|models?|runtime health)\b",
    "storage_inventory": r"\b(?:nas|storage|disk|ssd|mounts?)\b",
    "compute_inventory": r"\b(?:gpu|vram|ram|cpu|memory|compute)\b",
    "sync_receipts": r"\b(?:sync|telemetry|queues?|acknowledgements?)\b",
}
_NEG = re.compile(r"\b(?:do not|don't|never|without|avoid|not)\s+([^;,.!?]*?)(?=\s+and\s+(?:list|show|check|report|delegate|review|inspect)\b|[;,.!?]|$)")
_CONCEPT = re.compile(r"^(?:please\s+)?(?:explain\b|define\b|what (?:is|are|does|do)\b|how does\b|why\b)")
_REQUEST = re.compile(r"^(?:please\s+)?(?:which|what|list|show|check|tell me|report|give me|find|how much|inspect)\b")

def route_constraints(query):
    """Return required and prohibited tools independently; exclusions win."""
    q=query.casefold().strip()
    excluded=set()
    for match in _NEG.finditer(q):
        for action,pattern in _DOMAINS.items():
            if re.search(pattern,match[1]):
                excluded.add(action)
    positive=_NEG.sub(" ",q).lstrip(" ;,")
    # Keep the original typed arithmetic contract intact.
    arithmetic=integer_range_task(query)
    if _CONCEPT.match(positive) and not re.search(r"\b(?:currently|right now|on (?:our|the) fleet|are (?:running|loaded|serving|online))\b",positive):
        return (),tuple(sorted(excluded))
    required=list(operational_requirements(positive))
    def add(action):
        if action not in required:
            required.append(action)
    if arithmetic is not None and arithmetic[2]:
        add("runtime_health")
    if arithmetic is not None or re.search(
            r"(?:^|[;,]\s*|\band\s+)(?:please\s+)?(?:delegate\b|"
            r"(?:use|ask|have)\b.{0,60}\bspecialist\b|"
            r"(?:review|analyse|analyze|investigate|diagnose)\b.{0,180}\b"
            r"(?:race conditions?|regressions?|codebase|source code|python application|repository)\b|"
            r"calculate\b.{0,180}\b(?:sum|integers|verify)\b)",positive.strip()):
        add("delegate")
    if _REQUEST.match(positive.strip()):
        if re.search(r"\b(?:online|live)\b",positive) and re.search(r"\b(?:nodes|machines|hosts)\b",positive):
            add("fleet_status")
        if re.search(r"\b(?:models?\b.{0,40}\b(?:serving|loaded|running)|inference endpoints?\b)",positive):
            add("runtime_health")
        if re.search(r"\b(?:nas|storage|disk|ssd|mounts?)\b",positive) and re.search(r"\b(?:capacity|space|inventory|mounted storage|usage|status|health)\b",positive):
            add("storage_inventory")
        if re.search(r"\b(?:gpu|vram|ram|cpu|memory|compute)\b",positive) and re.search(r"\b(?:utilization|usage|capacity|inventory|status|health)\b",positive):
            add("compute_inventory")
    return tuple(a for a in required if a not in excluded),tuple(sorted(excluded))

def guarded_required_actions(query):
    return route_constraints(query)[0]

def render_guarded(observations,required):
    from .lfm3_fleet_evidence import render_fleet_report
    ops=tuple(a for a in required if a!="delegate")
    lines=[]
    missing=False
    if ops:
        rendered,partial=render_fleet_report(observations,ops)
        lines.append(rendered)
        missing|=partial
    if "delegate" in required:
        from .heavy_delegation_adapter import render_delegated_result
        delegated = render_delegated_result(observations)
        if delegated is not None:
            lines.append(delegated)
        else:
            evidence=next((x.get("data",{}) for x in observations
                           if x.get("action")=="delegate" and x.get("status")=="ok"),{})
            if isinstance(evidence.get("answer"),str) and evidence["answer"].strip():
                lines.append(evidence["answer"])
            elif type(evidence.get("integer_result")) is int:
                lines.append("Delegated integer result: "+str(evidence["integer_result"]))
            else:
                missing=True
                lines.append("Specialist result unavailable; the requested delegation could not be verified.")
    return "\n\n".join(lines),missing
