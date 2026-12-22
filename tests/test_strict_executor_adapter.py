from __future__ import annotations

import os
from types import SimpleNamespace

from assistx import strict_executor_adapter


class _Client:
    pass


class _ImmediateProcess:
    def __init__(self, cmd, **kwargs):
        self.cmd = cmd
        self.kwargs = kwargs
        self.pid = 12345
        self.returncode = 0

    def poll(self):
        return 0

    def communicate(self):
        return "Session ID: hermes-session-1\nresult", ""


def _adapter():
    return SimpleNamespace(
        ASSISTX_URL="http://assistx.test",
        AGENT_ID="hermes-test",
        AGENT_CAPABILITIES=["terminal", "file"],
        HERMES_BIN="hermes",
        HERMES_MODEL="auto/code",
        HERMES_PROVIDER="assistx-router",
        HERMES_TIMEOUT=30,
        AssistXClient=_Client,
        run_hermes=lambda *_args, **_kwargs: {"success": False},
        call_self_task_llm=lambda *_args, **_kwargs: {"success": True},
    )


def test_task_token_is_child_process_only(monkeypatch):
    monkeypatch.setenv("ASSISTX_STRICT_EXECUTOR_AUTH", "true")
    monkeypatch.setenv("ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN", "bootstrap-secret")
    monkeypatch.setenv("ASSISTX_EXECUTOR_SERVICE_TOKEN", "router-service-secret")
    monkeypatch.setenv("AUTO_ROUTER_ADMIN_TOKEN", "admin-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "assistx-internal-service-token")
    created = {}

    def popen(cmd, **kwargs):
        process = _ImmediateProcess(cmd, **kwargs)
        created["process"] = process
        return process

    monkeypatch.setattr(strict_executor_adapter.subprocess, "Popen", popen)
    adapter = _adapter()
    strict_executor_adapter.install_strict_executor_adapter(adapter)
    client = adapter.AssistXClient()
    client.task_token = "claim-scoped-token"
    client.task_claims = {
        "task_id": "task-1",
        "claim_id": "claim-1",
        "agent_id": "hermes-test",
    }

    result = adapter.run_hermes("do the bounded task")
    child_env = created["process"].kwargs["env"]

    assert result["success"] is True
    assert result["session_id"] == "hermes-session-1"
    assert os.environ["OPENAI_API_KEY"] == "assistx-internal-service-token"
    assert child_env["OPENAI_API_KEY"] == "claim-scoped-token"
    assert child_env["HERMES_EXECUTOR_TOKEN"] == "claim-scoped-token"
    assert "ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN" not in child_env
    assert "ASSISTX_EXECUTOR_SERVICE_TOKEN" not in child_env
    assert "AUTO_ROUTER_ADMIN_TOKEN" not in child_env


def test_lease_loss_blocks_new_hermes_process(monkeypatch):
    monkeypatch.setenv("ASSISTX_STRICT_EXECUTOR_AUTH", "true")
    monkeypatch.setenv("ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN", "bootstrap-secret")
    adapter = _adapter()
    strict_executor_adapter.install_strict_executor_adapter(adapter)
    client = adapter.AssistXClient()
    client.task_token = "claim-scoped-token"
    client._lease_lost.set()

    result = adapter.run_hermes("must not start")
    assert result["success"] is False
    assert result["error"] == "executor_lease_lost"


def test_strata_v2_worker_is_claim_scoped_and_completes_only_verified_receipt(monkeypatch, tmp_path):
    import hashlib
    import json
    import time

    monkeypatch.setenv("ASSISTX_STRICT_EXECUTOR_AUTH", "true")
    monkeypatch.setenv("ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN", "bootstrap-secret")
    monkeypatch.setenv("ASSISTX_EXECUTOR_SERVICE_TOKEN", "service-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "internal-api-secret")
    sticky_tmp = tmp_path / "sticky-tmp"
    sticky_tmp.mkdir(mode=0o700)
    sticky_tmp.chmod(0o1777)
    monkeypatch.setattr(strict_executor_adapter.tempfile, "gettempdir", lambda: str(sticky_tmp))
    binary = tmp_path / "magnitude-strata-task-compute-v2"
    binary.write_text("test placeholder")
    binary.chmod(0o700)
    policy = tmp_path / "trusted-policy.json"
    policy.write_text("protected-policy-placeholder")
    policy.chmod(0o600)
    monkeypatch.setenv("ASSISTX_STRATA_TASK_V2_BIN", str(binary))
    monkeypatch.setenv("ASSISTX_STRATA_TRUSTED_POLICY", str(policy))
    policy_sha = hashlib.sha256(b"protected-policy-placeholder").hexdigest()
    monkeypatch.setenv("ASSISTX_STRATA_TRUSTED_POLICY_SHA256", policy_sha)
    monkeypatch.delenv("ASSISTX_STRATA_TASK_SPOOL_DIR", raising=False)

    created = {}
    claims = {
        "task_id": "task-v2", "claim_id": "claim-v2", "agent_id": "hermes-test",
        "scopes": ["heartbeat", "complete"],
        "projection_generation": 17, "owner_issuer": "https://owner.example",
        "owner_subject": "owner-17", "exp": int(time.time()) + 300,
    }
    body = {
        "field_name": "value", "row_index": 0,
        "source_envelope": {"body": {}}, "custody_envelope": {"body": {}},
        "replay_proof": {"body": {}}, "result_bytes": '{"rows":[{"value":38}]}',
    }

    result = {
        "schema": "assistx.strata-task-result.v2", "task_id": "task-v2",
        "claim_id": "claim-v2", "agent_id": "hermes-test", "projection_generation": 17,
        "execution_attempt": 2, "result": 38, "production_admission": False,
        "request_sha256": "a" * 64, "result_sha256": "b" * 64,
        "capability_id": "c" * 64, "dispatch_provenance_sha256": "d" * 64,
        "journal_head": "e" * 64,
        "export": {"complete": True, "read_only": True, "production_admission": False,
                   "journal_head": "e" * 64, "batch_head": "e" * 64,
                   "records": [{"receipt": "fixture"}]},
    }

    class WorkerProcess:
        pid = 54321
        returncode = 0
        def __init__(self, command, **kwargs):
            self.command = command
            self.kwargs = kwargs
            created["kwargs"] = kwargs
            created["command"] = command
            request = json.loads(open(command[1], encoding="utf-8").read())
            created["request"] = request
            for path in command[-2:]:
                with open(path, "xb") as output:
                    output.write(b"verified-test-receipt")
                os.chmod(path, 0o600)
        def poll(self):
            return 0
        def communicate(self, timeout=None):
            self.communicate_calls = getattr(self, "communicate_calls", 0) + 1
            assert timeout is not None and timeout > 0
            if self.communicate_calls == 1:
                raise strict_executor_adapter.subprocess.TimeoutExpired(
                    self.command, timeout, output="partial receipt", stderr=""
                )
            return json.dumps(result), ""

    monkeypatch.setattr(strict_executor_adapter.subprocess, "Popen", WorkerProcess)
    adapter = _adapter()
    strict_executor_adapter.install_strict_executor_adapter(adapter)
    client = adapter.AssistXClient()
    client.task_token = "scoped-task-token"
    client.task_claims = claims
    client._active_task_id = "task-v2"
    client._active_claim_id = "claim-v2"
    client._active_session_id = "session-v2"

    outcome = client.run_strata_task_v2("task-v2", "session-v2", {
        "execution_attempt": 2, "payload": {"sensorgraft_strata_v2": body},
    })
    assert outcome["success"] is True
    assert outcome["result"]["result"] == 38
    assert created["request"]["task_id"] == "task-v2"
    assert created["request"]["claim_id"] == "claim-v2"
    assert created["request"]["owner_subject"] == "owner-17"
    assert created["request"]["projection_generation"] == 17
    assert created["request"]["execution_attempt"] == 2
    assert created["request"]["source_envelope"] == body["source_envelope"]
    assert created["kwargs"]["env"]["PATH"] == os.environ["PATH"]
    assert "scoped-task-token" not in " ".join(created["command"])
    assert "bootstrap-secret" not in " ".join(created["command"])
    child_env = created["kwargs"]["env"]
    assert child_env["PATH"] == os.environ["PATH"]
    assert "ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN" not in child_env
    assert "ASSISTX_EXECUTOR_SERVICE_TOKEN" not in child_env
    assert "OPENAI_API_KEY" not in child_env
    expected_env_keys = ("PATH", "HOME", "LANG", "LC_ALL", "LD_LIBRARY_PATH")
    assert list(child_env) == [key for key in expected_env_keys if os.environ.get(key) is not None]
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "magnitude-strata-task-compute-v2", "sticky-tmp", "trusted-policy.json"
    ]
    assert list(sticky_tmp.iterdir()) == []

    # The client independently binds the native page head to the top-level
    # receipt and rejects mismatched/replayed terminal evidence.
    result["export"]["batch_head"] = "f" * 64
    rejected_receipt = client.run_strata_task_v2(
        "task-v2", "session-v2", {
            "execution_attempt": 2, "payload": {"sensorgraft_strata_v2": body}
        }
    )
    assert rejected_receipt["success"] is False
    assert rejected_receipt["error"] == "strata_v2_result_identity_or_receipt_mismatch"


def test_strata_v2_worker_refuses_unbound_claim_and_untrusted_payload(monkeypatch):
    import time
    monkeypatch.setenv("ASSISTX_STRICT_EXECUTOR_AUTH", "true")
    monkeypatch.setenv("ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN", "bootstrap-secret")
    called = []
    monkeypatch.setattr(strict_executor_adapter.subprocess, "Popen", lambda *a, **k: called.append(a))
    adapter = _adapter()
    strict_executor_adapter.install_strict_executor_adapter(adapter)
    client = adapter.AssistXClient()
    client.task_token = "scoped"
    client.task_claims = {"task_id": "task-v2", "claim_id": "claim-v2", "agent_id": "hermes-test",
                          "scopes": ["heartbeat", "complete"],
                          "projection_generation": 1, "owner_issuer": "https://owner.example",
                          "owner_subject": "owner", "exp": int(time.time()) + 300}
    client._active_task_id = "other-task"
    unbound = client.run_strata_task_v2("task-v2", "session", {"execution_attempt": 1})
    assert unbound["error"] == "active_executor_claim_required"
    client._active_task_id = "task-v2"
    client._active_claim_id = "claim-v2"
    client._active_session_id = "session"
    bad = {"sensorgraft_strata_v2": {"source_envelope": {}, "trust_bundle": {}}}
    rejected = client.run_strata_task_v2(
        "task-v2", "session", {"execution_attempt": 1, "payload": bad}
    )
    assert rejected["error"] == "sensorgraft_strata_v2_payload_shape_invalid"
    assert called == []


def test_process_task_routes_explicit_sensorgraph_kind_to_native_worker(monkeypatch):
    from assistx.agents import hermes_agent_adapter

    calls = []
    class ClaimedClient:
        def strata_task_v2_ready(self):
            calls.append(("preflight", "ready"))
            return True, "ready"
        def claim_task(self, task_id, session_id):
            calls.append(("claim", task_id, session_id))
            return {"claimed": True, "task": {"id": task_id, "claim_id": "claim-v2"}}
        def heartbeat(self, task_id, session_id, claim_id):
            calls.append(("heartbeat", task_id, claim_id))
        def run_strata_task_v2(self, task_id, session_id, task):
            calls.append(("native", task_id, task["execution_attempt"]))
            return {"success": True, "elapsed": 0.02,
                    "result": {"schema": "assistx.strata-task-result.v2", "result": 38}}
        def complete_task(self, **kwargs):
            calls.append(("complete", kwargs["status"], kwargs["claim_id"], kwargs["result"]))

    task = {"id": "sensor-task", "kind": "sensorgraft_strata_v2", "title": "SensorGraph query",
            "execution_attempt": 4, "payload": {"sensorgraft_strata_v2": {"field_name": "value"}}}
    hermes_agent_adapter.process_task(ClaimedClient(), task)
    assert [call[0] for call in calls] == ["preflight", "claim", "heartbeat", "native", "complete"]
    completion = calls[-1]
    assert completion[1] == "DONE"
    assert completion[2] == "claim-v2"
    assert completion[3]["native_execution"]["result"] == 38


def test_process_task_persists_native_worker_failure_under_same_claim():
    from assistx.agents import hermes_agent_adapter

    calls = []
    class FailedClient:
        def strata_task_v2_ready(self):
            return True, "ready"
        def claim_task(self, task_id, session_id):
            return {"claimed": True, "task": {"id": task_id, "claim_id": "claim-v2-fail"}}
        def heartbeat(self, task_id, session_id, claim_id):
            calls.append(("heartbeat", claim_id))
        def run_strata_task_v2(self, task_id, session_id, task):
            return {"success": False, "error": "strata_v2_binary_not_provisioned"}
        def complete_task(self, **kwargs):
            calls.append(("complete", kwargs["status"], kwargs["claim_id"], kwargs["result"]))

    task = {"id": "sensor-task-fail", "kind": "sensorgraft_strata_v2",
            "execution_attempt": 1, "payload": {}}
    hermes_agent_adapter.process_task(FailedClient(), task)
    assert calls[0] == ("heartbeat", "claim-v2-fail")
    assert calls[1][1:3] == ("FAILED", "claim-v2-fail")
    assert calls[1][3]["error"] == "strata_v2_binary_not_provisioned"


def test_strata_v2_native_child_is_terminated_on_midstream_lease_loss(monkeypatch, tmp_path):
    import hashlib
    import json
    import time

    monkeypatch.setenv("ASSISTX_STRICT_EXECUTOR_AUTH", "true")
    monkeypatch.setenv("ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN", "bootstrap-secret")
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    spool.chmod(0o700)
    binary = tmp_path / "magnitude-strata-task-compute-v2"
    binary.write_text("test placeholder")
    binary.chmod(0o700)
    policy = tmp_path / "trusted-policy.json"
    policy.write_text("protected-policy-placeholder")
    policy.chmod(0o600)
    monkeypatch.setenv("ASSISTX_STRATA_TASK_V2_BIN", str(binary))
    monkeypatch.setenv("ASSISTX_STRATA_TRUSTED_POLICY", str(policy))
    policy_sha = hashlib.sha256(b"protected-policy-placeholder").hexdigest()
    monkeypatch.setenv("ASSISTX_STRATA_TRUSTED_POLICY_SHA256", policy_sha)
    monkeypatch.setenv("ASSISTX_STRATA_TASK_SPOOL_DIR", str(spool))

    adapter = _adapter()
    strict_executor_adapter.install_strict_executor_adapter(adapter)
    client = adapter.AssistXClient()
    client.task_token = "scoped-task-token"
    client.task_claims = {
        "task_id": "task-v2", "claim_id": "claim-v2", "agent_id": "hermes-test",
        "scopes": ["heartbeat", "complete"], "projection_generation": 17,
        "owner_issuer": "https://owner.example", "owner_subject": "owner-17",
        "exp": int(time.time()) + 300,
    }
    client._active_task_id = "task-v2"
    client._active_claim_id = "claim-v2"
    client._active_session_id = "session-v2"
    killed = []

    class LeaseLostProcess:
        pid = 54322
        returncode = None
        def __init__(self, command, **kwargs):
            self.command = command
            self.kwargs = kwargs
            self.calls = 0
        def poll(self):
            return None
        def communicate(self, timeout=None):
            self.calls += 1
            if self.calls == 1:
                client._lease_lost.set()
                raise strict_executor_adapter.subprocess.TimeoutExpired(self.command, timeout)
            return "", "child terminated after lease loss"

    monkeypatch.setattr(strict_executor_adapter.subprocess, "Popen", LeaseLostProcess)
    monkeypatch.setattr(strict_executor_adapter, "_terminate_process", lambda proc: killed.append(proc))
    outcome = client.run_strata_task_v2("task-v2", "session-v2", {
        "execution_attempt": 1,
        "payload": {"sensorgraft_strata_v2": {
            "field_name": "value", "row_index": 0,
            "source_envelope": {}, "custody_envelope": {}, "replay_proof": {},
            "result_bytes": '{"rows":[{"value":38}]}',
        }},
    })
    assert outcome["success"] is False
    assert outcome["error"] == "executor_lease_lost"
    assert len(killed) == 1
    assert client._active_process is None
    assert list(spool.iterdir()) == []



def test_strata_v2_unexpected_pipe_error_terminates_and_reaps_child(monkeypatch, tmp_path):
    import hashlib
    import signal
    import time

    monkeypatch.setenv("ASSISTX_STRICT_EXECUTOR_AUTH", "true")
    monkeypatch.setenv("ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN", "bootstrap-secret")
    spool = tmp_path / "spool"
    spool.mkdir(mode=0o700)
    spool.chmod(0o700)
    binary = tmp_path / "magnitude-strata-task-compute-v2"
    binary.write_text("test placeholder")
    binary.chmod(0o700)
    policy = tmp_path / "trusted-policy.json"
    policy.write_text("protected-policy-placeholder")
    policy.chmod(0o600)
    monkeypatch.setenv("ASSISTX_STRATA_TASK_V2_BIN", str(binary))
    monkeypatch.setenv("ASSISTX_STRATA_TRUSTED_POLICY", str(policy))
    policy_sha = hashlib.sha256(b"protected-policy-placeholder").hexdigest()
    monkeypatch.setenv("ASSISTX_STRATA_TRUSTED_POLICY_SHA256", policy_sha)
    monkeypatch.setenv("ASSISTX_STRATA_TASK_SPOOL_DIR", str(spool))

    adapter = _adapter()
    strict_executor_adapter.install_strict_executor_adapter(adapter)
    client = adapter.AssistXClient()
    client.task_token = "scoped-task-token"
    client.task_claims = {
        "task_id": "task-v2", "claim_id": "claim-v2", "agent_id": "hermes-test",
        "scopes": ["heartbeat", "complete"], "projection_generation": 17,
        "owner_issuer": "https://owner.example", "owner_subject": "owner-17",
        "exp": int(time.time()) + 300,
    }
    client._active_task_id = "task-v2"
    client._active_claim_id = "claim-v2"
    client._active_session_id = "session-v2"
    killed = []

    class BrokenPipeProcess:
        pid = 54323
        def __init__(self, command, **kwargs):
            self.command = command
            self.returncode = None
        def poll(self):
            return self.returncode
        def communicate(self, timeout=None):
            raise OSError("synthetic pipe failure")

    process = BrokenPipeProcess
    def popen(command, **kwargs):
        instance = process(command, **kwargs)
        killed.append(instance)
        return instance
    monkeypatch.setattr(strict_executor_adapter.subprocess, "Popen", popen)
    def terminate(proc):
        proc.returncode = -signal.SIGKILL
        killed.append("terminated")
    monkeypatch.setattr(strict_executor_adapter, "_terminate_process", terminate)

    outcome = client.run_strata_task_v2("task-v2", "session-v2", {
        "execution_attempt": 1,
        "payload": {"sensorgraft_strata_v2": {
            "field_name": "value", "row_index": 0,
            "source_envelope": {}, "custody_envelope": {}, "replay_proof": {},
            "result_bytes": '{"rows":[{"value":38}]}',
        }},
    })
    assert outcome["success"] is False
    assert outcome["error"] == "strata_v2_worker_error:OSError"
    assert killed[-1] == "terminated"
    assert client._active_process is None
    assert list(spool.iterdir()) == []



def test_process_task_leaves_v2_task_unclaimed_when_policy_is_not_provisioned():
    from assistx.agents import hermes_agent_adapter

    calls = []
    class NotReadyClient:
        def strata_task_v2_ready(self):
            return False, "strata_v2_trust_policy_not_provisioned"
        def claim_task(self, task_id, session_id):
            calls.append(("claim", task_id))
            raise AssertionError("task must remain unclaimed until trust is provisioned")

    task = {"id": "sensor-task-held", "kind": "sensorgraft_strata_v2",
            "execution_attempt": 1, "payload": {}}
    hermes_agent_adapter.process_task(NotReadyClient(), task)
    assert calls == []


def test_strata_v2_readiness_requires_owner_only_policy_and_private_spool(monkeypatch, tmp_path):
    import hashlib
    monkeypatch.setenv("ASSISTX_STRICT_EXECUTOR_AUTH", "true")
    monkeypatch.setenv("ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN", "bootstrap-secret")
    private_dir = tmp_path / "private"
    private_dir.mkdir(mode=0o700)
    private_dir.chmod(0o700)
    monkeypatch.setenv("ASSISTX_STRATA_TASK_V2_BIN", str(private_dir / "worker"))
    monkeypatch.setenv("ASSISTX_STRATA_TRUSTED_POLICY", str(private_dir / "policy.json"))
    monkeypatch.setenv("ASSISTX_STRATA_TRUSTED_POLICY_SHA256", hashlib.sha256(b"policy").hexdigest())
    monkeypatch.delenv("ASSISTX_STRATA_TASK_SPOOL_DIR", raising=False)
    monkeypatch.setattr(strict_executor_adapter.tempfile, "gettempdir", lambda: "/tmp")
    worker = private_dir / "worker"
    worker.write_text("worker")
    worker.chmod(0o700)
    policy = private_dir / "policy.json"
    policy.write_text("policy")
    policy.chmod(0o600)
    adapter = _adapter()
    strict_executor_adapter.install_strict_executor_adapter(adapter)
    client = adapter.AssistXClient()
    ready, reason = client.strata_task_v2_ready()
    assert ready is True, reason
    assert reason == "ready"
    policy.chmod(0o644)
    ready, reason = client.strata_task_v2_ready()
    assert ready is False
    assert reason == "strata_v2_policy_file_must_be_private_regular_single_link_and_bounded"
    policy.chmod(0o600)
    policy.write_text("different-policy")
    ready, reason = client.strata_task_v2_ready()
    assert ready is False
    assert reason == "strata_v2_policy_digest_mismatch"



def test_process_task_does_not_complete_after_native_lease_loss():
    from assistx.agents import hermes_agent_adapter

    calls = []
    class LeaseLostClient:
        def strata_task_v2_ready(self):
            return True, "ready"
        def claim_task(self, task_id, session_id):
            return {"claimed": True, "task": {"id": task_id, "claim_id": "claim-v2-lost"}}
        def heartbeat(self, task_id, session_id, claim_id):
            calls.append(("heartbeat", claim_id))
        def run_strata_task_v2(self, task_id, session_id, task):
            return {"success": False, "error": "executor_lease_lost"}
        def clear_task_credential(self):
            calls.append(("clear_credentials",))
        def complete_task(self, **kwargs):
            calls.append(("complete", kwargs))
            raise AssertionError("fenced claim must not submit a stale completion")

    task = {"id": "sensor-task-lease-lost", "kind": "sensorgraft_strata_v2",
            "execution_attempt": 1, "payload": {}}
    hermes_agent_adapter.process_task(LeaseLostClient(), task)
    assert calls == [("heartbeat", "claim-v2-lost"), ("clear_credentials",)]
