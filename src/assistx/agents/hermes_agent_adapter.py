from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import requests
import yaml
from assistx.improvement_cycle import (
    build_work_packet,
    evaluate_completion,
    extract_completion_envelope,
)
from assistx.improvement_runtime import (
    cleanup_worktree,
    collect_executor_evidence,
    prepare_repository,
)

# Optional semantic-memory helper (assistx.swarm_memory). Imported lazily and
# guarded so the adapter still runs if it is absent or the embed model is down.
try:
    from assistx import swarm_memory  # type: ignore
except Exception:  # pragma: no cover
    swarm_memory = None

# Optional dynamic fleet registry (assistx.fleet). Resolves a bare model to a
# node-prefixed id so every machine in the swarm actually does work, instead of
# the router's stale bare-name routing silently dropping/centralising it.
try:
    from assistx import fleet  # type: ignore
except Exception:  # pragma: no cover
    fleet = None

logger = logging.getLogger(__name__)

ASSISTX_URL = os.getenv("ASSISTX_URL", "http://localhost:8000")
ASSISTX_USER = os.getenv("ASSISTX_USER", "admin")
ASSISTX_PASS = os.getenv("ASSISTX_PASS", "change-me")
AGENT_ID = os.getenv("HERMES_AGENT_ID", "hermes-local")
AGENT_CAPABILITIES = os.getenv("HERMES_AGENT_CAPABILITIES", "terminal,file,code_execution,web").split(",")
POLL_INTERVAL = int(os.getenv("HERMES_POLL_INTERVAL", "15"))
HERMES_BIN = os.getenv("HERMES_BIN", "hermes")
HERMES_PROVIDER = os.getenv("HERMES_PROVIDER", "assistx-router")
HERMES_MODEL = os.getenv("HERMES_MODEL", "groq.llama-3.1-8b-instant")
HERMES_TIMEOUT = int(os.getenv("HERMES_TASK_TIMEOUT", "300"))
HERMES_SMOKE_TIMEOUT = int(os.getenv("HERMES_SMOKE_TIMEOUT", "120"))
MAX_TASKS_PER_LOOP = int(os.getenv("HERMES_MAX_TASKS_PER_LOOP", "3"))
LEASE_SECONDS = int(os.getenv("HERMES_LEASE_SECONDS", "900"))
PROFILES_PATH = os.getenv("HERMES_PROFILES_PATH", "/root/.hermes/profiles.yaml")
PROFILES_DEFAULT = os.getenv("HERMES_PROFILES_DEFAULT", "exec")
HERMES_TOOLSETS = os.getenv("HERMES_TOOLSETS", "terminal,file,code_execution,web,memory")
# Tiers that should be solved by delegating to a real opencode-cli session via
# Hermes's delegate_task tool (return contract). Comma-separated tier names, or
# "" to disable. When a task routes to one of these tiers, process_task forces a
# thin pass-through: Hermes calls delegate_task(provider="opencode-cli",
# return_format=HERMES_DELEGATE_RETURN_FORMAT, ...) and relays the child's
# machine-usable result verbatim -- see run_hermes_delegated().
HERMES_DELEGATE_OPENCODE_TIERS = [t for t in os.getenv("HERMES_DELEGATE_OPENCODE_TIERS", "").split(",") if t]
# verbatim -> child returns the exact token (no prose); json -> single object.
HERMES_DELEGATE_RETURN_FORMAT = os.getenv("HERMES_DELEGATE_RETURN_FORMAT", "verbatim")
EVAL_PATH = os.getenv("HERMES_EVAL_PATH", "/root/knowledge/model-profiles.json")
KNOWLEDGE_ROOT = os.getenv("HERMES_KNOWLEDGE_ROOT", os.path.dirname(EVAL_PATH))
EVAL_LOCK = threading.Lock()
SELFTASK_BULK_MODELS = [m for m in os.getenv("HERMES_SELFTASK_BULK_MODELS", "").split(",") if m]
SELFTASK_BULK_TIMEOUT = int(os.getenv("HERMES_SELFTASK_BULK_TIMEOUT", "600"))
SELFTASK_INTERVAL = int(os.getenv("HERMES_SELFTASK_INTERVAL", "3"))
# Run several self-tasks concurrently. This is what actually utilises the fleet:
# with N in flight, the small/fast 3B nodes saturate (in-flight penalty) and the
# fleet's relative utilisation pressure spills the overflow onto the idle 1.2B /
# 8B / 9B "worker bee" nodes -- otherwise a single serial self-task leaves every
# other machine idle. We deliberately run MORE than the smaller nodes' total
# per-node self-task capacity (8), so the overflow spills onto the 35B brain too
# (its affinity guard reserves it for hard tasks, but under saturation it still
# earns background work -- true full-fleet utilisation). Each archetype writes its
# own artifact file; repeats are safe (per-archetype write lock).
SELFTASK_CONCURRENCY = int(os.getenv("HERMES_SELFTASK_CONCURRENCY", "10"))
# Background self-tasks must fail FAST on a hung node. requests' read timeout only
# fires on inactivity between bytes, so a genuinely slow (but alive) generation
# keeps trickling and is never cut -- but a truly hung LM Studio (connection
# accepted, zero bytes for minutes) fails here instead of hogging a pool slot for
# the full HERMES_TIMEOUT. 120s is well below a legit 450-token gen on the slowest
# 3B node yet recovers a wedged slot in ~2 min instead of ~7.
SELFTASK_TIMEOUT = int(os.getenv("HERMES_SELFTASK_TIMEOUT", "120"))
# Background self-tasks are pure text-in/text-out harvesting; we call the router's
# chat API directly (no Hermes CLI) so we can cap max_tokens. Small/tiny models are
# slow and Hermes sends no token cap, which made them generate unbounded and time out.
SELFTASK_MAX_TOKENS = int(os.getenv("HERMES_SELFTASK_MAX_TOKENS", "450"))
ROUTER_CHAT_URL = os.getenv("HERMES_ROUTER_CHAT_URL", "http://host.docker.internal:8088/v1/chat/completions")

MODEL_PROFILE_DEFAULTS = {
    "reasoning-large": {
        "tier": "reasoning-large",
        "profile": "reasoning-large",
        "model": "ornith-1.5-35b-a3b-apex-mtp",
        "provider": "assistx-router",
        "context_length": 65536,
    },
    "reasoning-mid": {
        "tier": "reasoning-mid",
        "profile": "reasoning-mid",
        "model": "google/gemma-4-12b-qat",
        "provider": "assistx-router",
        "context_length": 32768,
    },
    "tool-small": {
        "tier": "tool-small",
        "profile": "tool-small",
        "model": "toolcall-v5-3b-combined-r2",
        "provider": "assistx-router",
        "context_length": 131072,
    },
    "compress-tiny": {
        "tier": "compress-tiny",
        "profile": "compress-tiny",
        "model": "qwen3.5-0.8b-claude-4.6-opus-reasoning-distilled",
        "provider": "assistx-router",
        "context_length": 65536,
    },
    "cpu-micro": {
        "tier": "cpu-micro",
        "profile": "cpu-micro",
        "model": "liquid/lfm2.5-1.2b",
        "provider": "assistx-router",
        "context_length": 4096,
    },
}

_TRIGGER_KEYWORDS = [
    ("auto-router", ["auto-router", "auto_router", "llm router", "model placement", "lm studio"]),
    ("auto-assign", ["auto-assign", "auto_assign", "assignment governor", "auto-assign", "heartbeat"]),
    ("auto-ingest", ["auto-ingest", "auto_ingest", "ingestion", "lyrics", "diarize", "diarization"]),
    ("auto-insurance", ["auto-insurance", "auto_insurance", "insurance", "claims", "billing"]),
    ("auto-assist", ["auto-assist", "auto_assist", "assistx", "neo4j brain", "hermes-agent-adapter"]),
    ("hermes-agent", ["hermes-agent", "hermes_agent", "hermes framework", "hermes profile", "toolset"]),
]

_MODEL_TIER_KEYWORDS = [
    ("compress-tiny", ["summar", "compress", "triage", "draft", "condense", "abstract"]),
    ("cpu-micro", ["classify", "extract", "background", "cheap", "categorize", "tag", "label"]),
    ("tool-small", ["fix", "typo", "script", "tool", "rename", "small edit", "one-liner"]),
    ("reasoning-mid", ["edit", "implement", "feature", "add", "update", "refactor"]),
    ("reasoning-large", ["architect", "design", "complex", "review", "deep", "migrate", "investigate"]),
]
_MODEL_TIER_ORDER = ["compress-tiny", "cpu-micro", "tool-small", "reasoning-mid", "reasoning-large"]

# How each tier's work behaves, so the fleet can route it well (capability, not
# a fixed model name -- models churn too fast to hardcode):
#   min_params        -> smallest model size that can do the job (capability floor)
#   latency_tolerance -> 0 = a human is waiting (avoid slow nodes); 1 = background
#   quality_need      -> 0 = cheap/summarise; 1 = hard reasoning (prefer smart/MoE)
#   toolish           -> require a tool-capable model (for agentic tiers)
_TIER_TASK = {
    "reasoning-large": {"min_params": 9,  "latency_tolerance": 0.4,  "quality_need": 0.9,  "toolish": False},
    "reasoning-mid":   {"min_params": 3,  "latency_tolerance": 0.45, "quality_need": 0.7,  "toolish": False},
    "tool-small":      {"min_params": 3,  "latency_tolerance": 0.5,  "quality_need": 0.35, "toolish": True},
    "compress-tiny":   {"min_params": 0.8, "latency_tolerance": 0.95, "quality_need": 0.2,  "toolish": False},
    "cpu-micro":       {"min_params": 0.5, "latency_tolerance": 0.9,  "quality_need": 0.15, "toolish": False},
}

_SELFTASK_ARCHETYPES = ["bulk_summarize", "session_compress", "corpus_extract", "triage", "ideation"]

# Artifact filename each self-task archetype writes into KNOWLEDGE_ROOT.
_SELFTASK_TARGETS = {
    "bulk_summarize": "SUMMARY.md",
    "session_compress": "recap.md",
    "corpus_extract": "extracted_facts.md",
    "triage": "TRIAGE.md",
    "ideation": "IDEAS.md",
}

# Semantic-retrieval query used to pull relevant vault context for each archetype.
_SELFTASK_QUERIES = {
    "bulk_summarize": "decisions open threads facts notes summary",
    "session_compress": "recent hermes session transcript tool outcomes decisions",
    "corpus_extract": "entities relationships decisions facts documents",
    "triage": "stale high-value knowledge contents action",
    "ideation": "improvements next ideas local swarm architecture",
}


_MODEL_WORKSPACE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:+@/-]{0,199}\Z")
_MODEL_WORKSPACE_V2_PREFIX = "assistx-model-v2-"


class UnsafeModelWorkspace(ValueError):
    """Model workspace cannot be proved to be a safe, unique child."""


def _safe_model_dir(model: Optional[str] = None) -> str:
    """Preserve safe flat names; hash namespaced IDs instead of flattening '/'.

    Flattening aliases 'provider/model' and 'provider_model' to one directory.
    Reserve the hashed prefix so raw model IDs cannot impersonate hashed names.
    """
    if (
        type(model) is not str
        or not _MODEL_WORKSPACE_ID_RE.fullmatch(model)
        or model.startswith(_MODEL_WORKSPACE_V2_PREFIX)
        or any(part in ("", ".", "..") for part in model.split("/"))
    ):
        raise UnsafeModelWorkspace("invalid_model_workspace_identity")
    if "/" not in model:
        return model
    digest = hashlib.sha256(b"assistx-model-workspace-v2\0" + model.encode("ascii")).hexdigest()
    return _MODEL_WORKSPACE_V2_PREFIX + digest


def _open_knowledge_root_nofollow(path: str) -> int:
    """Walk all root components from / using dirfds and nofollow opens.

    An existing root must be owned by this process and not group/world-writable.
    There is deliberately no creation or fallback of a missing knowledge root.
    """
    if (
        os.name != "posix"
        or not hasattr(os, "O_NOFOLLOW")
        or not hasattr(os, "O_DIRECTORY")
        or type(path) is not str
        or not path.startswith("/")
        or any(part in ("", ".", "..") for part in path.split("/")[1:])
    ):
        raise UnsafeModelWorkspace("invalid_knowledge_root")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    current = os.open("/", flags)
    try:
        for segment in path.split("/")[1:]:
            following = os.open(segment, flags, dir_fd=current)
            os.close(current)
            current = following
        meta = os.fstat(current)
        if meta.st_uid != os.geteuid() or meta.st_mode & 0o022:
            raise UnsafeModelWorkspace("unsafe_knowledge_root_permissions")
        result = current
        current = -1
        return result
    finally:
        if current >= 0:
            os.close(current)


def _open_model_workspace_nofollow(root_fd: int, model: str) -> tuple[int, str]:
    """Open one safe child directory, refusing ambiguous legacy migration."""
    name = _safe_model_dir(model)
    if "/" in model:
        former = model.replace("/", "_")
        try:
            os.stat(former, dir_fd=root_fd, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise UnsafeModelWorkspace("legacy_workspace_migration_required")

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    try:
        os.mkdir(name, 0o700, dir_fd=root_fd)
    except FileExistsError:
        pass
    workspace_fd = os.open(name, flags, dir_fd=root_fd)
    try:
        meta = os.fstat(workspace_fd)
        if meta.st_uid != os.geteuid() or meta.st_mode & 0o022:
            raise UnsafeModelWorkspace("unsafe_model_workspace_permissions")
        result = workspace_fd
        workspace_fd = -1
        return result, name
    finally:
        if workspace_fd >= 0:
            os.close(workspace_fd)


# ---------------------------------------------------------------------------
# Eval registry (shared, host-writable ~/knowledge/model-profiles.json)
# ---------------------------------------------------------------------------
def load_eval() -> Dict[str, Any]:
    with EVAL_LOCK:
        try:
            with open(EVAL_PATH, "r", encoding="utf-8") as fh:
                data = json.load(fh)
                if isinstance(data, dict):
                    data.setdefault("models", {})
                    return data
        except (FileNotFoundError, json.JSONDecodeError):
            pass
        return {"models": {}}


def save_eval(data: Dict[str, Any]) -> None:
    with EVAL_LOCK:
        directory = os.path.dirname(EVAL_PATH)
        if directory:
            os.makedirs(directory, exist_ok=True)
        tmp = f"{EVAL_PATH}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, indent=2)
            os.replace(tmp, EVAL_PATH)
        except OSError as e:
            logger.warning("Failed to persist eval registry %s: %s", EVAL_PATH, e)


def ensure_model_env(model: Optional[str] = None) -> Optional[str]:
    """Configure a model workspace only beneath an existing nofollow root.

    Never auto-migrate flattened legacy namespaced model directories and never
    return a broader writable path if setup fails.
    """
    if model is None:
        return None
    root_fd = -1
    workspace_fd = -1
    try:
        name = _safe_model_dir(model)  # Validate before reading registry.
        root = os.getenv("HERMES_KNOWLEDGE_ROOT", "/root/knowledge")
        root_fd = _open_knowledge_root_nofollow(root)
        workspace_fd, opened_name = _open_model_workspace_nofollow(root_fd, model)
        if name != opened_name:
            raise UnsafeModelWorkspace("workspace_identity_changed")
        ws = os.path.join(root, name)
        data = load_eval()
        m = data["models"].setdefault(
            model, {"environment_configured": False, "tasks": {}},
        )
        m.setdefault("tier", "unknown")
        m.setdefault("nodes", [])
        if not m.get("environment_configured"):
            # An existing ENV.md, including a symlink/hardlink, is never
            # overwritten; the operator must review that workspace first.
            flags = (
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                | getattr(os, "O_CLOEXEC", 0)
            )
            note_fd = os.open("ENV.md", flags, 0o600, dir_fd=workspace_fd)
            with os.fdopen(note_fd, "w", encoding="utf-8") as fh:
                nodes = ", ".join(m.get("nodes", [])) or "n/a"
                fh.write(f"# Environment for model {model}\n\n")
                fh.write(f"- Tier: {m.get('tier')}\n")
                fh.write(f"- Nodes: {nodes}\n")
                fh.write("- Workspace is restricted to this model directory.\n")
                fh.write("- Configured by Hermes adapter at first use.\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.fsync(workspace_fd)
            m["environment_configured"] = True
            m["workspace"] = ws
            save_eval(data)
            logger.info("Configured restricted model workspace for %s", model)
        return ws
    except (OSError, UnsafeModelWorkspace, TypeError, ValueError) as exc:
        logger.warning("Model workspace refused for %r: %s", model, type(exc).__name__)
        return None
    finally:
        if workspace_fd >= 0:
            os.close(workspace_fd)
        if root_fd >= 0:
            os.close(root_fd)


TRIVIAL_OUTPUT_PATTERNS = [
    re.compile(r"done\s*[-–]\s*i[’']?ve completed", re.I),
    re.compile(r"i(?: have|'ve) completed that for you", re.I),
    re.compile(r"let me know if you need (?:any|anything)", re.I),
    re.compile(r"^done\.?$", re.I),
    re.compile(r"i'?ve (?:got it|taken care of it)", re.I),
]


def is_trivial_output(output: str) -> bool:
    """Heuristic: did the agent actually do work, or just claim 'done'?"""
    if not output or len(output.strip()) < 15:
        return True
    return any(p.search(output) for p in TRIVIAL_OUTPUT_PATTERNS)


def _classify_error(error: Optional[str]) -> str:
    e = (error or "").lower()
    if "timeout" in e:
        return "timeout"
    if "exit_code" in e:
        return "exit"
    if not e:
        return "empty"
    return "other"


def record_task_eval(
    model: Optional[str],
    category: Optional[str],
    success: bool,
    elapsed: float,
    error: Optional[str] = None,
    trivial: bool = False,
) -> None:
    """Record a task outcome.

    ``success`` here means *substantive* completion: hermes exited cleanly AND the
    output was non-trivial. This keeps the eval success_rate honest instead of
    counting "Done - I've completed that for you." as a win. Failure reasons and a
    short ring buffer of recent failures are persisted for the watchdog.
    """
    if not model or not category:
        return
    data = load_eval()
    m = data["models"].setdefault(model, {"environment_configured": False, "tasks": {}})
    m.setdefault("tier", "unknown")
    m.setdefault("nodes", [])
    t = m["tasks"].setdefault(
        category, {"runs": 0, "success": 0, "avg_seconds": 0.0, "success_rate": 0.0}
    )
    t["runs"] += 1
    if success:
        t["success"] += 1
        t.pop("last_error", None)
        t.pop("error_kind", None)
    else:
        now = datetime.now(timezone.utc).isoformat()
        t["last_failure"] = now
        if error:
            t["last_error"] = str(error)[:200]
            t["error_kind"] = _classify_error(error)
            rb = t.setdefault("recent_failures", [])
            rb.append({"ts": now, "error": str(error)[:160], "kind": _classify_error(error)})
            t["recent_failures"] = rb[-10:]
    if trivial:
        t["trivial"] = t.get("trivial", 0) + 1
    prev_avg = float(t.get("avg_seconds", 0.0) or 0.0)
    new_avg = (prev_avg * (t["runs"] - 1) + max(float(elapsed or 0), 0.0)) / t["runs"]
    t["avg_seconds"] = round(new_avg, 1)
    t["success_rate"] = round(t["success"] / t["runs"], 2) if t["runs"] else 0.0
    save_eval(data)


def get_model_prompt(model: Optional[str]) -> str:
    """Per-model performance prompt, tuned from observed eval data."""
    data = load_eval()
    m = data.get("models", {}).get(model or "", {})
    base = m.get("prompt", "You are a helpful agent operating in the local swarm.")
    tasks = m.get("tasks", {})
    weak = sorted(
        tasks.items(),
        key=lambda x: (x[1].get("success_rate", 1.0), -x[1].get("runs", 0)),
    )[:3]
    lines = [f"[Model performance profile — {model}]", base]
    if weak:
        summary = "; ".join(
            f"{cat}: {info.get('success_rate', 0)*100:.0f}% over {info.get('runs',0)} runs"
            for cat, info in weak
        )
        lines.append(f"[Observed weak spots] {summary}")
    lines.append(
        f"[Shared workspace] Your environment + shared knowledge live at ~/knowledge "
        f"(abs /media/scott/SSD_4TB/knowledge). Model notes: ~/knowledge/{_safe_model_dir(model)}/."
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Profiles (tiers x triggers) + routing
# ---------------------------------------------------------------------------
def load_profiles() -> Dict[str, Any]:
    try:
        with open(PROFILES_PATH, "r", encoding="utf-8") as fh:
            reg = yaml.safe_load(fh) or {}
    except (FileNotFoundError, yaml.YAMLError):
        reg = {}
    reg.setdefault("models", {})
    reg.setdefault("triggers", {})
    for name, defaults in MODEL_PROFILE_DEFAULTS.items():
        reg["models"].setdefault(name, dict(defaults))
    reg.setdefault("default_model", "reasoning-large")
    reg.setdefault("default_trigger", PROFILES_DEFAULT)
    return reg


def get_model_tier(name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Resolve a model-size tier (which model + node executes the tool calls)."""
    reg = load_profiles()
    tiers = reg.get("models", {})
    if name and name in tiers:
        return tiers[name]
    default = reg.get("default_model", PROFILES_DEFAULT)
    return tiers.get(default)


def get_trigger(name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Resolve a swarm repo/topic trigger (which directories / files to use)."""
    reg = load_profiles()
    triggers = reg.get("triggers", {})
    if name and name in triggers:
        return triggers[name]
    default = reg.get("default_trigger", PROFILES_DEFAULT)
    return triggers.get(default)


def classify_trigger(task: Optional[Dict[str, Any]] = None, payload: Optional[Dict[str, Any]] = None) -> Optional[str]:
    t = task or {}
    title = str(t.get("title", "") or t.get("kind", ""))
    desc = str(t.get("description", "") or t.get("text", ""))
    repo = str((payload or {}).get("repo", "") or t.get("repo", ""))
    text = f"{title} {desc} {repo}".lower()
    best = None
    best_score = 0
    for trigger, kws in _TRIGGER_KEYWORDS:
        score = sum(1 for kw in kws if kw in text)
        if score > best_score:
            best_score = score
            best = trigger
    return best


def classify_model_tier(task: Optional[Dict[str, Any]] = None, payload: Optional[Dict[str, Any]] = None) -> str:
    t = task or {}
    title = str(t.get("title", "") or t.get("kind", ""))
    desc = str(t.get("description", "") or t.get("text", ""))
    text = f"{title} {desc}".lower()
    scores = {}
    for tier, kws in _MODEL_TIER_KEYWORDS:
        s = sum(1 for kw in kws if kw in text)
        if s:
            scores[tier] = s
    if scores:
        return max(scores, key=lambda tier: (scores[tier], -_MODEL_TIER_ORDER.index(tier)))
    return _route_by_shape(task, payload)


def _route_by_shape(task: Optional[Dict[str, Any]] = None, payload: Optional[Dict[str, Any]] = None) -> str:
    """Fallback router: stable per-task hash distributes across the capable tiers."""
    # ``hash`` of str is randomized per interpreter (PYTHONHASHSEED), so a
    # payload-only task could change tier after an API worker restart. Derive
    # the fallback seed from SHA-256 instead; an explicit task id still wins.
    payload_seed = hashlib.sha256(str(payload).encode("utf-8")).hexdigest()
    seed = str((task or {}).get("id", "") or payload_seed)
    h = int(hashlib.sha256(seed.encode()).hexdigest(), 16)
    capable = [t for t in _MODEL_TIER_ORDER if t != "cpu-micro"]
    return capable[h % len(capable)]


def select_tier_model(tier: Optional[str], seed: Optional[str] = None,
                      task: Optional[dict] = None) -> Optional[str]:
    """Pick a live model for a tier by CAPABILITY across the whole fleet.

    Routes by the tier's task profile (min size, latency tolerance, quality need,
    tool requirement) scored against every model the fleet currently hosts and has
    measured -- so it adapts as models appear/disappear and as slow nodes (beelink
    9B) are kept out of interactive sessions but still used for background work.
    No fixed model name is required, so churning model sets never break routing.
    """
    ctx = task or dict(_TIER_TASK.get(tier, {"min_params": 0, "latency_tolerance": 0.5,
                                             "quality_need": 0.5, "toolish": False}))
    ctx["tier"] = tier
    if fleet is not None:
        _, full = fleet.select_any(fleet.list_models(), task=ctx)
        if full:
            return full
    # Fallback to the static tier model if the fleet has nothing usable.
    t = get_model_tier(tier)
    if not t:
        return None
    model = t.get("model")
    cands = [c for c in (t.get("candidates") or []) if c != model]
    pool = [model] + cands if model else cands
    if not pool:
        return None
    if seed is None:
        return pool[0]
    h = int(hashlib.sha256(str(seed).encode()).hexdigest(), 16)
    return pool[h % len(pool)]


def task_category(task: Optional[Dict[str, Any]] = None, payload: Optional[Dict[str, Any]] = None) -> str:
    t = task or {}
    kind = str(t.get("kind") or t.get("type") or "task")
    kind_l = kind.lower()
    if kind_l in ("self", "bulk", "selftask", "background") or "self" in kind_l or "bulk" in kind_l:
        arch = str((payload or {}).get("archetype") or t.get("archetype") or "general")
        return f"self:{arch}"
    trigger = classify_trigger(task, payload)
    repo = trigger or "other"
    return f"{kind}:{repo}"


# ---------------------------------------------------------------------------
# AssistX client
# ---------------------------------------------------------------------------
class AssistXClient:
    def __init__(
        self,
        base_url: str = ASSISTX_URL,
        username: str = ASSISTX_USER,
        password: str = ASSISTX_PASS,
    ):
        self.base_url = base_url.rstrip("/")
        self.auth = (username, password)

    def _request(self, method: str, path: str, **kwargs) -> Dict[str, Any]:
        url = f"{self.base_url}{path}"
        kwargs.setdefault("timeout", 30)
        resp = requests.request(method, url, auth=self.auth, **kwargs)
        resp.raise_for_status()
        return resp.json()

    def poll_tasks(self, limit: int = 20) -> List[Dict[str, Any]]:
        caps_param = "&".join(f"capabilities={c}" for c in AGENT_CAPABILITIES)
        result = self._request(
            "GET",
            f"/api/agent/tasks?status=READY&agent_id={AGENT_ID}&limit={limit}&{caps_param}",
        )
        return result.get("items", [])

    def claim_task(self, task_id: str, session_id: str) -> Dict[str, Any] | None:
        try:
            result = self._request(
                "POST",
                f"/api/tasks/{task_id}/claim",
                json={
                    "agent_id": AGENT_ID,
                    "capabilities": AGENT_CAPABILITIES,
                    "session_id": session_id,
                },
            )
            return result if result.get("claimed") else None
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 409:
                logger.info("Task %s already claimed by another agent", task_id)
                return None
            raise

    def get_context(self, task_id: str, query: str) -> Dict[str, Any]:
        try:
            result = self._request(
                "POST",
                "/api/brain/context",
                json={
                    "query": query,
                    "task_id": task_id,
                    "max_items": 20,
                    "include_sources": ["memory", "knowledge", "orchestration"],
                },
            )
            return result.get("context_packet", {})
        except requests.RequestException as e:
            logger.warning("Context lookup failed for task %s: %s", task_id, e)
            return {}

    def heartbeat(
        self,
        task_id: str,
        session_id: str,
        claim_id: str,
        status: str = "RUNNING",
    ) -> None:
        try:
            self._request(
                "POST",
                f"/api/tasks/{task_id}/heartbeat",
                json={
                    "agent_id": AGENT_ID,
                    "status": status,
                    "session_id": session_id,
                    "claim_id": claim_id,
                },
            )
        except requests.RequestException as e:
            logger.warning("Heartbeat failed for task %s: %s", task_id, e)

    def complete_task(
        self,
        task_id: str,
        session_id: str,
        status: str,
        summary: Optional[str] = None,
        result: Optional[Dict[str, Any]] = None,
        claim_id: Optional[str] = None,
    ) -> None:
        self._request(
            "POST",
            f"/api/tasks/{task_id}/complete",
            json={
                "agent_id": AGENT_ID,
                "status": status,
                "summary": summary or "",
                "result": result or {},
                "session_id": session_id,
                "claim_id": claim_id,
            },
        )

    def write_memory(
        self,
        kind: str,
        text: str,
        source: str,
        task_id: Optional[str] = None,
        session_id: Optional[str] = None,
    ) -> str:
        try:
            result = self._request(
                "POST",
                "/api/memory/items",
                json={
                    "kind": kind,
                    "text": text,
                    "source": source,
                    "task_id": task_id,
                    "session_id": session_id,
                },
            )
            return result.get("memory_item_id", "")
        except requests.RequestException as e:
            logger.warning("write_memory failed: %s", e)
            return ""

    def register_session(self, session_id: str, hermes_session_id: str) -> None:
        try:
            self._request(
                "POST",
                f"/api/sessions/{session_id}",
                json={
                    "hermes_session_id": hermes_session_id,
                    "platform": "linux",
                    "metadata": {"agent": AGENT_ID, "source": "hermes-agent-adapter"},
                },
            )
        except requests.RequestException as e:
            logger.warning("register_session failed: %s", e)


# ---------------------------------------------------------------------------
# Hermes execution
# ---------------------------------------------------------------------------
def run_hermes(
    prompt: str,
    timeout: int = HERMES_TIMEOUT,
    model: Optional[str] = None,
    provider: Optional[str] = None,
    toolsets: Optional[str] = None,
    cwd: Optional[str] = None,
) -> Dict[str, Any]:
    cmd = [
        HERMES_BIN,
        "chat",
        "-q", prompt,
        "--quiet",
        "--pass-session-id",
        "--max-turns", "20",
    ]
    if model:
        cmd += ["-m", model]
    if provider:
        cmd += ["--provider", provider]
    env = {**os.environ, "HERMES_ACCEPT_HOOKS": "1"}
    for protected_name in (
        "ASSISTX_IMPROVEMENT_ATTESTATION_SECRET",
        "ASSISTX_IMPROVEMENT_VERIFY_KEYS",
        "ASSISTX_REPOSITORY_ROOTS_JSON",
        "ASSISTX_IMPROVEMENT_WORKTREE_ROOT",
    ):
        env.pop(protected_name, None)
    if toolsets:
        env["HERMES_TOOLSETS"] = toolsets
    logger.info("Running Hermes model=%s (timeout=%ds)", model or HERMES_MODEL, timeout)
    start = time.monotonic()

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
            cwd=cwd,
        )
    except subprocess.TimeoutExpired:
        logger.warning("Hermes timed out after %ds", timeout)
        return {"success": False, "error": "timeout", "output": "", "session_id": None, "elapsed": timeout}
    except FileNotFoundError:
        logger.error("Hermes binary not found at %s", HERMES_BIN)
        return {"success": False, "error": "hermes_binary_not_found", "output": "", "session_id": None, "elapsed": 0.0}

    elapsed = time.monotonic() - start
    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    session_id = None

    for line in stdout.splitlines():
        if "session_id:" in line or "Session ID:" in line:
            parts = line.split(":", 1)
            if len(parts) == 2:
                session_id = parts[1].strip()
                break

    if proc.returncode != 0:
        logger.warning(
            "Hermes exit code %d (elapsed=%.1fs) stderr_tail=%r stdout_tail=%r",
            proc.returncode,
            elapsed,
            (stderr or "")[-400:],
            (stdout or "")[-400:],
        )
        return {
            "success": False,
            "error": f"exit_code_{proc.returncode}",
            "output": stdout,
            "stderr": stderr,
            "session_id": session_id,
            "elapsed": elapsed,
        }

    logger.info("Hermes completed in %.1fs (session=%s)", elapsed, session_id or "N/A")
    return {
        "success": True,
        "output": stdout.strip(),
        "session_id": session_id,
        "elapsed": elapsed,
    }


def run_hermes_delegated(
    prompt: str,
    *,
    timeout: int = HERMES_TIMEOUT,
    model: Optional[str] = None,
    provider: Optional[str] = None,
    return_format: str = HERMES_DELEGATE_RETURN_FORMAT,
    toolsets: Optional[str] = None,
    cwd: Optional[str] = None,
) -> Dict[str, Any]:
    """Solve a task by delegating to a real opencode-cli session via Hermes's
    ``delegate_task`` tool, returning a *machine-usable* result.

    Unlike :func:`run_hermes`, which lets the model decide how to solve the
    task (and returns whatever prose it writes), this forces a thin
    pass-through so the result is programmatically consumable:

      * the ``delegation`` toolset is enabled (appended to the base toolsets),
      * the prompt instructs Hermes to call ``delegate_task`` exactly once with
        ``provider="opencode-cli"``, ``role="leaf"``, ``return_format`` set, and
        the original task as the ``goal``,
      * Hermes is told to relay the delegation result *verbatim* -- no preamble,
        fences, or commentary.

    The child opencode session then returns just the requested value
    (``return_format="verbatim"`` -> the exact token; ``"json"`` -> a single
    object), which is what auto-ingest / auto-assign / auto-router want when a
    task's answer feeds another tool, a comparison, or a parser. This is the
    return-contract pattern documented in the hermes-agent repo
    (AGENTS.md / website/docs/guides/delegation-patterns.md).

    Returns the same dict shape as :func:`run_hermes`.
    """
    if return_format not in ("verbatim", "json", "summary"):
        return_format = "verbatim"
    base = [t.strip() for t in (toolsets or HERMES_TOOLSETS).split(",") if t.strip()]
    if "delegation" not in base:
        base.append("delegation")
    delegation_toolsets = ",".join(base)

    directive = (
        "ROUTING DIRECTIVE (follow exactly): Solve the TASK below by calling the "
        'delegate_task tool exactly once with arguments '
        f'provider="opencode-cli", goal=<the TASK verbatim>, return_format="{return_format}", '
        f'role="leaf", toolsets="{delegation_toolsets}". '
        "When delegate_task returns, output its returned value VERBATIM as your final "
        "answer -- no preamble, no markdown fences, no extra commentary. Do not solve "
        "the task yourself; only delegate and relay the result."
    )
    full_prompt = f"{directive}\n\nTASK:\n{prompt}"

    logger.info("Delegating task to opencode-cli (return_format=%s)", return_format)
    run_kwargs = {"cwd": cwd} if cwd else {}
    return run_hermes(
        full_prompt,
        timeout=timeout,
        model=model,
        provider=provider,
        toolsets=delegation_toolsets,
        **run_kwargs,
    )


def call_self_task_llm(prompt: str, model: str, max_tokens: int = SELFTASK_MAX_TOKENS,
                       timeout: int = 450, *, executor_token: Optional[str] = None) -> Dict[str, Any]:
    """Direct router chat call for background self-tasks.

    Hermes is not used here: small/tiny models are slow and Hermes sends no
    ``max_tokens`` cap, so they generate unbounded and time out. Calling the
    router directly lets us bound output length and avoid the tool-use loops
    that plague tiny models. Returns ``{"success", "output", "error", "elapsed"}``.
    """
    # A service-wide internal token is not a claim-scoped execution grant.
    # Fail *before* preparing an HTTP request or invoking a model when no
    # executor claim exists. The router must STILL verify JWT signature,
    # issuer, expiry and lease/resource status for every actual request.
    # The strict parent's claim stays on its client, never in os.environ.
    # Explicit (including empty) token input cannot fall back to a global
    # credential; the environment path is retained only for a spawned child.
    claim_token = (
        executor_token.strip() if isinstance(executor_token, str)
        else os.getenv("HERMES_EXECUTOR_TOKEN", "").strip()
        if executor_token is None else ""
    )
    if claim_token.count(".") != 2:
        return {
            "success": False, "output": "", "error": "claim_scoped_executor_token_required",
            "elapsed": 0.0,
        }
    try:
        import base64 as _b64
        import binascii as _binascii
        _body = claim_token.split(".")[1]
        _claims = json.loads(_b64.urlsafe_b64decode(
            _body + "=" * (-len(_body) % 4)
        ))
        _allowed = _claims.get("allowed_model_aliases")
        if not isinstance(_allowed, list) or not _allowed or not all(
            isinstance(alias, str) and alias.strip() for alias in _allowed
        ):
            raise ValueError("missing_claim_scoped_model_allowlist")
    except (ValueError, TypeError, AttributeError, UnicodeError, _binascii.Error):
        return {
            "success": False, "output": "", "error": "invalid_executor_claim_scope",
            "elapsed": 0.0,
        }
    if model not in _allowed:
        return {
            "success": False, "output": "", "error": "model_outside_executor_claim_scope",
            "elapsed": 0.0,
        }

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "stream": False,
    }
    start = time.monotonic()
    try:
        # Strict-executor mode: the router validates the claim-scoped JWT on
        # every inference call. Without this header the request is rejected
        # with "executor token must contain three segments".
        # Only the claim-scoped token is forwarded. It is NOT locally trusted:
        # the resource-side router must validate its signature, TTL, ownership,
        # and spend authorization; there is no internal-service fallback.
        headers: Dict[str, str] = {"Authorization": f"Bearer {claim_token}"}
        resp = requests.post(ROUTER_CHAT_URL, json=payload, timeout=timeout, headers=headers)
        elapsed = time.monotonic() - start
        if resp.status_code != 200:
            detail = ""
            try:
                detail = resp.json().get("detail", "")
            except Exception:
                detail = resp.text[:200]
            logger.warning("Self-task LLM HTTP %d: %s", resp.status_code, detail)
            if fleet is not None:
                fleet.record_outcome(model, elapsed, None, success=False)
            return {"success": False, "output": "", "error": f"http_{resp.status_code}", "elapsed": elapsed}
        try:
            data = resp.json()
        except ValueError:
            data = None
        choices = data.get("choices") if isinstance(data, dict) else None
        choice = choices[0] if isinstance(choices, list) and choices else None
        message = choice.get("message") if isinstance(choice, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        finish = choice.get("finish_reason") if isinstance(choice, dict) else None
        # Never substitute private reasoning for a usable final answer.
        final = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip() if isinstance(content, str) else ""
        usage = data.get("usage") if isinstance(data, dict) else None
        ntok = usage.get("completion_tokens") if isinstance(usage, dict) else None
        success = bool(final) and finish == "stop" and "<think>" not in final and "</think>" not in final
        if fleet is not None:
            fleet.record_outcome(model, elapsed, ntok, success=success)
        if not success:
            return {"success": False, "output": "", "error": "incomplete_or_empty_model_generation", "elapsed": elapsed}
        return {"success": True, "output": final, "error": None, "elapsed": elapsed}
    except requests.RequestException as exc:
        elapsed = time.monotonic() - start
        logger.warning("Self-task LLM request failed: %s", exc)
        if fleet is not None:
            fleet.record_outcome(model, elapsed, None, success=False)
        return {"success": False, "output": "", "error": f"request_error:{type(exc).__name__}", "elapsed": elapsed}


# ---------------------------------------------------------------------------
# Self-tasks (background harvesting on the small/bulk models)
# ---------------------------------------------------------------------------
def _self_artifact_present(model: Optional[str], since_ts: Optional[float] = None) -> Tuple[bool, str]:
    """Best-effort: did a knowledge artifact appear after a self-task run?

    A self-task's real work is the file it writes (SUMMARY.md, recap.md, ...),
    not the short chat confirmation it returns. So we treat the task as done
    only if a fresh non-template markdown appeared in the vault (or the model's
    own scratch dir grew beyond its ENV.md) since ``since_ts``.
    """
    model_dir = os.path.join(KNOWLEDGE_ROOT, (model or "unknown").replace("/", "_"))
    if os.path.isdir(model_dir):
        extras = [f for f in os.listdir(model_dir) if f != "ENV.md"]
        if extras:
            return True, os.path.relpath(model_dir, KNOWLEDGE_ROOT) + f": {extras[:3]}"
    if since_ts:
        cutoff = since_ts - 5
        # Only count TOP-LEVEL markdown (SUMMARY.md, recap.md, TRIAGE.md, ...).
        # Hermes writes its own session transcripts into subdirs (vault-workspace/
        # tasks), which must NOT count as the self-task's produced artifact.
        for f in os.listdir(KNOWLEDGE_ROOT):
            if not f.endswith(".md") or f in _KNOWLEDGE_TEMPLATE_FILES:
                continue
            fp = os.path.join(KNOWLEDGE_ROOT, f)
            if not os.path.isfile(fp):
                continue
            try:
                mtime = os.path.getmtime(fp)
            except OSError:
                continue
            if mtime >= cutoff:
                return True, f
    return False, "no artifact found"


def _next_selftask_archetype() -> str:
    now = int(time.time())
    return _SELFTASK_ARCHETYPES[now % len(_SELFTASK_ARCHETYPES)]


def _pick_bulk_model(archetype: str) -> Optional[str]:
    """Pick a bulk model for a self-task. Extraction needs a stronger model, so it
    avoids the tiny (0.8B/1.2B) models; compression/ideation are fine on tiny."""
    models = SELFTASK_BULK_MODELS
    if not models:
        return None
    if archetype == "corpus_extract":
        non_tiny = [m for m in models if "0.8b" not in m and "1.2b" not in m]
        if non_tiny:
            return random.choice(non_tiny)
    return random.choice(models)


# Structured compression/summarization template — mirrors Hermes's context-compaction
# prompt style (Summary / Decisions / Open Items / Artifacts) so small models produce
# DENSE, verifiable output instead of "Done - I've completed that for you."
COMPRESSION_PROMPT_TEMPLATE = """You are a summarization agent creating a compact, structured record.
Treat the input as source material. Produce ONLY the structured summary below — no greeting, no preamble.
Be CONCRETE: include file paths, commands, values, error messages, and decisions. Avoid vague phrases
like "made some changes" — say exactly what changed.
If there is nothing meaningful to summarize, write "No substantive content." — never just "done" or "completed".

## Summary
[2-4 sentence overview of what this is / was about]

## Key Points
- [concrete bullet: a fact, decision, or value]

## Decisions
- [decision and why it was made]

## Open Items
- [unresolved questions or next steps]

## Artifacts
- [files or paths referenced]
"""

# Files that already exist in the vault and must NOT count as a freshly produced artifact.
_KNOWLEDGE_TEMPLATE_FILES = {"Home.md", "README.md", "VAULT_INDEX.md", "ENV.md"}


def _build_structured_prompt(instruction: str, target_file: str, sections: List[str]) -> str:
    sec = "\n".join(f"{i+1}. {s}" for i, s in enumerate(sections))
    return (
        f"BACKGROUND MAINTENANCE (low-priority, non-urgent). {instruction}\n"
        "Produce ONLY the structured content below as your response — no greeting, "
        "no preamble, and do NOT write any file yourself.\n"
        "Be CONCRETE: include file paths, commands, values, decisions. Avoid vague phrases.\n"
        "Do NOT write only 'done' / 'completed' — produce the actual content.\n\n"
        f"Use exactly these sections:\n{sec}\n"
    )


def _gather_knowledge_context(max_chars: int = 2500) -> str:
    """Bounded snapshot of the knowledge vault so small models can summarize
    without needing file/terminal tools (which they misuse and loop on)."""
    chunks: List[str] = []
    total = 0
    if not os.path.isdir(KNOWLEDGE_ROOT):
        return ""
    files: List[str] = []
    for name in os.listdir(KNOWLEDGE_ROOT):
        fp = os.path.join(KNOWLEDGE_ROOT, name)
        if os.path.isfile(fp) and name.endswith((".md", ".txt")) and name not in _KNOWLEDGE_TEMPLATE_FILES:
            files.append(fp)
        elif os.path.isdir(fp):
            for fn in os.listdir(fp):
                sub = os.path.join(fp, fn)
                if os.path.isfile(sub) and fn.endswith((".md", ".txt")):
                    files.append(sub)
    files.sort(key=lambda f: os.path.getmtime(f), reverse=True)
    for fp in files:
        if total >= max_chars:
            break
        try:
            with open(fp, "r", errors="ignore") as fh:
                txt = fh.read()
        except OSError:
            continue
        txt = txt[:1500]
        total += len(txt)
        chunks.append(f"# {os.path.relpath(fp, KNOWLEDGE_ROOT)}\n{txt}")
    return "\n\n".join(chunks)[:max_chars]


def _selftask_prompt(archetype: str, context: str = "") -> str:
    if archetype == "bulk_summarize":
        body = _build_structured_prompt(
            "Summarize the notes and documents under ~/knowledge into a single DENSE recap "
            "of what matters (decisions, open threads, facts).",
            "SUMMARY.md",
            ["Summary", "Key Points", "Decisions", "Open Items", "Artifacts"],
        )
    elif archetype == "session_compress":
        body = _build_structured_prompt(
            "Compress the most recent hermes session transcripts you can locate under ~/knowledge "
            "into a compact context recap that preserves decisions, tool outcomes, and unresolved items.",
            "recap.md",
            ["Active Task", "Completed Actions (numbered: action + file + outcome)",
             "In Progress", "Key Decisions", "Remaining Work"],
        )
    elif archetype == "corpus_extract":
        body = _build_structured_prompt(
            "Extract structured facts (entities, relationships, decisions) from documents under "
            "~/knowledge and append them as bullets.",
            "extracted_facts.md",
            ["Entities", "Relationships", "Decisions"],
        )
    elif archetype == "ideation":
        body = _build_structured_prompt(
            "Brainstorm concrete improvements and next ideas for the local swarm, grounded in the "
            "current ~/knowledge contents.",
            "IDEAS.md",
            ["Ideas (numbered, each with a one-line rationale)", "Top Pick", "Risks"],
        )
    else:  # triage (default)
        body = _build_structured_prompt(
            "Triage the current contents of ~/knowledge.",
            "TRIAGE.md",
            ["Stale", "High-Value", "Suggested Action"],
        )
    if context:
        return body + "\n\n---\nINPUT MATERIAL (already loaded; do NOT open files):\n" + context + "\n---\n"
    return body


# ---------------------------------------------------------------------------
# Concurrent self-task pool (utilise the whole fleet, not just the fast tier)
# ---------------------------------------------------------------------------
# Tracks in-flight self-task threads so run_loop can keep N of them running at
# once. A per-archetype write lock lets the same archetype run twice without
# clobbering its artifact file (last writer wins, which is fine for harvesting).
_SELFTASK_ACTIVE: "dict[threading.Thread, str]" = {}
_SELFTASK_ACTIVE_LOCK = threading.Lock()
_SELFTASK_WRITE_LOCKS = {a: threading.Lock() for a in _SELFTASK_ARCHETYPES}


def _selftask_worker(assistx: "AssistXClient", archetype: str) -> None:
    try:
        process_self_task(assistx, archetype=archetype)
    except Exception as e:  # never let a worker kill the pool
        logger.exception("Self-task %s error: %s", archetype, e)
    finally:
        with _SELFTASK_ACTIVE_LOCK:
            _SELFTASK_ACTIVE.pop(threading.current_thread(), None)


def _launch_selftasks(assistx: "AssistXClient", max_n: int) -> int:
    """Launch up to ``max_n`` self-tasks on distinct archetypes, respecting the
    concurrency cap. Returns how many were actually started.

    Concurrency is also clamped to the number of *healthy* nodes: when part of
    the fleet is down/crashed, we fire fewer background tasks so the surviving
    nodes aren't overloaded (the laptops crashed from exactly this)."""
    healthy = fleet.healthy_node_count() if fleet is not None else SELFTASK_CONCURRENCY
    effective_cap = max(1, min(max_n, SELFTASK_CONCURRENCY, healthy))
    with _SELFTASK_ACTIVE_LOCK:
        running = set(_SELFTASK_ACTIVE.values())
        slots = max(0, effective_cap - len(_SELFTASK_ACTIVE))
    if slots <= 0:
        return 0
    free = [a for a in _SELFTASK_ARCHETYPES if a not in running]
    # If we still have slots after exhausting distinct archetypes, allow repeats
    # (the per-archetype write lock serialises same-archetype file writes, so two
    # runs of the same archetype just write the same artifact last-wins). This is
    # what lets concurrency exceed the archetype count and spill onto big nodes.
    i = 0
    while len(free) < slots:
        free.append(_SELFTASK_ARCHETYPES[i % len(_SELFTASK_ARCHETYPES)])
        i += 1
    launched = 0
    for arch in free[:slots]:
        t = threading.Thread(
            target=_selftask_worker, args=(assistx, arch),
            name=f"selftask-{arch}", daemon=True,
        )
        with _SELFTASK_ACTIVE_LOCK:
            _SELFTASK_ACTIVE[t] = arch
        t.start()
        launched += 1
    return launched


def process_self_task(assistx: AssistXClient, archetype: Optional[str] = None) -> None:
    arch = archetype or _next_selftask_archetype()
    # Background self-tasks are latency-tolerant, so route across the WHOLE live
    # fleet (not a static list) -- this is what puts slow-but-usable nodes like
    # beelink's 9B or destroyer's MoE to work on summarise/extract instead of
    # leaving them idle. corpus_extract needs a stronger model (>=3B).
    model, target_model = None, None
    if fleet is not None:
        # Background self-tasks are latency-tolerant, so route across the WHOLE
        # live fleet -- this is what puts every node to work (slow-but-usable
        # machines like beelink's 9B or destroyer's MoE earn summarise/extract
        # instead of sitting idle, and the fleet's load-spreading shares work
        # across all capable nodes like worker bees). The optional
        # HERMES_SELFTASK_BULK_MODELS list is only a fallback when the fleet
        # can't be reached. corpus_extract needs a stronger model (>=3B).
        pool = fleet.list_models()
        # Map each self-task archetype to an lms benchmark task family so the
        # fleet's value layer (benchmarked capability + hardware fit) scores it
        # correctly. Falls back to an inferred family when no benchmark data exists.
        _SELFTASK_FAMILY = {
            "bulk_summarize": "structured_output",
            "session_compress": "structured_output",
            "corpus_extract": "structured_output",
            "ideation": "agent_planning",
            "triage": "structured_output",
        }
        task = {
            "min_params": 3.0 if arch == "corpus_extract" else 0.8,
            "latency_tolerance": 0.95,
            "quality_need": 0.35,
            "task_family": _SELFTASK_FAMILY.get(arch, "structured_output"),
        }
        model, target_model = fleet.select_any(pool, task=task, selftask=True)
    if not target_model:
        model = _pick_bulk_model(arch)
        target_model = model
    if not target_model:
        logger.info("No live model for self-task %s; skipping", arch)
        return
    logger.info("Self-task %s on model %s (resolved %s)", arch, target_model, model)
    # Track per-node self-task load so the fleet's per-node cap holds (the overload
    # backstop that keeps a single small laptop from being hammered by N concurrent
    # background tasks). Only meaningful for fleet-routed (lmstudio-*) models.
    _st_node = target_model if (target_model and target_model.startswith("lmstudio-")) else None
    if _st_node:
        try:
            fleet._mark_selftask_dispatched(fleet._node_of(_st_node))
        except Exception:
            _st_node = None
    # Prefer semantic retrieval (relevant chunks) over a blind snapshot; fall back
    # to the bounded snapshot if the embed model is unavailable.
    context = ""
    if swarm_memory is not None:
        context = swarm_memory.vault_semantic_context(
            _SELFTASK_QUERIES.get(arch, arch), k=4, fallback=""
        )
    if not context:
        context = _gather_knowledge_context()
    prompt = _selftask_prompt(arch, context)
    target_rel = _SELFTASK_TARGETS.get(arch, "SELFTASK.md")
    target_path = os.path.join(KNOWLEDGE_ROOT, target_rel)
    run_start = time.time()
    # Direct router call (no Hermes): small/tiny models are slow and Hermes sends
    # no max_tokens cap (unbounded generation -> timeout) and misuses file tools.
    # The adapter injects the vault context, caps output tokens, and persists the
    # returned text itself.
    result = call_self_task_llm(prompt, target_model, max_tokens=SELFTASK_MAX_TOKENS, timeout=SELFTASK_TIMEOUT)
    if _st_node:
        try:
            fleet._mark_selftask_done(fleet._node_of(_st_node))
        except Exception:
            pass
    # Small/tiny models are unreliable at writing files via tools, so the adapter
    # persists the returned text itself. Success = hermes ok AND non-trivial text
    # was produced AND we wrote it to the artifact path.
    output = (result.get("output") or "").strip()
    non_trivial = bool(output) and not is_trivial_output(output)
    artifact_present = False
    if non_trivial:
        # Serialise writes per archetype so two concurrent runs of the same
        # archetype can't clobber each other's artifact file.
        with _SELFTASK_WRITE_LOCKS.get(arch, threading.Lock()):
            try:
                os.makedirs(os.path.dirname(target_path), exist_ok=True)
                with open(target_path, "w") as fh:
                    fh.write(output + "\n")
                artifact_present = True
            except OSError as exc:
                logger.error("Self-task %s failed to write %s: %s", arch, target_path, exc)
    actual_success = bool(result["success"]) and artifact_present
    record_task_eval(model, f"self:{arch}", actual_success, result.get("elapsed", 0), error=result.get("error"))
    logger.info("Self-task %s -> success=%s artifact=%s", arch, actual_success, artifact_present)


# ---------------------------------------------------------------------------
# Real task processing (routed + evaluated)
# ---------------------------------------------------------------------------
class ClaimSnapshotError(ValueError):
    """Refuse execution when a successful claim lacks source-owned task proof."""


def _claimed_payload(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Parse only the authoritative claimed record; never use the poll payload.

    JSON anomalies cannot be downgraded to an empty dictionary before model or
    repository execution. This is a source-snapshot check, not a substitute for
    a resource-owned effect fence or independently verified signer.
    """
    if "payload_json" in snapshot:
        raw = snapshot["payload_json"]
    elif "payload" in snapshot:
        raw = snapshot["payload"]
    else:
        raise ClaimSnapshotError("CLAIMED_PAYLOAD_MISSING")

    def no_duplicates(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate field")
            result[key] = value
        return result

    def no_nonfinite(_value):
        raise ValueError("nonfinite JSON number")

    if isinstance(raw, str):
        try:
            size = len(raw.encode("utf-8"))
        except UnicodeError as exc:
            raise ClaimSnapshotError("CLAIMED_PAYLOAD_INVALID") from exc
        if not raw.strip() or size > 65536:
            raise ClaimSnapshotError("CLAIMED_PAYLOAD_INVALID")
        try:
            payload = json.loads(
                raw, object_pairs_hook=no_duplicates, parse_constant=no_nonfinite,
            )
        except (ValueError, RecursionError) as exc:
            raise ClaimSnapshotError("CLAIMED_PAYLOAD_INVALID") from exc
    elif isinstance(raw, dict):
        payload = raw
    else:
        raise ClaimSnapshotError("CLAIMED_PAYLOAD_INVALID")

    if not isinstance(payload, dict):
        raise ClaimSnapshotError("CLAIMED_PAYLOAD_INVALID")
    try:
        frozen = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
        )
    except (TypeError, ValueError, RecursionError) as exc:
        raise ClaimSnapshotError("CLAIMED_PAYLOAD_INVALID") from exc
    if len(frozen.encode("utf-8")) > 65536:
        raise ClaimSnapshotError("CLAIMED_PAYLOAD_INVALID")
    # This round-trip freezes the nested payload against subsequent source-map
    # mutations and makes the two legacy payload access paths consistent.
    payload = json.loads(frozen)
    if "execution_contract" in payload and not isinstance(
        payload["execution_contract"], dict,
    ):
        raise ClaimSnapshotError("CLAIMED_CONTRACT_INVALID")
    if "learned_failure_reasons" in payload and not isinstance(
        payload["learned_failure_reasons"], list,
    ):
        raise ClaimSnapshotError("CLAIMED_LESSONS_INVALID")
    return payload


def _authoritative_claimed_task(
    claim: Dict[str, Any], *, task_id: str, session_id: str,
) -> tuple[Dict[str, Any], Dict[str, Any], str]:
    """Require matching current claim identity before any executor-side effect."""
    if not isinstance(claim, dict) or claim.get("claimed") is not True:
        raise ClaimSnapshotError("CLAIM_NOT_ACCEPTED")
    source = claim.get("task")
    if not isinstance(source, dict) or source.get("id") != task_id:
        raise ClaimSnapshotError("CLAIM_TASK_ID_MISMATCH")
    if str(source.get("status") or "").upper() not in {"CLAIMED", "RUNNING"}:
        raise ClaimSnapshotError("CLAIM_STATUS_INVALID")
    claim_id = source.get("claim_id")
    if not isinstance(claim_id, str) or not claim_id.strip():
        raise ClaimSnapshotError("CLAIM_ID_MISSING")
    if claim.get("claim_id") is not None and claim["claim_id"] != claim_id:
        raise ClaimSnapshotError("CLAIM_ID_MISMATCH")
    if source.get("claimed_by") != AGENT_ID:
        raise ClaimSnapshotError("CLAIM_AGENT_MISMATCH")
    if source.get("agent_session_id") != session_id:
        raise ClaimSnapshotError("CLAIM_SESSION_MISMATCH")
    lease_until = source.get("lease_expires_at_ts")
    if type(lease_until) is not int or lease_until <= int(time.time() * 1000):
        raise ClaimSnapshotError("CLAIM_LEASE_EXPIRED")
    attempt = source.get("execution_attempt")
    if type(attempt) is not int or attempt < 1:
        raise ClaimSnapshotError("CLAIM_ATTEMPT_INVALID")
    payload = _claimed_payload(source)
    claimed = dict(source)
    claimed["payload"] = payload
    claimed["payload_json"] = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), allow_nan=False,
    )
    return claimed, payload, claim_id


def process_task(assistx: AssistXClient, task: Dict[str, Any]) -> None:
    task_id = task.get("id")
    if not isinstance(task_id, str) or not task_id:
        raise ClaimSnapshotError("POLL_TASK_ID_INVALID")

    session_id = uuid.uuid4().hex
    claim = assistx.claim_task(task_id, session_id)
    if not claim:
        return

    # Discard the polled task. Every instruction below is derived from the
    # authoritative claimed snapshot, including repo work and completion.
    task, payload, claim_id = _authoritative_claimed_task(
        claim, task_id=task_id, session_id=session_id,
    )
    title = task.get("title") or task.get("kind") or f"Task {task_id}"
    description = (
        task.get("description")
        or task.get("text")
        or payload.get("prompt")
        or ""
    )
    logger.info("Processing claimed task %s", task_id)

    context = assistx.get_context(task_id, title)
    context_refs = context.get("references", []) if isinstance(context, dict) else []
    context_text = ""
    if context_refs:
        snippets = []
        for ref in context_refs[:10]:
            snippet = ref.get("snippet", "")
            if snippet:
                snippets.append(f"- {snippet[:200]}")
        if snippets:
            context_text = "Relevant context:\n" + "\n".join(snippets)

    work_packet = build_work_packet(
        task,
        learned_lessons=payload.get("learned_failure_reasons") or [],
    )
    tier = (
        str(payload["execution_contract"].get("recommended_tier"))
        if work_packet
        else classify_model_tier(task, payload)
    )
    requested_model = str(payload.get("model") or "").strip()
    model = requested_model or select_tier_model(tier, seed=task_id)
    category = task_category(task, payload)
    # A denied workspace cannot be treated as optional: verify confinement
    # before worktree creation, model dispatch, or any repository effect.
    workspace = ensure_model_env(model)
    if not workspace:
        raise UnsafeModelWorkspace("model_workspace_unavailable")
    repository_state = (
        prepare_repository(
            payload["execution_contract"],
            task_id=str(task_id),
            execution_attempt=int(task.get("execution_attempt") or 0),
        )
        if work_packet
        else None
    )

    if work_packet:
        prompt = (
            f"{get_model_prompt(model)}\n\n"
            "You are executing a bounded repository improvement. Follow this work "
            "packet literally and do not expand its scope:\n"
            f"{json.dumps(work_packet, ensure_ascii=False, indent=2)}\n\n"
            "Use the tool recipe in order. Your final response MUST be only one JSON "
            "object matching completion_envelope. If a step fails, still return the "
            "envelope with the real non-zero return code; never claim success."
        )
    elif tier == "compress-tiny":
        prompt = (
            f"Task: {title}\n\n"
            f"Description: {description}\n\n"
            f"{context_text}"
            f"{get_model_prompt(model)}\n\n"
            "This is a compression / summarization task. Produce a DENSE, structured record "
            "of the above using exactly these sections:\n"
            f"{COMPRESSION_PROMPT_TEMPLATE}"
        )
    else:
        prompt = (
            f"Task: {title}\n\n"
            f"Description: {description}\n\n"
            f"{context_text}"
            f"{get_model_prompt(model)}\n\n"
            "Please complete this task. Provide your response with:\n"
            "1. A brief summary of what you did\n"
            "2. Any important findings or decisions\n"
            "3. The final result or output"
        )

    assistx.heartbeat(task_id, session_id, claim_id)

    start = time.monotonic()
    execution_kwargs = (
        {"cwd": repository_state["root"]}
        if work_packet and repository_state.get("ok")
        else {}
    )
    if work_packet and not repository_state.get("ok"):
        result = {
            "success": False,
            "error": repository_state.get("reason"),
            "output": "",
            "session_id": None,
            "elapsed": 0.0,
        }
    elif tier in ("compress-tiny", "cpu-micro"):
        # Tiny models must NOT run interactive Hermes sessions (they can't drive
        # tools reliably, and burn leases looping). They still do summarize /
        # compress / review work, but via a direct bounded router call (no Hermes)
        # -- exactly the path self-tasks use. This keeps 0.8B/1.2B productive
        # without putting them in agentic sessions.
        result = call_self_task_llm(
            prompt, model, max_tokens=SELFTASK_MAX_TOKENS, timeout=HERMES_TIMEOUT
        )
    elif HERMES_DELEGATE_OPENCODE_TIERS and tier in HERMES_DELEGATE_OPENCODE_TIERS:
        # This tier is solved by delegating to a real opencode-cli session via
        # Hermes's delegate_task tool (return contract). The child returns a
        # machine-usable value (verbatim token / json object) instead of prose,
        # so auto-ingest / auto-assign / auto-router can consume the answer
        # directly. See run_hermes_delegated().
        result = run_hermes_delegated(
            prompt,
            timeout=HERMES_TIMEOUT,
            model=model,
            provider=HERMES_PROVIDER,
            return_format=HERMES_DELEGATE_RETURN_FORMAT,
            toolsets=(
                "terminal,file,code_execution"
                if work_packet
                else HERMES_TOOLSETS
            ),
            **execution_kwargs,
        )
    else:
        result = run_hermes(
            prompt,
            timeout=HERMES_TIMEOUT,
            model=model,
            provider=HERMES_PROVIDER,
            toolsets=(
                "terminal,file,code_execution"
                if work_packet
                else HERMES_TOOLSETS
            ),
            **execution_kwargs,
        )
    elapsed = result.get("elapsed", time.monotonic() - start)

    hermes_session_id = result.get("session_id")
    if hermes_session_id:
        assistx.register_session(session_id, hermes_session_id)

    output = result.get("output", "")
    reported_envelope = extract_completion_envelope(output) if work_packet else None
    completion_envelope = None
    if work_packet:
        try:
            completion_envelope = collect_executor_evidence(
                payload["execution_contract"],
                repository_state,
                reported_envelope,
                executor_id=AGENT_ID,
            )
        finally:
            cleanup_worktree(repository_state)
    signer_key_id = os.getenv(
        "ASSISTX_IMPROVEMENT_ATTESTATION_KEY_ID", ""
    ).strip()
    signer_secret = os.getenv(
        "ASSISTX_IMPROVEMENT_ATTESTATION_SECRET", ""
    ).strip()
    local_verify_keys = (
        {signer_key_id: signer_secret}
        if signer_key_id and signer_secret
        else None
    )
    local_evaluation = (
        evaluate_completion(
            task,
            requested_status="DONE" if result["success"] else "FAILED",
            result={"completion_envelope": completion_envelope},
            verify_keys=local_verify_keys,
        )
        if work_packet
        else None
    )
    trivial = is_trivial_output(output)
    actual_success = (
        bool(result["success"])
        and not trivial
        and (not local_evaluation or local_evaluation["accepted"])
    )
    completion_success = actual_success if work_packet else bool(result["success"])
    if fleet is not None:
        fleet.record_outcome(model, elapsed, max(0, len(result.get("output", "")) // 4), actual_success, tier=tier)
    record_task_eval(model, category, actual_success, elapsed, error=result.get("error"), trivial=trivial)

    if completion_success:
        assistx.write_memory(
            kind="task_result",
            text=output[:2000],
            source=f"hermes:{AGENT_ID}:{model}",
            task_id=task_id,
            session_id=session_id,
        )
        assistx.complete_task(
            task_id=task_id,
            session_id=session_id,
            status="DONE",
            summary=output[:500],
            result={
                "output": output[:50000],
                "elapsed": elapsed,
                "model": model,
                "tier": tier,
                "hermes_session_id": hermes_session_id,
                "completion_envelope": completion_envelope,
            },
            claim_id=claim_id,
        )
        logger.info("Task %s completed successfully on %s/%s", task_id, tier, model)
    else:
        error = result.get("error") or (
            ", ".join(local_evaluation["reasons"])
            if local_evaluation and local_evaluation["reasons"]
            else "trivial or unverifiable output"
        )
        output = result.get("output", "")
        assistx.complete_task(
            task_id=task_id,
            session_id=session_id,
            status="FAILED",
            summary=f"Hermes error: {error}",
            result={
                "error": error,
                "output": output[:50000],
                "stderr": result.get("stderr", ""),
                "elapsed": elapsed,
                "model": model,
                "tier": tier,
                "completion_envelope": completion_envelope,
            },
            claim_id=claim_id,
        )
        logger.info("Task %s failed on %s/%s: %s", task_id, tier, model, error)


# ---------------------------------------------------------------------------
# Loop
# ---------------------------------------------------------------------------
def run_loop(once: bool = False) -> None:
    logger.info(
        "Hermes agent adapter starting (agent=%s, capabilities=%s, poll_interval=%ds, bulk_models=%s)",
        AGENT_ID,
        AGENT_CAPABILITIES,
        POLL_INTERVAL,
        SELFTASK_BULK_MODELS,
    )

    # Start the fleet's background loop immediately: proactive discovery, probing,
    # the /metrics server and periodic FLEET METRICS logging -- so the swarm is
    # measured and load-balanced from the first second, not only after a select().
    if fleet is not None:
        fleet.start()

    assistx = AssistXClient()
    consecutive_empty = 0

    while True:
        try:
            tasks = assistx.poll_tasks(limit=MAX_TASKS_PER_LOOP)

            if not tasks:
                consecutive_empty += 1
                if consecutive_empty >= SELFTASK_INTERVAL and consecutive_empty % SELFTASK_INTERVAL == 0:
                    logger.info("No tasks available (poll %d); self-task pool running", consecutive_empty)
                if SELFTASK_BULK_MODELS:
                    # Pipeline the self-task pool: top up free slots every idle
                    # cycle instead of one batch per SELFTASK_INTERVAL. This keeps
                    # the whole fleet saturated (worker-bee utilisation) so no node
                    # -- e.g. a slower 3B like beelink -- sits idle between batches.
                    # _launch_selftasks only fills free slots (respects the cap).
                    launched = _launch_selftasks(assistx, SELFTASK_CONCURRENCY)
                    if launched:
                        logger.info("Topped up %d self-task(s)", launched)
            else:
                consecutive_empty = 0
                logger.info("Found %d available task(s)", len(tasks))

            for task in tasks:
                try:
                    process_task(assistx, task)
                except requests.HTTPError as e:
                    logger.error("API error on task %s: %s", task.get("id"), e)
                except Exception as e:
                    logger.exception("Unexpected error processing task %s: %s", task.get("id"), e)

            if once:
                logger.info("Single run complete")
                return

            time.sleep(POLL_INTERVAL)

        except requests.ConnectionError:
            logger.warning("Cannot connect to AssistX at %s (retry in %ds)", ASSISTX_URL, POLL_INTERVAL)
            if once:
                return
            time.sleep(POLL_INTERVAL)
        except KeyboardInterrupt:
            logger.info("Shutting down")
            return
        except Exception as e:
            logger.exception("Poll loop error: %s", e)
            if once:
                raise
            time.sleep(POLL_INTERVAL * 2)


def main() -> None:
    logging.basicConfig(
        level=getattr(logging, os.getenv("HERMES_LOG_LEVEL", "INFO")),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    once = "--once" in sys.argv
    run_loop(once=once)


if __name__ == "__main__":
    main()
