#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import ipaddress
import json
import os
import pathlib
import re
import sys
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import yaml
from neo4j import GraphDatabase

# This module is also loaded by review/CI using importlib's file-spec API.
# Resolve the reviewed sibling verifier explicitly rather than importing an
# arbitrary same-named module from the caller's Python sys.path.
_THIS_SCRIPT = pathlib.Path(__file__)
if _THIS_SCRIPT.name != "approve-runtime-projection.py" or _THIS_SCRIPT.is_symlink():
    raise RuntimeError("owner approval publisher must be the reviewed script")
_THIS_SCRIPT = _THIS_SCRIPT.resolve(strict=True)
_VERIFIER_PATH = _THIS_SCRIPT.with_name("runtime_owner_approval_receipt.py")
if _VERIFIER_PATH.is_symlink():
    raise RuntimeError("owner approval verifier must not be a symlink")
_VERIFIER_SPEC = importlib.util.spec_from_file_location(
    "_assistx_independent_owner_approval_verifier", _VERIFIER_PATH.resolve(strict=True)
)
if _VERIFIER_SPEC is None or _VERIFIER_SPEC.loader is None:
    raise RuntimeError("owner approval verifier is unavailable")
_VERIFIER = importlib.util.module_from_spec(_VERIFIER_SPEC)
_VERIFIER_SPEC.loader.exec_module(_VERIFIER)
load_root_owned_key = _VERIFIER.load_root_owned_key
read_receipt = _VERIFIER.read_receipt
verify_receipt = _VERIFIER.verify_receipt


_TAILSCALE = ipaddress.ip_network("100.64.0.0/10")
_UNKNOWN = {"", "unknown", "unresolved", "none", "null", "replace-me"}
_ALLOWED_TRANSPORTS = {"lan", "tailscale", "loopback", "host_gateway", "local_dns"}
_ALLOWED_RUNTIME_KINDS = {
    "lmstudio",
    "lm_studio",
    "llama_cpp",
    "llamacpp",
    "vllm",
    "sglang",
    "strata",
    "openai_compatible",
}


@dataclass(frozen=True)
class ValidatedManifest:
    payload: dict[str, Any]
    checksum: str


def _known(value: Any) -> bool:
    text = str(value or "").strip().lower()
    return bool(text) and text not in _UNKNOWN and not text.startswith("replace-")


def _private_url(value: Any) -> bool:
    parsed = urlparse(str(value or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    if host in {"localhost", "host.docker.internal", "gateway.docker.internal"}:
        return True
    if host.endswith((".lan", ".local", ".internal", ".ts.net")):
        return True
    if "." not in host and ":" not in host:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return bool(
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address in _TAILSCALE
    )


# The roster is an independently supplied *coverage guard*, NOT authorization.
# Operator identity, physical evidence and signed admission are checked elsewhere.
def load_required_node_roster(path: pathlib.Path | None) -> dict[str, Any]:
    if path is None:
        raise ValueError("explicit --required-nodes-file is mandatory for apply")
    if path.is_symlink() or not path.is_file():
        raise ValueError("required-node roster must be a regular non-symlinked file")
    mode = path.stat().st_mode
    if mode & 0o022:
        raise ValueError("required-node roster must not be group/world writable")
    if path.stat().st_size > 16384:
        raise ValueError("required-node roster exceeds 16 KiB")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise ValueError("invalid required-node roster JSON") from exc
    if not isinstance(payload, dict) or set(payload) != {
        "schema_version", "generation", "expected_current_generation",
        "approval_id", "node_ids"
    }:
        raise ValueError("required-node roster schema is invalid")
    if type(payload["schema_version"]) is not int or payload["schema_version"] != 1:
        raise ValueError("required-node roster schema_version must be 1")
    for field in ("generation", "expected_current_generation"):
        value = payload[field]
        if type(value) is not int or value < 0 or value >= 2**63:
            raise ValueError(f"required-node roster {field} is invalid")
    if payload["generation"] != payload["expected_current_generation"] + 1:
        raise ValueError("required-node roster generation must advance by one")
    if not isinstance(payload["approval_id"], str) or not _known(payload["approval_id"]):
        raise ValueError("required-node roster approval_id is invalid")
    nodes = payload["node_ids"]
    if not isinstance(nodes, list) or not 2 <= len(nodes) <= 64:
        raise ValueError("required-node roster must cover 2-64 distinct nodes")
    if any(not isinstance(node, str) or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", node
    ) for node in nodes) or len(set(nodes)) != len(nodes):
        raise ValueError("required-node roster has invalid or duplicate node IDs")
    return payload


def validate_required_node_coverage(
    manifest: dict[str, Any], roster: dict[str, Any] | None
) -> None:
    """Fail BEFORE any graph writes if a manifest omits an independently listed node."""
    if not isinstance(roster, dict):
        raise ValueError("missing independent required-node roster")
    if manifest.get("generation") != roster.get("generation") or (
        manifest.get("expected_current_generation")
        != roster.get("expected_current_generation")
    ) or manifest.get("approval_id") != roster.get("approval_id"):
        raise ValueError("required-node roster and manifest identity differ")
    runtimes = manifest.get("runtimes")
    if not isinstance(runtimes, list):
        raise ValueError("manifest runtime list missing")
    ids = [r.get("node_id") for r in runtimes if isinstance(r, dict)]
    expected = roster.get("node_ids")
    if len(ids) != len(runtimes) or any(not isinstance(x, str) for x in ids) or (
        not isinstance(expected, list) or not 2 <= len(expected) <= 64
    ) or any(not isinstance(x, str) for x in expected) or (
        len(ids) != len(set(ids))
    ) or set(ids) != set(expected):
        raise ValueError("manifest does not exactly cover independent required-node roster")

def _canonical(payload: dict[str, Any]) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()


def validate_manifest(payload: dict[str, Any]) -> ValidatedManifest:
    failures: list[str] = []
    if int(payload.get("schema_version") or 0) != 1:
        failures.append("schema_version must equal 1")
    try:
        generation = int(payload.get("generation") or 0)
        expected_generation = int(payload.get("expected_current_generation") or 0)
        ttl_seconds = int(payload.get("ttl_seconds") or 0)
    except (TypeError, ValueError):
        generation = 0
        expected_generation = -1
        ttl_seconds = 0
        failures.append("generation, expected_current_generation, and ttl_seconds must be integers")
    if generation <= 0:
        failures.append("generation must be positive")
    if expected_generation < 0:
        failures.append("expected_current_generation must be zero or positive")
    if generation != expected_generation + 1:
        failures.append("generation must be exactly expected_current_generation + 1")
    if ttl_seconds < 30 or ttl_seconds > 900:
        failures.append("ttl_seconds must be between 30 and 900")
    for field in ("revision", "approved_by", "approval_id"):
        if not _known(payload.get(field)):
            failures.append(f"{field} must contain operator-reviewed evidence")

    require_dual_path = bool(payload.get("require_lan_and_tailscale", True))
    runtimes = payload.get("runtimes")
    if not isinstance(runtimes, list) or not runtimes:
        failures.append("runtimes must contain at least one runtime")
        runtimes = []

    runtime_ids: set[str] = set()
    model_instance_ids: set[str] = set()
    for index, runtime in enumerate(runtimes):
        label = f"runtimes[{index}]"
        if not isinstance(runtime, dict):
            failures.append(f"{label} must be a mapping")
            continue
        runtime_id = str(runtime.get("runtime_instance_id") or "").strip()
        node_id = str(runtime.get("node_id") or "").strip()
        runtime_kind = str(runtime.get("runtime_kind") or "").strip().lower()
        runtime_version = runtime.get("runtime_version")
        process_id = runtime.get("process_id")
        for field, value in (
            ("runtime_instance_id", runtime_id),
            ("node_id", node_id),
            ("runtime_kind", runtime_kind),
            ("runtime_version", runtime_version),
            ("process_id", process_id),
        ):
            if not _known(value):
                failures.append(f"{label}.{field} must be resolved")
        if runtime_kind not in _ALLOWED_RUNTIME_KINDS:
            failures.append(f"{label}.runtime_kind is unsupported: {runtime_kind!r}")
        if runtime_id in runtime_ids:
            failures.append(f"duplicate runtime_instance_id {runtime_id!r}")
        runtime_ids.add(runtime_id)

        capacity = runtime.get("capacity")
        if not isinstance(capacity, dict):
            failures.append(f"{label}.capacity must be a mapping")
            capacity = {}
        try:
            slots = int(capacity.get("parallel_slots") or 0)
            queue_limit = int(capacity.get("queue_limit") or 0)
            queue_timeout = float(capacity.get("queue_timeout_seconds") or 0)
        except (TypeError, ValueError):
            slots = 0
            queue_limit = -1
            queue_timeout = -1
        if slots <= 0:
            failures.append(f"{label}.capacity.parallel_slots must be positive")
        if queue_limit < 0:
            failures.append(f"{label}.capacity.queue_limit must be zero or positive")
        if queue_timeout < 0:
            failures.append(f"{label}.capacity.queue_timeout_seconds must be zero or positive")
        if not _known(capacity.get("evidence_ref")):
            failures.append(f"{label}.capacity.evidence_ref is required")

        paths = runtime.get("access_paths")
        if not isinstance(paths, list) or not paths:
            failures.append(f"{label}.access_paths must contain approved paths")
            paths = []
        seen_urls: set[str] = set()
        transports: set[str] = set()
        preferences: set[int] = set()
        for path_index, path in enumerate(paths):
            path_label = f"{label}.access_paths[{path_index}]"
            if not isinstance(path, dict):
                failures.append(f"{path_label} must be a mapping")
                continue
            base_url = str(path.get("base_url") or "").strip().rstrip("/")
            transport = str(path.get("transport") or "").strip().lower()
            try:
                preference = int(path.get("preference"))
            except (TypeError, ValueError):
                preference = -1
            if not _private_url(base_url):
                failures.append(f"{path_label}.base_url must be private and valid")
            if base_url in seen_urls:
                failures.append(f"{path_label}.base_url is duplicated")
            seen_urls.add(base_url)
            if transport not in _ALLOWED_TRANSPORTS:
                failures.append(f"{path_label}.transport is unsupported")
            transports.add(transport)
            if preference < 0 or preference in preferences:
                failures.append(f"{path_label}.preference must be unique and non-negative")
            preferences.add(preference)
            if not _known(path.get("evidence_ref")):
                failures.append(f"{path_label}.evidence_ref is required")
        if require_dual_path and not {"lan", "tailscale"}.issubset(transports):
            failures.append(f"{label} must have both LAN and Tailscale approved paths")
        if paths:
            ordered = sorted(paths, key=lambda item: int(item.get("preference", 999999)))
            if str(ordered[0].get("transport") or "").lower() != "lan":
                failures.append(f"{label} must prefer LAN before fallback transports")

        models = runtime.get("models")
        if not isinstance(models, list) or not models:
            failures.append(f"{label}.models must contain at least one loaded model")
            models = []
        for model_index, model in enumerate(models):
            model_label = f"{label}.models[{model_index}]"
            if not isinstance(model, dict):
                failures.append(f"{model_label} must be a mapping")
                continue
            model_instance_id = str(model.get("model_instance_id") or "").strip()
            for field in (
                "model_instance_id",
                "model_key",
                "provider_model",
                "artifact_fingerprint",
                "quantization",
                "evidence_ref",
            ):
                if not _known(model.get(field)):
                    failures.append(f"{model_label}.{field} must be resolved")
            if model_instance_id in model_instance_ids:
                failures.append(f"duplicate model_instance_id {model_instance_id!r}")
            model_instance_ids.add(model_instance_id)
            try:
                context_length = int(model.get("context_length") or 0)
            except (TypeError, ValueError):
                context_length = 0
            if context_length <= 0:
                failures.append(f"{model_label}.context_length must be positive")
            capabilities = model.get("capabilities")
            if not isinstance(capabilities, list) or not capabilities:
                failures.append(f"{model_label}.capabilities must be a non-empty list")
            elif "local_only" not in {str(item) for item in capabilities}:
                failures.append(f"{model_label}.capabilities must include local_only")
            task_family_scores = model.get("task_family_scores")
            if task_family_scores is not None and not isinstance(task_family_scores, dict):
                failures.append(f"{model_label}.task_family_scores must be a mapping")

    if failures:
        raise ValueError("; ".join(sorted(set(failures))))
    normalized = json.loads(json.dumps(payload))
    return ValidatedManifest(
        payload=normalized,
        checksum=hashlib.sha256(_canonical(normalized)).hexdigest(),
    )


def _apply_transaction(
    tx: Any, manifest: ValidatedManifest, now_ms: int,
    required_roster: dict[str, Any],
    owner_receipt: dict[str, Any] | None = None,
    owner_key: Any = None,
) -> dict[str, Any]:
    # Preserve the original independent-roster preflight contract (including
    # older four-argument callers), without ever permitting unsigned writes.
    payload = manifest.payload
    validate_required_node_coverage(payload, required_roster)
    if owner_receipt is None or owner_key is None:
        raise ValueError("independent_owner_signed_receipt_required")
    # Reverify receipt time inside the write transaction. Cannot proceed on a
    # receipt that expired during connection/retry; verification occurs BEFORE
    # the first Neo4j mutation. The generation CAS stays mandatory.
    roster_checksum = hashlib.sha256(_canonical(required_roster)).hexdigest()
    owner_receipt_sha256 = verify_receipt(
        manifest, owner_receipt, owner_key,
        required_roster_sha256=roster_checksum, now_ms=now_ms
    )
    generation = int(payload["generation"])
    expected = int(payload["expected_current_generation"])
    expires_at_ts = now_ms + int(payload["ttl_seconds"]) * 1000
    # Update the generation PROPERTY atomically, under Neo4j's write lock,
    # before retiring any approved runtimes. A standalone read-then-compare
    # can race concurrent writers. In the mismatch case the exception aborts
    # the transaction, rolling this increment back with zero other changes.
    state = tx.run(
        """
        MERGE (s:FleetProjectionState {name:'canonical'})
        ON CREATE SET s.generation=0, s.status='uninitialized',
                      s.created_at=datetime(), s.created_at_ts=timestamp()
        SET s.generation=coalesce(s.generation,0)+1
        RETURN s.generation AS generation
        """
    ).single()
    granted = int(state["generation"] if state else -1)
    if granted != generation:
        raise RuntimeError(
            f"generation compare-and-swap failed: expected {expected}, "
            f"current {granted - 1}"
        )

    tx.run(
        """
        MATCH (r:RuntimeInstance) SET r.admitted=false
        WITH count(r) AS ignored
        MATCH (m:LoadedModelInstance) SET m.admitted=false
        WITH count(m) AS ignored
        MATCH (a:AccessPath) SET a.approved=false
        WITH count(a) AS ignored
        MATCH (c:CapacityObservation) SET c.approved=false
        RETURN count(c) AS retired
        """
    ).consume()

    runtime_count = 0
    model_count = 0
    path_count = 0
    for runtime in payload["runtimes"]:
        runtime_count += 1
        runtime_id = str(runtime["runtime_instance_id"])
        tx.run(
            """
            MERGE (r:RuntimeInstance {runtime_instance_id:$runtime_instance_id})
            ON CREATE SET r.created_at=datetime(), r.created_at_ts=timestamp()
            SET r.node_id=$node_id,
                r.runtime_kind=$runtime_kind,
                r.runtime_version=$runtime_version,
                r.headless=$headless,
                r.process_id=$process_id,
                r.status='online',
                r.admitted=true,
                r.projection_generation=$generation,
                r.approved_by=$approved_by,
                r.approval_id=$approval_id,
                r.observed_at_ts=$now_ms,
                r.expires_at_ts=$expires_at_ts,
                r.updated_at=datetime(), r.updated_at_ts=timestamp()
            """,
            runtime_instance_id=runtime_id,
            node_id=runtime["node_id"],
            runtime_kind=runtime["runtime_kind"],
            runtime_version=str(runtime["runtime_version"]),
            headless=runtime.get("headless"),
            process_id=str(runtime["process_id"]),
            generation=generation,
            approved_by=payload["approved_by"],
            approval_id=payload["approval_id"],
            now_ms=now_ms,
            expires_at_ts=expires_at_ts,
        ).consume()

        capacity = runtime["capacity"]
        capacity_id = f"capacity:{generation}:{runtime_id}"
        tx.run(
            """
            MERGE (c:CapacityObservation {capacity_observation_id:$capacity_id})
            ON CREATE SET c.created_at=datetime(), c.created_at_ts=timestamp()
            SET c.runtime_instance_id=$runtime_instance_id,
                c.parallel_slots=$parallel_slots,
                c.queue_limit=$queue_limit,
                c.queue_timeout_seconds=$queue_timeout_seconds,
                c.evidence_ref=$evidence_ref,
                c.approved=true,
                c.projection_generation=$generation,
                c.approved_by=$approved_by,
                c.approval_id=$approval_id,
                c.observed_at_ts=$now_ms,
                c.expires_at_ts=$expires_at_ts,
                c.updated_at=datetime(), c.updated_at_ts=timestamp()
            WITH c
            MATCH (r:RuntimeInstance {runtime_instance_id:$runtime_instance_id})
            MERGE (r)-[:HAS_CAPACITY_OBSERVATION]->(c)
            """,
            capacity_id=capacity_id,
            runtime_instance_id=runtime_id,
            parallel_slots=int(capacity["parallel_slots"]),
            queue_limit=int(capacity["queue_limit"]),
            queue_timeout_seconds=float(capacity["queue_timeout_seconds"]),
            evidence_ref=capacity["evidence_ref"],
            generation=generation,
            approved_by=payload["approved_by"],
            approval_id=payload["approval_id"],
            now_ms=now_ms,
            expires_at_ts=expires_at_ts,
        ).consume()

        for path in runtime["access_paths"]:
            path_count += 1
            normalized_url = str(path["base_url"]).rstrip("/")
            path_id = hashlib.sha256(
                f"{runtime_id}|{path['transport']}|{normalized_url}".encode()
            ).hexdigest()
            tx.run(
                """
                MERGE (a:AccessPath {access_path_id:$access_path_id})
                ON CREATE SET a.created_at=datetime(), a.created_at_ts=timestamp()
                SET a.runtime_instance_id=$runtime_instance_id,
                    a.base_url=$base_url,
                    a.transport=$transport,
                    a.preference=$preference,
                    a.evidence_ref=$evidence_ref,
                    a.approved=true,
                    a.projection_generation=$generation,
                    a.approved_by=$approved_by,
                    a.approval_id=$approval_id,
                    a.observed_at_ts=$now_ms,
                    a.expires_at_ts=$expires_at_ts,
                    a.updated_at=datetime(), a.updated_at_ts=timestamp()
                WITH a
                MATCH (r:RuntimeInstance {runtime_instance_id:$runtime_instance_id})
                MERGE (a)-[:REACHES]->(r)
                """,
                access_path_id=path_id,
                runtime_instance_id=runtime_id,
                base_url=normalized_url,
                transport=path["transport"],
                preference=int(path["preference"]),
                evidence_ref=path["evidence_ref"],
                generation=generation,
                approved_by=payload["approved_by"],
                approval_id=payload["approval_id"],
                now_ms=now_ms,
                expires_at_ts=expires_at_ts,
            ).consume()

        for model in runtime["models"]:
            model_count += 1
            artifact_id = str(model["artifact_fingerprint"])
            tx.run(
                """
                MERGE (artifact:ModelArtifact {artifact_fingerprint:$artifact_fingerprint})
                ON CREATE SET artifact.created_at=datetime(),
                              artifact.created_at_ts=timestamp()
                SET artifact.quantization=$quantization,
                    artifact.context_length=$context_length,
                    artifact.capabilities_json=$capabilities_json,
                    artifact.task_family_scores_json = CASE
                        WHEN $task_family_scores_json IS NULL
                        THEN artifact.task_family_scores_json
                        ELSE $task_family_scores_json
                    END,
                    artifact.updated_at=datetime(),
                    artifact.updated_at_ts=timestamp()
                WITH artifact
                MERGE (m:LoadedModelInstance {model_instance_id:$model_instance_id})
                ON CREATE SET m.created_at=datetime(), m.created_at_ts=timestamp()
                SET m.model_key=$model_key,
                    m.provider_model=$provider_model,
                    m.artifact_fingerprint=$artifact_fingerprint,
                    m.quantization=$quantization,
                    m.context_length=$context_length,
                    m.capabilities_json=$capabilities_json,
                    m.evidence_ref=$evidence_ref,
                    m.admitted=true,
                    m.projection_generation=$generation,
                    m.approved_by=$approved_by,
                    m.approval_id=$approval_id,
                    m.observed_at_ts=$now_ms,
                    m.expires_at_ts=$expires_at_ts,
                    m.updated_at=datetime(), m.updated_at_ts=timestamp()
                WITH artifact, m
                MATCH (r:RuntimeInstance {runtime_instance_id:$runtime_instance_id})
                MERGE (r)-[:SERVES]->(m)
                MERGE (m)-[:INSTANCE_OF]->(artifact)
                """,
                runtime_instance_id=runtime_id,
                model_instance_id=model["model_instance_id"],
                model_key=model["model_key"],
                provider_model=model["provider_model"],
                artifact_fingerprint=artifact_id,
                quantization=model["quantization"],
                context_length=int(model["context_length"]),
                capabilities_json=json.dumps(sorted(set(model["capabilities"]))),
                task_family_scores_json=(
                    json.dumps(model["task_family_scores"], sort_keys=True)
                    if isinstance(model.get("task_family_scores"), dict)
                    else None
                ),
                evidence_ref=model["evidence_ref"],
                generation=generation,
                approved_by=payload["approved_by"],
                approval_id=payload["approval_id"],
                now_ms=now_ms,
                expires_at_ts=expires_at_ts,
            ).consume()

    # Check the owner receipt has not expired while preparing writes.
    # Any expiration aborts the entire transaction, including the CAS and
    # all staged node updates; do not permit a late grant at commit time.
    verify_receipt(
        manifest, owner_receipt, owner_key,
        required_roster_sha256=roster_checksum,
        now_ms=int(time.time() * 1000),
    )
    tx.run(
        """
        MATCH (s:FleetProjectionState {name:'canonical'})
        SET s.generation=$generation,
            s.revision=$revision,
            s.status='approved',
            s.approved_by=$approved_by,
            s.approval_id=$approval_id,
            s.manifest_checksum=$manifest_checksum,
            s.owner_approval_receipt_sha256=$owner_approval_receipt_sha256,
            s.expires_at_ts=$expires_at_ts,
            s.updated_at=datetime(), s.updated_at_ts=timestamp()
        """,
        generation=generation,
        revision=payload["revision"],
        approved_by=payload["approved_by"],
        approval_id=payload["approval_id"],
        manifest_checksum=manifest.checksum,
        owner_approval_receipt_sha256=owner_receipt_sha256,
        expires_at_ts=expires_at_ts,
    ).consume()
    return {
        "generation": generation,
        "revision": payload["revision"],
        "manifest_checksum": manifest.checksum,
        "owner_approval_receipt_sha256": owner_receipt_sha256,
        "runtime_count": runtime_count,
        "model_count": model_count,
        "access_path_count": path_count,
        "expires_at_ts": expires_at_ts,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Validate and atomically approve one AssistX canonical runtime projection. "
            "Dry-run is the default; --apply is required for any Neo4j write."
        )
    )
    parser.add_argument("manifest", type=pathlib.Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--owner-approval-receipt", type=pathlib.Path,
                        help="fresh independent owner signature (required for --apply)")
    parser.add_argument("--required-nodes-file", type=pathlib.Path)
    parser.add_argument("--evidence-output", type=pathlib.Path)
    args = parser.parse_args()

    try:
        payload = yaml.safe_load(args.manifest.read_text(encoding="utf-8")) or {}
        if not isinstance(payload, dict):
            raise ValueError("manifest root must be a mapping")
        manifest = validate_manifest(payload)
        required_roster = None
        if args.apply or args.required_nodes_file is not None:
            required_roster = load_required_node_roster(args.required_nodes_file)
            validate_required_node_coverage(manifest.payload, required_roster)
    except (OSError, yaml.YAMLError, ValueError) as exc:
        print(f"RUNTIME_PROJECTION_APPROVAL: BLOCKED {exc}", file=sys.stderr)
        return 2

    summary: dict[str, Any] = {
        "status": "validated",
        "mode": "dry-run",
        "manifest": str(args.manifest),
        "manifest_checksum": manifest.checksum,
        "generation": manifest.payload["generation"],
        "revision": manifest.payload["revision"],
        "runtime_count": len(manifest.payload["runtimes"]),
    }
    if args.apply:
        # The runtime service cannot sign its own operator authorization.
        # This trust root must be independently provisioned by an admin.
        # Reject all unsigned, stale, or manifest-mismatched approvals BEFORE
        # any Neo4j connection or writes, even if DB credentials are present.
        try:
            if args.owner_approval_receipt is None:
                raise ValueError("independent_owner_signed_receipt_required")
            owner_key = load_root_owned_key()
            owner_receipt = read_receipt(args.owner_approval_receipt)
            roster_checksum = hashlib.sha256(_canonical(required_roster)).hexdigest()
            receipt_hash = verify_receipt(
                manifest, owner_receipt, owner_key,
                required_roster_sha256=roster_checksum,
                now_ms=int(time.time()*1000),
            )
        except (ValueError, OSError) as exc:
            print(f"RUNTIME_PROJECTION_APPROVAL: BLOCKED {type(exc).__name__}", file=sys.stderr)
            return 2
        summary["owner_approval_receipt_sha256"] = receipt_hash
        uri = os.getenv("NEO4J_URI", "").strip()
        user = os.getenv("NEO4J_USER", "neo4j").strip()
        password = os.getenv("NEO4J_PASSWORD", "").strip()
        database = os.getenv("NEO4J_DATABASE", "neo4j").strip()
        if not uri or not password:
            print(
                "RUNTIME_PROJECTION_APPROVAL: BLOCKED NEO4J_URI and NEO4J_PASSWORD are required",
                file=sys.stderr,
            )
            return 2
        driver = GraphDatabase.driver(uri, auth=(user, password))
        try:
            with driver.session(database=database) as session:
                applied = session.execute_write(
                    _apply_transaction,
                    manifest,
                    int(time.time() * 1000),
                    required_roster,
                    owner_receipt,
                    owner_key,
                )
        except Exception as exc:
            print(
                f"RUNTIME_PROJECTION_APPROVAL: BLOCKED {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            return 1
        finally:
            driver.close()
        summary.update(applied)
        summary["status"] = "approved"
        summary["mode"] = "apply"

    summary["evidence_sha256"] = hashlib.sha256(_canonical(summary)).hexdigest()
    output = args.evidence_output or args.manifest.with_suffix(".approval-evidence.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(
        "RUNTIME_PROJECTION_APPROVAL: "
        f"{'PASS' if args.apply else 'DRY_RUN_PASS'} "
        f"generation={summary['generation']} checksum={manifest.checksum}"
    )
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
