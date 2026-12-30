"""Owner-scoped native harness turns. No credential creation or direct inference.

The graph Task writer supplies durable idempotency. A sealed payload binds the
owner, native turn, transcript and exact physical target. The executor must
recheck that binding against its current projection before any claim/effect.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time

from .core_endpoint_harnesses import resolve_projected_endpoint
from .mobile_harness_targets import resolve_mobile_harness_target
from .owner_identity import canonical_identity, scoped_key

KIND = "native_harness_turn"
CAPABILITIES = ["llm", KIND]
_MAX_WIRE = 65536
_FIELDS = {"turn_id", "conversation_id", "model_handle", "target_handle", "messages"}
_ID = re.compile(r"[0-9a-f]{32}")


class TurnConflict(ValueError):
    pass


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _seal(owner, payload, secret):
    if not isinstance(secret, str) or len(secret.strip()) < 32:
        raise ValueError("turn seal unavailable")
    return hmac.new(secret.strip().encode(), b"assistx-native-harness-turn-v1\0" +
                    _canonical([canonical_identity(owner), payload]), hashlib.sha256).hexdigest()


def validate_wire(wire):
    if type(wire) is not dict or set(wire) != _FIELDS:
        raise ValueError("invalid native turn")
    for key, pattern in (("turn_id", _ID), ("conversation_id", _ID),
                         ("model_handle", re.compile(r"model:v1:[0-9a-f]{32}")),
                         ("target_handle", re.compile(r"target:v1:[0-9a-f]{32}"))):
        if not isinstance(wire[key], str) or not pattern.fullmatch(wire[key]):
            raise ValueError("invalid native turn identity")
    rows = wire["messages"]
    if type(rows) is not list or not 1 <= len(rows) <= 32:
        raise ValueError("invalid native transcript")
    for row in rows:
        if (type(row) is not dict or set(row) != {"role", "content"}
                or row["role"] not in ("user", "assistant")
                or not isinstance(row["content"], str) or not row["content"].strip()):
            raise ValueError("invalid native transcript")
    if rows[-1]["role"] != "user" or len(_canonical(wire)) > _MAX_WIRE:
        raise ValueError("invalid native transcript budget")
    return json.loads(_canonical(wire))


def turn_key(owner, turn_id):
    if not isinstance(turn_id, str) or not _ID.fullmatch(turn_id):
        raise ValueError("invalid native turn identity")
    return scoped_key(canonical_identity(owner), "native-harness-turn:v1:" + turn_id)


def _binding(ep, generation):
    return {"alias": ep.alias, "node_id": ep.policy.node_id,
            "runtime_id": ep.runtime_id, "model_instance_id": ep.model_instance_id,
            "artifact_fingerprint": ep.artifact_fingerprint,
            "generation": generation, "profile": ep.policy.profile}


def prepare_payload(wire, *, owner, projection, secret):
    wire = validate_wire(wire)
    if projection.get("schema_version") != "2":
        raise ValueError("canonical projection required")
    target = resolve_mobile_harness_target(projection, model_handle=wire["model_handle"],
                                           target_handle=wire["target_handle"], handle_secret=secret)
    payload = {"model": target.endpoint.alias, "allowed_model_aliases": [target.endpoint.alias],
               "messages": wire["messages"],
               "native_harness_turn": {"turn_id": wire["turn_id"], "conversation_id": wire["conversation_id"],
                   "model_handle": wire["model_handle"], "target_handle": wire["target_handle"],
                   "binding": _binding(target.endpoint, target.generation)}}
    return {**payload, "native_harness_seal": _seal(owner, payload, secret)}


def task_payload(task, *, owner, secret, agent_id):
    """Authenticate the stored immutable task, not a client-supplied owner."""
    owner = canonical_identity(owner)
    if (type(task) is not dict or task.get("kind") != KIND
            or any(task.get(k) != v for k, v in owner.items())
            or task.get("target_agent_id") != agent_id
            or task.get("required_capabilities") != CAPABILITIES):
        raise ValueError("native task scope mismatch")
    payload = json.loads(task["payload_json"])
    if type(payload) is not dict or set(payload) != {
        "model", "allowed_model_aliases", "messages", "native_harness_turn", "native_harness_seal"
    }:
        raise ValueError("native task payload mismatch")
    supplied = payload["native_harness_seal"]
    unsigned = {k: v for k, v in payload.items() if k != "native_harness_seal"}
    if not isinstance(supplied, str) or not hmac.compare_digest(supplied, _seal(owner, unsigned, secret)):
        raise ValueError("native task seal mismatch")
    info = payload["native_harness_turn"]
    if type(info) is not dict or set(info) != _FIELDS - {"messages"} | {"binding"}:
        raise ValueError("native task metadata mismatch")
    wire = validate_wire({**{k: info[k] for k in _FIELDS - {"messages"}},
                          "messages": payload["messages"]})
    if task.get("owner_idempotency_key") != turn_key(owner, wire["turn_id"]):
        raise ValueError("native task idempotency mismatch")
    if payload["allowed_model_aliases"] != [payload["model"]] or info["binding"]["alias"] != payload["model"]:
        raise ValueError("native task alias mismatch")
    return payload, wire


def verify_projected_task(task, *, projection, secret, agent_id, before_claim):
    """Revalidate immediately before claim and at the execution boundary."""
    payload, _ = task_payload(task, owner=canonical_identity(task), secret=secret, agent_id=agent_id)
    attempt = task.get("execution_attempt", 0)
    if type(attempt) is not int or attempt != (0 if before_claim else 1):
        raise ValueError("native turn cannot be replayed")
    ep = resolve_projected_endpoint(projection, payload["model"])
    if payload["native_harness_turn"]["binding"] != _binding(ep, projection.generation):
        raise ValueError("native target changed since submission")
    rows = [(p, m) for p in projection.providers if isinstance(p, dict)
            and p.get("enabled", True) is True
            for m in p.get("models", ()) if isinstance(m, dict) and m.get("alias") == ep.alias]
    if len(rows) != 1 or not (rows[0][0].get("allow_agent_runtime") is True
                             or rows[0][1].get("allow_agent_runtime") is True):
        raise ValueError("native target no longer agent eligible")
    return payload


def _lookup(neo, owner, turn_id):
    key = turn_key(owner, turn_id)
    with neo._session() as session:
        rows = list(session.run("MATCH (t:Task {owner_idempotency_key:$key}) RETURN t LIMIT 2", {"key": key}))
    if len(rows) > 1:
        raise ValueError("ambiguous native turn")
    return dict(rows[0]["t"]) if rows else None


def _public_state(task, *, owner, secret, agent_id):
    payload, wire = task_payload(task, owner=owner, secret=secret, agent_id=agent_id)
    status = task.get("status")
    attempt = task.get("execution_attempt", 0)
    if type(attempt) is not int or attempt < 0:
        raise ValueError("invalid native attempt state")
    state = "unconfirmed"
    if status == "READY" and attempt == 0:
        state = "queued"
    elif (status in ("CLAIMED", "RUNNING") and attempt == 1
          and type(task.get("lease_expires_at_ts")) is int
          and task["lease_expires_at_ts"] > int(time.time() * 1000)):
        state = "running"
    elif status == "CANCELLED" and attempt == 0:
        state = "cancelled"
    # DONE alone is not a delivery receipt; the separate graph reader must reconcile it.
    return {"turn_id": wire["turn_id"], "conversation_id": wire["conversation_id"],
            "model_handle": wire["model_handle"], "target_handle": wire["target_handle"],
            "state": state}


def _observed_state(neo, task, *, owner, secret, agent_id):
    state = _public_state(task, owner=owner, secret=secret, agent_id=agent_id)
    if task.get("status") == "DONE":
        from .mobile_harness_delivery import terminal_delivery
        delivery = terminal_delivery(neo, task=task, owner=owner, secret=secret, agent_id=agent_id)
        if delivery is not None:
            state = {**state, "state": "completed", "delivery": delivery}
    return state


def observe_turn(neo, *, owner, turn_id, secret, agent_id):
    task = _lookup(neo, owner, turn_id)
    return None if task is None else _observed_state(neo, task, owner=owner, secret=secret, agent_id=agent_id)


def submit_turn(neo, *, owner, wire, projection_loader, secret, agent_id, authorize):
    """Use the existing graph create-only owner writer; no physical effect here.

    An ambiguous write is not retried here. The caller observes by turn ID.
    The same ID with a different transcript or target is a conflict.
    """
    wire = validate_wire(wire)
    owner = canonical_identity(owner)
    if authorize() != owner:
        raise PermissionError("native owner revoked")
    prior = _lookup(neo, owner, wire["turn_id"])
    if prior is None:
        payload = prepare_payload(wire, owner=owner, projection=projection_loader(), secret=secret)
        if authorize() != owner:
            raise PermissionError("native owner revoked")
        neo.create_owned_task(title="Native selected-model chat turn", task_type=KIND,
            status="READY", kind=KIND, required_capabilities=list(CAPABILITIES),
            target_agent_id=agent_id, priority="interactive", payload=payload,
            idempotency_key="native-harness-turn:v1:" + wire["turn_id"],
            preemptible=False, max_migrations=0, owner=owner)
        prior = _lookup(neo, owner, wire["turn_id"])
        if prior is None:
            raise ValueError("native turn acknowledgement unavailable")
    _, stored = task_payload(prior, owner=owner, secret=secret, agent_id=agent_id)
    if stored != wire:
        raise TurnConflict("native turn already exists with different content")
    if authorize() != owner:
        raise PermissionError("native owner revoked")
    return _observed_state(neo, prior, owner=owner, secret=secret, agent_id=agent_id)
