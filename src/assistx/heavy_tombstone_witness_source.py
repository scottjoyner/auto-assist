"""Witness-side source-completeness admission for monotonic tombstone CAS.

The verifier opens source databases without invoking their mutating constructors,
loads archive keys and an anchor from separately provisioned witness custody,
and recomputes archive-derived tombstone completeness before the signing/CAS
backend is called. The backend must remain private to this service process.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .heavy_archive_custody import open_custodied_reader
from .heavy_graph_delivery import GraphDelivery
from .heavy_graph_inbox import ExecutionProjectionInbox
from .heavy_graph_staging_sink import ExecutionGraphStagingSink
from .heavy_partitioned_tombstone import PartitionedExactTombstoneIndex
from .heavy_task_queue import QueueUnavailable
from .heavy_tombstone_source_completeness import (
    audit_inbox_tombstone_source_completeness,
    audit_staging_tombstone_source_completeness,
)
from .heavy_tombstone_witness import (
    MonotonicCheckpointWitness,
    PinnedWitnessKey,
    WitnessPreflightRejected,
    _canonical,
    _strict_json,
    _validate_payload,
    _validate_successor,
    verify_signed_receipt,
)

Authorize = Callable[..., bool]


def _match_candidate_to_source(
    candidate: Mapping[str, Any], report: Mapping[str, Any]
) -> None:
    """Require checkpoint claims to equal independently recomputed source evidence."""
    digest_pairs = (
        ("archive_head_sha256", "archive_head_sha256"),
        ("retention_head_sha256", "retention_head_sha256"),
        ("content_root_sha256", "partitioned_index_content_root_sha256"),
    )
    if (
        report.get("status") != "verified"
        or report.get("archive_to_partitioned_index") != "verified"
        or report.get("partitioned_index_exact_set_match") is not True
        or candidate.get("namespace") != report.get("partitioned_index_namespace")
        or candidate.get("binding") != report.get("partitioned_index_binding")
        or candidate.get("archive_cursor") != report.get("archive_cursor")
        or candidate.get("retention_cursor") != report.get("retention_cursor")
        or candidate.get("tombstone_count") != report.get("partitioned_index_rows")
        or candidate.get("partition_counts") != report.get("partitioned_index_partition_counts")
        or candidate.get("partition_roots_sha256") != report.get("partitioned_index_partition_roots_sha256")
    ):
        raise QueueUnavailable("candidate checkpoint differs from independent source completeness evidence")
    for candidate_field, report_field in digest_pairs:
        left = candidate.get(candidate_field)
        right = report.get(report_field)
        if not isinstance(left, str) or not isinstance(right, str) or not hmac.compare_digest(left, right):
            raise QueueUnavailable("candidate checkpoint archive or tombstone digest differs from independent source evidence")


@dataclass(frozen=True)
class StagingWitnessSource:
    """Witness-owned read-only access to one graph-staging retention namespace."""

    path: str | Path
    binding: str
    key: bytes = field(repr=False)
    archive_root: str | Path
    custody_root: str | Path
    anchor_sha256: str
    authorize_source: Authorize = field(repr=False, compare=False)
    authorize_archive: Authorize = field(repr=False, compare=False)
    authorize_audit: Authorize = field(repr=False, compare=False)
    max_events: int = 32768

    def verify_candidate(self, candidate_payload: Mapping[str, Any]) -> Mapping[str, Any]:
        candidate = _validate_payload(dict(candidate_payload))
        if candidate["namespace"] != "staging_retired_node" or candidate["binding"] != self.binding:
            raise QueueUnavailable("candidate does not identify configured staging source")
        sink = ExecutionGraphStagingSink.open_readonly(
            self.path,
            binding=self.binding,
            key=self.key,
            authorize=self.authorize_source,
            max_events=self.max_events,
        )
        reader = open_custodied_reader(
            self.archive_root,
            self.custody_root,
            source_binding=self.binding,
            expected_anchor_sha256=self.anchor_sha256,
            authorize=self.authorize_archive,
        )
        index = PartitionedExactTombstoneIndex("staging_retired_node")
        report = audit_staging_tombstone_source_completeness(
            sink, reader, index, authorize=self.authorize_audit
        )
        _match_candidate_to_source(candidate, report)
        return report


@dataclass(frozen=True)
class InboxWitnessSource:
    """Witness-owned read-only access to one inbox/delivery retention namespace."""

    path: str | Path
    source_id: str
    owner: str
    inbox_key: bytes = field(repr=False)
    destination: str
    delivery_key: bytes = field(repr=False)
    archive_root: str | Path
    custody_root: str | Path
    anchor_sha256: str
    authorize_inbox: Authorize = field(repr=False, compare=False)
    authorize_delivery: Authorize = field(repr=False, compare=False)
    authorize_archive: Authorize = field(repr=False, compare=False)
    authorize_audit: Authorize = field(repr=False, compare=False)
    max_events: int = 32768

    def verify_candidate(self, candidate_payload: Mapping[str, Any]) -> Mapping[str, Any]:
        candidate = _validate_payload(dict(candidate_payload))
        inbox = ExecutionProjectionInbox.open_readonly(
            self.path,
            source_id=self.source_id,
            owner=self.owner,
            key=self.inbox_key,
            authorize=self.authorize_inbox,
            max_events=self.max_events,
        )
        delivery = GraphDelivery.open_readonly(
            inbox,
            destination=self.destination,
            key=self.delivery_key,
            authorize=self.authorize_delivery,
        )
        if candidate["namespace"] != "inbox_retired_event" or candidate["binding"] != inbox.binding:
            raise QueueUnavailable("candidate does not identify configured inbox source")
        reader = open_custodied_reader(
            self.archive_root,
            self.custody_root,
            source_binding=delivery.binding,
            expected_anchor_sha256=self.anchor_sha256,
            authorize=self.authorize_archive,
        )
        index = PartitionedExactTombstoneIndex("inbox_retired_event")
        report = audit_inbox_tombstone_source_completeness(
            delivery, reader, index, authorize=self.authorize_audit
        )
        _match_candidate_to_source(candidate, report)
        return report


class WitnessSourceCompletenessGate:
    """Route each candidate to a preconfigured witness-owned source reader."""

    def __init__(self, *, staging: StagingWitnessSource | None = None, inbox: InboxWitnessSource | None = None):
        if staging is None and inbox is None:
            raise ValueError("at least one independently configured source is required")
        self._staging = staging
        self._inbox = inbox

    def verify_candidate(self, candidate_payload: Mapping[str, Any]) -> Mapping[str, Any]:
        candidate = _validate_payload(dict(candidate_payload))
        if candidate["namespace"] == "staging_retired_node" and self._staging is not None:
            return self._staging.verify_candidate(candidate)
        if candidate["namespace"] == "inbox_retired_event" and self._inbox is not None:
            return self._inbox.verify_candidate(candidate)
        raise QueueUnavailable("no independent witness source is configured for checkpoint namespace")


class SourceCompletenessEnforcingWitness:
    """Service-side CAS policy decorator; never expose its backend to clients.

    The wrapped backend owns durable compare-and-swap and the signing key. This
    policy independently checks the latest predecessor and source completeness
    before forwarding one frozen candidate to that backend. If a client can call
    the backend directly, this wrapper is not an enforcement boundary.
    """

    def __init__(self, backend: MonotonicCheckpointWitness, *, pinned_key: PinnedWitnessKey, gate: WitnessSourceCompletenessGate):
        self._backend = backend
        self._pinned_key = pinned_key
        self._gate = gate

    def read_latest(self) -> bytes | None:
        return self._backend.read_latest()

    def compare_and_swap(self, *, expected_sequence: int, expected_receipt_sha256: str, payload: Mapping[str, Any]) -> bytes:
        try:
            latest_raw = self._backend.read_latest()
            if latest_raw is None:
                raise QueueUnavailable("witness genesis must be enrolled out of band")
            current = verify_signed_receipt(latest_raw, pinned_key=self._pinned_key)
            if (
                current.payload["sequence"] != expected_sequence
                or not hmac.compare_digest(current.digest_sha256, expected_receipt_sha256)
            ):
                raise QueueUnavailable("witness predecessor changed before source verification")
            candidate = _validate_successor(current, dict(payload))
            frozen = _strict_json(_canonical(candidate))
            self._gate.verify_candidate(candidate)
        except WitnessPreflightRejected:
            raise
        except Exception as exc:
            raise WitnessPreflightRejected(
                f"witness source-completeness preflight rejected candidate: {exc}"
            ) from exc
        return self._backend.compare_and_swap(
            expected_sequence=expected_sequence,
            expected_receipt_sha256=expected_receipt_sha256,
            payload=frozen,
        )