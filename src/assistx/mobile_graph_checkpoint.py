"""Bridge the mobile physical effect lease to graph-backed terminal checkpoints.

This is an opt-in review-only adapter. It does not provision mobile permits,
owner keys, witness authorities, runtime custody, or production routes.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .fleet_resource_slot_ledger import FencedSlotLedger, SlotLease
from .heavy_agent_graph_checkpoint import PartitionCheckpoint
from .heavy_agent_slot_broker import Terminal
from .heavy_agent_supervisor import Completion
from .mobile_broker_admission import MobileAdmissionIdentity, MobileTarget
from .mobile_physical_execution import (
    MobileExecutionHold,
    MobilePhysicalEffectLease,
    MobileTerminalObservation,
    MobileTerminalPersistenceReceipt,
)
from .mobile_physical_lease_check import MobilePhysicalLeaseCheck

_SHA = re.compile(r"[0-9a-f]{64}\Z")
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")


def _canonical(value: object) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


class MobileGraphCheckpointHold(RuntimeError):
    """Mobile terminal evidence could not be bound to the graph checkpoint."""


class MobileGraphPhysicalEffect:
    """HeavySlotBroker adapter backed by one MobilePhysicalEffectLease."""

    def __init__(self, bridge, effect, task_id, completion_box, receipt_box):
        self.bridge = bridge
        self.effect = effect
        self.task_id = task_id
        self._completion_box = completion_box
        self._receipt_box = receipt_box
        self.release_confirmed = False

    @property
    def lease(self) -> SlotLease:
        return self.effect.lease

    @property
    def ledger(self) -> FencedSlotLedger:
        return self.effect.ledger

    @property
    def root(self) -> Path:
        return self.effect.root

    @property
    def target(self) -> MobileTarget:
        return self.effect.target

    @property
    def identity(self) -> MobileAdmissionIdentity:
        return self.effect.identity

    @property
    def execution_id(self) -> str:
        return self.effect.execution_id

    def check_lock(self, lease, target, identity) -> bool:
        return self.effect.check_lock(lease, target, identity)

    def begin_effect(self):
        return self.effect.begin_effect()

    def add_owner_guard(self, guard):
        """Compose HeavySlotBroker authorization/resource checks into lease renewal."""
        if not callable(guard):
            raise MobileGraphCheckpointHold("heavy broker owner guard unavailable")
        original = self.effect.owner_check

        def combined(*args):
            try:
                return guard() is True and original(*args) is True
            except Exception:
                return False

        self.effect.owner_check = combined

    def finish_terminal(self, terminal: Terminal, completion: Completion) -> bool:
        if (not isinstance(terminal, Terminal) or not isinstance(completion, Completion)
                or terminal.call_id != self.execution_id
                or completion.task_id != self.task_id
                or completion.answer != terminal.content
                or completion.model != terminal.model
                or completion.prompt_tokens != terminal.prompt_tokens
                or completion.completion_tokens != terminal.completion_tokens
                or completion.finish_reason != terminal.finish_reason
                or completion.reasoning_tokens != terminal.reasoning_tokens
                or completion.terminal is not True or terminal.terminal is not True):
            raise MobileGraphCheckpointHold("heavy terminal and checkpoint completion differ")

        response = _canonical({
            "call_id": terminal.call_id,
            "runtime_id": terminal.runtime_id,
            "generation": terminal.generation,
            "slot": terminal.slot,
            "epoch": terminal.epoch,
            "model": terminal.model,
            "content": terminal.content,
            "prompt_tokens": terminal.prompt_tokens,
            "completion_tokens": terminal.completion_tokens,
            "finish_reason": terminal.finish_reason,
            "terminal": terminal.terminal,
            "reasoning_present": terminal.reasoning_present,
            "reasoning_isolated": terminal.reasoning_isolated,
            "reasoning_tokens": terminal.reasoning_tokens,
        })
        lease = self.lease
        observation = MobileTerminalObservation(
            execution_id=self.execution_id,
            runtime_id=terminal.runtime_id,
            runtime_generation=terminal.generation,
            artifact_fingerprint=self.target.artifact_fingerprint,
            slot=terminal.slot,
            epoch=terminal.epoch,
            lease_token_sha256=self.effect.binding.lease_token_sha256,
            response_sha256=hashlib.sha256(response).hexdigest(),
            finish_reason=terminal.finish_reason,
            terminal=terminal.terminal,
        )
        if (terminal.runtime_id != lease.runtime_id
                or terminal.generation != lease.generation
                or terminal.slot != lease.slot or terminal.epoch != lease.epoch
                or terminal.model != completion.model):
            raise MobileGraphCheckpointHold("heavy terminal physical identity mismatch")

        self._completion_box["completion"] = completion
        try:
            self.effect.finish(observation, response)
            self.release_confirmed = True
            return True
        except MobileExecutionHold:
            # Recovery is allowed only after the effect accepted the signed receipt.
            if not self.effect.terminal_verified:
                raise
            # If persistence/witness succeeded but release or marker cleanup did
            # not, the exact checkpointed completion is still safe to review.
            # The physical slot remains fenced by the durable inflight marker.
            receipt = self._receipt_box.get("receipt")
            if receipt is None or not self.bridge.verify_receipt(
                    receipt, observation, completion, self.task_id, self.effect.binding.sha256,
                    self.effect.effect_started_at_ms):
                raise
            self.release_confirmed = False
            return False

    def close(self) -> None:
        self.effect.close()


class MobileGraphCheckpointBridge:
    """Create mobile physical leases whose terminal sink is PartitionCheckpoint.

    Each bridge binds exactly one graph task to one signed mobile claim.
    Fan-out requires separately owner-authorized child claims and one bridge
    per child; the host ledger rejects duplicate active task/claim reuse.
    """

    def __init__(
        self,
        *,
        ledger: FencedSlotLedger,
        checkpoint: PartitionCheckpoint,
        checkpoint_task_id: str,
        mobile_target: MobileTarget,
        mobile_identity: MobileAdmissionIdentity,
        lease_task_id: str,
        lease_claim_id: str,
        marker_directory: str | Path,
        owner_check,
        cancel_upstream,
        pre_dispatch_check,
        heartbeat_seconds: float = 5.0,
    ):
        if (not isinstance(ledger, FencedSlotLedger)
                or not isinstance(checkpoint, PartitionCheckpoint)
                or not isinstance(checkpoint_task_id, str) or not checkpoint_task_id
                or checkpoint.witness is None
                or checkpoint.broker_refusal_verifier is None
                or not isinstance(mobile_target, MobileTarget)
                or not isinstance(mobile_identity, MobileAdmissionIdentity)
                or not callable(owner_check) or not callable(cancel_upstream)
                or not callable(pre_dispatch_check)
                or not isinstance(lease_task_id, str) or not lease_task_id
                or not isinstance(lease_claim_id, str) or not lease_claim_id):
            raise MobileGraphCheckpointHold("mobile graph checkpoint authority unavailable")
        try:
            mobile_target.validate()
            states = checkpoint.snapshot()
            if (mobile_target.artifact_fingerprint
                    != checkpoint.identity["model_artifact_fingerprint"]
                    or checkpoint_task_id not in checkpoint.identity["task_ids"]
                    or any(task not in states for task in checkpoint.identity["task_ids"])):
                raise ValueError()
        except Exception:
            raise MobileGraphCheckpointHold("mobile graph checkpoint task binding unavailable") from None

        self.ledger = ledger
        self.checkpoint = checkpoint
        self.checkpoint_task_id = checkpoint_task_id
        self.mobile_target = mobile_target
        self.mobile_identity = mobile_identity
        self.lease_task_id = lease_task_id
        self.lease_claim_id = lease_claim_id
        self.marker_directory = Path(marker_directory)
        self.owner_check = owner_check
        self.cancel_upstream = cancel_upstream
        self._pre_dispatch_check = pre_dispatch_check
        self.heartbeat_seconds = heartbeat_seconds

    def lease_identity(self, profile, planned, call_id):
        if (not hasattr(planned, "work") or planned.work.task_id != self.checkpoint_task_id
                or not _HEX32.fullmatch(call_id)):
            raise MobileGraphCheckpointHold("invalid mobile lease identity")
        return self.lease_task_id, self.lease_claim_id

    def before_dispatch_check(self, profile, planned, effect, deadline):
        if time.monotonic() >= deadline:
            return False
        return self._pre_dispatch_check(profile, planned, effect, deadline) is True

    def physical_lease_check(self, effect, verifier):
        """Build the mobile checker over this exact held effect lease."""
        return MobilePhysicalLeaseCheck(
            ledger=self.ledger,
            verifier=verifier,
            lease_supplier=lambda: effect.lease,
            effect_lock_check=effect.check_lock,
        )

    def create_effect(self, lease: SlotLease, call_id: str, profile, planned):
        task_id = planned.work.task_id
        if (not isinstance(lease, SlotLease) or not _HEX32.fullmatch(call_id)
                or task_id != self.checkpoint_task_id
                or task_id not in self.checkpoint.identity["task_ids"]
                or lease.task_id != self.lease_task_id
                or lease.claim_id != self.lease_claim_id
                or lease.runtime_id != self.mobile_target.runtime_id
                or lease.generation != self.mobile_target.runtime_generation
                or not self.marker_directory.is_absolute()
                or self.marker_directory.resolve(strict=True) != self.marker_directory):
            raise MobileGraphCheckpointHold("mobile physical effect identity mismatch")

        completion_box = {}
        receipt_box = {}
        receipt_box_binding = {}

        def persist_terminal(execution_id, target, identity, binding, terminal, response):
            completion = completion_box.get("completion")
            if (execution_id != call_id or target != self.mobile_target
                    or identity != self.mobile_identity or not isinstance(completion, Completion)
                    or completion.task_id != task_id):
                raise MobileGraphCheckpointHold("graph terminal persistence identity mismatch")
            states = self.checkpoint.snapshot()
            if states[task_id]["state"] != "in_flight":
                raise MobileGraphCheckpointHold("graph fragment is not in flight")
            event = self.checkpoint.mark_terminal(task_id, completion)
            body, signature = self.checkpoint.witness.read_attestation(
                self.checkpoint._identity_sha256
            )
            head = body.get("head")
            if (not isinstance(head, dict) or type(head.get("sequence")) is not int
                    or head["sequence"] < event["sequence"]
                    or not self.checkpoint.has_event_head(event["sequence"], event["checksum"])):
                raise MobileGraphCheckpointHold("graph witness did not acknowledge terminal event")
            receipt_box_binding["sha256"] = binding.sha256
            receipt = MobileTerminalPersistenceReceipt(
                journal_id=uuid4().hex,
                execution_id=execution_id,
                target_sha256=hashlib.sha256(_canonical({
                    "runtime_id": target.runtime_id,
                    "runtime_generation": target.runtime_generation,
                    "artifact_fingerprint": target.artifact_fingerprint,
                })).hexdigest(),
                slot_binding_sha256=binding.sha256,
                response_sha256=terminal.response_sha256,
                persisted_at_ms=int(time.time() * 1000),
                witness_generation=head["sequence"],
                witness_root_sha256=head["checksum"],
                signature=signature.hex(),
                durable=True,
                witness_body=body,
            )
            receipt_box["receipt"] = receipt
            return receipt

        def verify_terminal(receipt, terminal):
            completion = completion_box.get("completion")
            return self.verify_receipt(
                receipt, terminal, completion, task_id, receipt_box_binding.get("sha256")
            )

        effect = MobilePhysicalEffectLease(
            ledger=self.ledger,
            lease=lease,
            target=self.mobile_target,
            identity=self.mobile_identity,
            marker_directory=self.marker_directory,
            owner_check=self.owner_check,
            persist_terminal=persist_terminal,
            verify_terminal=verify_terminal,
            cancel_upstream=self.cancel_upstream,
            execution_id=call_id,
            heartbeat_seconds=self.heartbeat_seconds,
        )
        return MobileGraphPhysicalEffect(self, effect, task_id, completion_box, receipt_box)

    def verify_receipt(self, receipt, terminal, completion, task_id, binding_sha256,
                       effect_started_at_ms=None):
        try:
            if (not isinstance(receipt, MobileTerminalPersistenceReceipt)
                    or not isinstance(completion, Completion)
                    or receipt.witness_body is None
                    or not isinstance(receipt.journal_id, str)
                    or not _HEX32.fullmatch(receipt.journal_id)
                    or receipt.execution_id != terminal.execution_id
                    or receipt.target_sha256 != hashlib.sha256(_canonical({
                        "runtime_id": self.mobile_target.runtime_id,
                        "runtime_generation": self.mobile_target.runtime_generation,
                        "artifact_fingerprint": self.mobile_target.artifact_fingerprint,
                    })).hexdigest()
                    or receipt.slot_binding_sha256 != binding_sha256
                    or receipt.response_sha256 != terminal.response_sha256
                    or type(receipt.persisted_at_ms) is not int
                    or receipt.persisted_at_ms <= 0
                    or (effect_started_at_ms is not None
                        and (receipt.persisted_at_ms < effect_started_at_ms
                             or receipt.persisted_at_ms > int(time.time() * 1000) + 2500))
                    or type(receipt.witness_generation) is not int
                    or receipt.witness_generation < 1
                    or not _SHA.fullmatch(receipt.witness_root_sha256)
                    or not re.fullmatch(r"[0-9a-f]{128}\Z", receipt.signature)
                    or receipt.durable is not True):
                return False
            body = receipt.witness_body
            if (not isinstance(body, dict)
                    or set(body) != {"schema", "scope", "identity_sha256", "challenge", "head"}
                    or body["schema"] != "graph-checkpoint-witness.v1"
                    or body["scope"] != self.checkpoint.witness.identity()
                    or body["identity_sha256"] != self.checkpoint._identity_sha256
                    or not isinstance(body["challenge"], str)
                    or not _SHA.fullmatch(body["challenge"])
                    or body["head"] != {
                        "sequence": receipt.witness_generation,
                        "checksum": receipt.witness_root_sha256,
                    }):
                return False
            signature = bytes.fromhex(receipt.signature)
            if len(signature) != 64:
                return False
            Ed25519PublicKey.from_public_bytes(
                self.checkpoint.witness.public_key
            ).verify(signature, _canonical(body))
            states = self.checkpoint.snapshot()
            if states[task_id]["state"] != "terminal_received":
                return False
            if self.checkpoint.load_completion(task_id) != completion:
                return False
            return self.checkpoint.has_event_head(
                receipt.witness_generation, receipt.witness_root_sha256
            )
        except Exception:
            return False
