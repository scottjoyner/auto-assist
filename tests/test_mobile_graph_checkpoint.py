import sqlite3
import time
from dataclasses import replace
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import pytest

from assistx.fleet_resource_slot_ledger import FencedSlotLedger
from assistx.heavy_agent_capacity import Profile
from assistx.heavy_agent_slot_broker import HeavySlotBroker, Terminal
from assistx.heavy_agent_supervisor import Planned, Work
from assistx.lfm3_admitted_runner import AdmittedTarget, RuntimePin
from assistx.mobile_broker_admission import MobileAdmissionIdentity, MobileTarget
from assistx.heavy_agent_graph_checkpoint import PartitionCheckpoint
from assistx.heavy_agent_graph_partition import plan_partitions
from assistx.mobile_graph_checkpoint import MobileGraphCheckpointBridge
from test_heavy_agent_graph_partition_execution import setup as setup_graph
from test_heavy_agent_graph_witness import SyntheticAuthority
from assistx.heavy_agent_graph_witness import BrokerRefusalVerifier, WitnessBinding

ARTIFACT = "sha256:" + "c" * 64
OWNER = "a" * 64
MOBILE_TARGET = MobileTarget("r1", 7, ARTIFACT)
MOBILE_IDENTITY = MobileAdmissionIdentity("1" * 64, "2" * 64, "3" * 64, "4" * 64)


def make_mobile_checkpoint(tmp_path):
    args, _, _ = setup_graph(tmp_path, parallel=1)
    profile = replace(
        args["profiles"][0], trained_context=262_144,
        measured_context_per_slot=262_144,
    )
    args["profiles"] = [profile]
    plan = plan_partitions(
        args["contract"], args["bound"],\n        lambda work: args["count_tokens"](args["principal"], work),
        principal=args["principal"], authorize=args["authorize"],
        context_limit=262_144, profile_id=profile.profile_id,
        tokenizer_identity=args["tokenizer_identity"],
        token_sequence_sha256=args["token_sequence_sha256"],
        clock=args["clock"], max_fragments=1,
    )
    assert len(plan.fragments) == 1
    args["plan"] = plan

    authority = SyntheticAuthority()
    witness = WitnessBinding(
        "mobile-checkpoint-test", 1,
        authority.key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw),
        authority,
    )
    broker_key = Ed25519PrivateKey.generate()
    broker_verifier = BrokerRefusalVerifier(
        "mobile-broker-test", 1,
        broker_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw),
    )
    root = tmp_path / "mobile-checkpoint"
    root.mkdir(mode=0o700)
    checkpoint = PartitionCheckpoint(
        root, contract_sha256=args["contract"].fingerprint,
        grant_sha256=args["bound"].grant.fingerprint,
        principal=args["principal"], plan=plan, model_identifier=profile.model,
        model_artifact_fingerprint=args["model_artifact_fingerprint"],
        initialize=True, clock_ms=lambda: 1500, witness=witness,
        broker_refusal_verifier=broker_verifier,
    )
    return args, authority, checkpoint


def slot_setup(root: Path, profile: Profile):
    directory = root / "mobile-slots"
    directory.mkdir(mode=0o700)
    now = int(time.time() * 1000)
    db_path = directory / "slots.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.executescript("""
            CREATE TABLE resource_grant (
                id INTEGER PRIMARY KEY, runtime_id TEXT NOT NULL, generation INTEGER NOT NULL,
                capacity INTEGER NOT NULL, owner_receipt_sha256 TEXT NOT NULL,
                expires_at_ms INTEGER NOT NULL, status TEXT NOT NULL, clock_highwater_ms INTEGER NOT NULL
            );
            CREATE TABLE resource_slot (
                slot INTEGER PRIMARY KEY, fence_epoch INTEGER NOT NULL, token_sha256 TEXT,
                task_id TEXT, claim_id TEXT, lease_expires_at_ms INTEGER NOT NULL
            );
        """)
        conn.execute(
            "INSERT INTO resource_grant VALUES (1,?,?,?,?,?,?,?)",
            ("r1", 7, profile.measured_slots, OWNER, now + 120_000, "active", now),
        )
        conn.executemany(
            "INSERT INTO resource_slot VALUES (?,0,NULL,NULL,NULL,0)",
            [(slot,) for slot in range(profile.measured_slots)],
        )
    db_path.chmod(0o600)
    ledger = FencedSlotLedger(
        db_path, runtime_id="r1", generation=7, capacity=profile.measured_slots,
        owner_receipt_sha256=OWNER,
    )
    target = AdmittedTarget(
        RuntimePin("node", "r1", "model-file", ARTIFACT),
        profile.model, 7, now + 60_000,
    )
    return ledger, directory, target


def configured_broker(tmp_path, checkpoint, args, *, pre_dispatch=None, resource_guard=None,
                      cancel_upstream=None, upstream_override=None, heartbeat_seconds=5.0):
    profile = args["profiles"][0]
    ledger, directory, target = slot_setup(tmp_path, profile)
    task_id = args["plan"].fragments[0].work.task_id
    calls = []

    def upstream(runtime, call_id, slot, epoch, planned, deadline):
        calls.append(call_id)
        if upstream_override is not None:
            return upstream_override(runtime, call_id, slot, epoch, planned, deadline)
        return Terminal(
            call_id, runtime.pin.runtime_instance_id, runtime.generation,
            slot, epoch, profile.model, "graph-backed specialist answer",
            planned.prompt_tokens, 32, "stop", True, False,
        )

    bridge = MobileGraphCheckpointBridge(
        ledger=ledger,
        checkpoint=checkpoint,
        checkpoint_task_id=task_id,
        mobile_target=MOBILE_TARGET,
        mobile_identity=MOBILE_IDENTITY,
        lease_task_id="mobile-task",
        lease_claim_id="mobile-claim",
        marker_directory=directory,
        owner_check=lambda *_: True,
        cancel_upstream=cancel_upstream or (lambda call_id: None),
        heartbeat_seconds=heartbeat_seconds,
        pre_dispatch_check=pre_dispatch or (
            lambda _profile, _planned, effect, _deadline:
                effect.check_lock(effect.lease, MOBILE_TARGET, MOBILE_IDENTITY)
        ),
    )
    broker = HeavySlotBroker(
        ledger, directory, profile, target, lambda *_: True, upstream,
        resource_guard=resource_guard or (lambda *_: True),
        effect_lease_factory=bridge.create_effect,
        pre_dispatch_check=bridge.before_dispatch_check,
        lease_identity=bridge.lease_identity,
    )
    planned = Planned(
        Work(task_id, "engineering", "synthetic graph specialist prompt", 256), 20
    )
    return broker, planned, ledger, directory, bridge, calls


def test_mobile_effect_lease_persists_graph_terminal_before_slot_release(tmp_path):
    args, authority, checkpoint = make_mobile_checkpoint(tmp_path)
    task_id = args["plan"].fragments[0].work.task_id
    checkpoint.mark_in_flight(task_id, attempt_id="a" * 32, request_sha256="b" * 64)
    broker, planned, ledger, directory, bridge, calls = configured_broker(
        tmp_path, checkpoint, args
    )

    completion = broker(args["profiles"][0], planned, time.monotonic() + 15)

    assert completion.task_id == task_id
    assert checkpoint.snapshot()[task_id]["state"] == "terminal_received"
    assert checkpoint.load_completion(task_id) == completion
    assert authority.head == checkpoint.witness.read(checkpoint._identity_sha256)
    assert not list(directory.glob("*.inflight"))
    assert len(ledger.free_slots()) == ledger.capacity
    assert len(calls) == 1


def test_release_failure_keeps_physical_marker_but_recovers_witnessed_terminal(tmp_path):
    args, authority, checkpoint = make_mobile_checkpoint(tmp_path)
    task_id = args["plan"].fragments[0].work.task_id
    checkpoint.mark_in_flight(task_id, attempt_id="a" * 32, request_sha256="b" * 64)
    broker, planned, ledger, directory, bridge, calls = configured_broker(
        tmp_path, checkpoint, args
    )

    def fail_release(_lease, **_kwargs):
        raise OSError("synthetic slot release failure")

    ledger.release = fail_release
    completion = broker(args["profiles"][0], planned, time.monotonic() + 15)

    assert checkpoint.snapshot()[task_id]["state"] == "terminal_received"
    assert checkpoint.load_completion(task_id) == completion
    assert authority.head == checkpoint.witness.read(checkpoint._identity_sha256)
    assert list(directory.glob("*.inflight"))
    assert len(ledger.free_slots()) == ledger.capacity - 1
    assert len(calls) == 1


def test_witness_failure_after_effect_retains_slot_and_marker(tmp_path):
    from assistx.mobile_physical_execution import MobileExecutionHold

    args, authority, checkpoint = make_mobile_checkpoint(tmp_path)
    task_id = args["plan"].fragments[0].work.task_id
    checkpoint.mark_in_flight(task_id, attempt_id="a" * 32, request_sha256="b" * 64)
    broker, planned, ledger, directory, bridge, calls = configured_broker(
        tmp_path, checkpoint, args
    )
    authority.fail = "offline"

    with pytest.raises(MobileExecutionHold):
        broker(args["profiles"][0], planned, time.monotonic() + 15)

    assert list(directory.glob("*.inflight"))
    assert len(ledger.free_slots()) == ledger.capacity - 1
    assert len(calls) == 1


def test_mobile_pre_dispatch_refusal_releases_unstarted_effect_lease(tmp_path):
    args, _, checkpoint = make_mobile_checkpoint(tmp_path)
    task_id = args["plan"].fragments[0].work.task_id
    checkpoint.mark_in_flight(task_id, attempt_id="a" * 32, request_sha256="b" * 64)
    broker, planned, ledger, directory, bridge, calls = configured_broker(
        tmp_path, checkpoint, args,
        pre_dispatch=lambda *_: False,
    )

    with pytest.raises(Exception):
        broker(args["profiles"][0], planned, time.monotonic() + 15)

    assert not list(directory.glob("*.inflight"))
    assert len(ledger.free_slots()) == ledger.capacity
    assert not calls



def test_mobile_effect_heartbeat_rechecks_broker_resource_guard(tmp_path):
    args, _, checkpoint = make_mobile_checkpoint(tmp_path)
    task_id = args["plan"].fragments[0].work.task_id
    checkpoint.mark_in_flight(task_id, attempt_id="a" * 32, request_sha256="b" * 64)
    allowed = [True]
    cancelled = []

    def upstream(runtime, call_id, slot, epoch, planned, deadline):
        allowed[0] = False
        time.sleep(0.08)
        return Terminal(
            call_id, runtime.pin.runtime_instance_id, runtime.generation,
            slot, epoch, args["profiles"][0].model, "late answer",
            planned.prompt_tokens, 32, "stop", True, False,
        )

    broker, planned, ledger, directory, bridge, calls = configured_broker(
        tmp_path, checkpoint, args,
        resource_guard=lambda *_: allowed[0],
        cancel_upstream=cancelled.append,
        upstream_override=upstream,
        heartbeat_seconds=0.02,
    )

    with pytest.raises(Exception):
        broker(args["profiles"][0], planned, time.monotonic() + 15)

    assert list(directory.glob("*.inflight"))
    assert len(ledger.free_slots()) == ledger.capacity - 1
    assert len(calls) == 1
    assert cancelled == calls
