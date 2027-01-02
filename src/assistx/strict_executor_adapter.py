from __future__ import annotations

import hashlib
import json
import logging
import os
import signal
import stat
import subprocess
import tempfile
import threading
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)

_PATCH_LOCK = threading.RLock()
_CLIENT_LOCK = threading.RLock()


def _truthy(name: str, default: str = "false") -> bool:
    return os.getenv(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _terminate_process(proc: subprocess.Popen[str], grace_seconds: float = 3.0) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:  # pragma: no cover - production executor is Linux
            proc.terminate()
        proc.wait(timeout=max(0.1, grace_seconds))
        return
    except (ProcessLookupError, subprocess.TimeoutExpired):
        pass
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:  # pragma: no cover
            proc.kill()
    except ProcessLookupError:
        pass


def install_strict_executor_adapter(adapter: Any) -> None:
    """Install the claim-scoped Hermes executor contract.

    Bootstrap credentials can poll and claim only. A successful claim is exchanged
    for a short-lived task token. The token is supplied only to the Hermes child
    process and is never written into the worker's global environment. Continuous
    heartbeats fence execution; lease loss actively terminates the process group and
    prevents authoritative completion.
    """

    if not _truthy("ASSISTX_STRICT_EXECUTOR_AUTH", "true"):
        return
    if getattr(adapter, "_strict_executor_auth_installed", False):
        return

    original_self_task_call = adapter.call_self_task_llm

    def client_init(self, base_url=adapter.ASSISTX_URL, username=None, password=None):
        del username, password
        self.base_url = str(base_url).rstrip("/")
        self.bootstrap_token = os.getenv("ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN", "").strip()
        if not self.bootstrap_token:
            raise RuntimeError("ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN is required in strict executor mode")
        self.task_token = ""
        self.task_claims: dict[str, Any] = {}
        self._heartbeat_stop = threading.Event()
        self._lease_lost = threading.Event()
        self._heartbeat_thread: threading.Thread | None = None
        self._heartbeat_failures = 0
        self._active_task_id = ""
        self._active_claim_id = ""
        self._active_session_id = ""
        self._active_process: subprocess.Popen[str] | None = None
        with _CLIENT_LOCK:
            adapter._strict_executor_client = self

    def token_for_path(self, path: str) -> str:
        if (
            path.startswith("/api/agent/tasks")
            or path.endswith("/claim")
            or path.startswith("/api/executor/claims/")
        ):
            return self.bootstrap_token
        return self.task_token

    def client_request(self, method: str, path: str, **kwargs):
        url = f"{self.base_url}{path}"
        kwargs.setdefault("timeout", 30)
        headers = dict(kwargs.pop("headers", {}) or {})
        token = token_for_path(self, path)
        if not token:
            raise RuntimeError(f"no scoped executor credential is available for {path}")
        headers["Authorization"] = f"Bearer {token}"
        headers["X-AssistX-Agent-Id"] = adapter.AGENT_ID
        response = requests.request(method, url, headers=headers, **kwargs)
        response.raise_for_status()
        return response.json()

    def stop_heartbeat(self) -> None:
        self._heartbeat_stop.set()
        thread = self._heartbeat_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._heartbeat_thread = None

    def heartbeat_once(self, status: str = "RUNNING") -> None:
        client_request(
            self,
            "POST",
            f"/api/tasks/{self._active_task_id}/heartbeat",
            json={
                "agent_id": adapter.AGENT_ID,
                "status": status,
                "session_id": self._active_session_id,
                "claim_id": self._active_claim_id,
                "lease_seconds": int(os.getenv("HERMES_LEASE_SECONDS", "900")),
            },
            timeout=15,
        )

    def mark_lease_lost(self, reason: str) -> None:
        if self._lease_lost.is_set():
            return
        self._lease_lost.set()
        self._heartbeat_stop.set()
        proc = self._active_process
        if proc is not None:
            _terminate_process(proc)
        logger.error(
            "strict executor lease lost task=%s claim=%s reason=%s",
            self._active_task_id,
            self._active_claim_id,
            reason,
        )

    def heartbeat_loop(self) -> None:
        lease_seconds = max(60, int(os.getenv("HERMES_LEASE_SECONDS", "900")))
        interval = min(120, max(15, lease_seconds // 3))
        max_failures = max(1, int(os.getenv("HERMES_HEARTBEAT_MAX_FAILURES", "3")))
        while not self._heartbeat_stop.wait(interval):
            try:
                heartbeat_once(self)
                self._heartbeat_failures = 0
            except Exception as exc:
                self._heartbeat_failures += 1
                logger.warning(
                    "strict executor heartbeat failed task=%s claim=%s failures=%s: %s",
                    self._active_task_id,
                    self._active_claim_id,
                    self._heartbeat_failures,
                    exc,
                )
                if self._heartbeat_failures >= max_failures:
                    mark_lease_lost(self, "heartbeat_failure_budget_exhausted")
                    return

    def start_heartbeat(self, task_id: str, session_id: str, claim_id: str) -> None:
        stop_heartbeat(self)
        self._heartbeat_stop = threading.Event()
        self._lease_lost = threading.Event()
        self._heartbeat_failures = 0
        self._active_task_id = task_id
        self._active_claim_id = claim_id
        self._active_session_id = session_id
        heartbeat_once(self)
        self._heartbeat_thread = threading.Thread(
            target=heartbeat_loop,
            args=(self,),
            name=f"hermes-lease-{task_id[:16]}",
            daemon=True,
        )
        self._heartbeat_thread.start()

    def clear_task_credential(self) -> None:
        stop_heartbeat(self)
        proc = self._active_process
        if proc is not None and proc.poll() is None:
            _terminate_process(proc)
        self._active_process = None
        self.task_token = ""
        self.task_claims = {}
        self._active_task_id = ""
        self._active_claim_id = ""
        self._active_session_id = ""

    def claim_task(self, task_id: str, session_id: str):
        try:
            result = client_request(
                self,
                "POST",
                f"/api/tasks/{task_id}/claim",
                json={
                    "agent_id": adapter.AGENT_ID,
                    "capabilities": adapter.AGENT_CAPABILITIES,
                    "session_id": session_id,
                    "lease_seconds": int(os.getenv("HERMES_LEASE_SECONDS", "900")),
                },
            )
            if not result.get("claimed"):
                return None
            claimed_task = result.get("task") or {}
            claim_id = str(claimed_task.get("claim_id") or result.get("claim_id") or "")
            if not claim_id:
                raise RuntimeError("AssistX claim response did not contain claim_id")
            issued = client_request(
                self,
                "POST",
                f"/api/executor/claims/{task_id}/token",
                json={"agent_id": adapter.AGENT_ID, "claim_id": claim_id},
            )
            token = str(issued.get("token") or "")
            claims = dict(issued.get("claims") or {})
            if not token:
                raise RuntimeError("AssistX did not issue an executor task token")
            if (
                str(claims.get("task_id") or "") != task_id
                or str(claims.get("claim_id") or "") != claim_id
                or str(claims.get("agent_id") or "") != adapter.AGENT_ID
            ):
                raise RuntimeError("AssistX issued a token for a different claim identity")
            self.task_token = token
            self.task_claims = claims
            start_heartbeat(self, task_id, session_id, claim_id)
            return result
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 409:
                logger.info("Task %s already claimed or token issuance was fenced", task_id)
                clear_task_credential(self)
                return None
            raise

    def strata_task_v2_ready(self) -> tuple[bool, str]:
        """Check deployment prerequisites before the poller claims a V2 task."""
        binary = os.getenv("ASSISTX_STRATA_TASK_V2_BIN", "").strip()
        policy = os.getenv("ASSISTX_STRATA_TRUSTED_POLICY", "").strip()
        policy_sha = os.getenv("ASSISTX_STRATA_TRUSTED_POLICY_SHA256", "").strip()
        spool_override = os.getenv("ASSISTX_STRATA_TASK_SPOOL_DIR", "").strip()
        spool = spool_override or tempfile.gettempdir()
        if not binary or not os.path.isabs(binary) or not os.access(binary, os.X_OK):
            return False, "strata_v2_binary_not_provisioned"
        try:
            binary_stat = os.stat(binary, follow_symlinks=False)
        except OSError:
            return False, "strata_v2_binary_not_provisioned"
        if not stat.S_ISREG(binary_stat.st_mode):
            return False, "strata_v2_binary_must_be_regular_file"
        if not policy or not os.path.isabs(policy):
            return False, "strata_v2_trust_policy_not_provisioned"
        if len(policy_sha) != 64 or any(char not in "0123456789abcdef" for char in policy_sha):
            return False, "strata_v2_trust_policy_digest_invalid"
        try:
            parent = os.path.dirname(policy)
            parent_stat = os.stat(parent, follow_symlinks=False)
            spool_stat = os.stat(spool, follow_symlinks=False)
        except OSError:
            return False, "strata_v2_private_input_or_spool_unavailable"
        if (
            not stat.S_ISDIR(parent_stat.st_mode)
            or parent_stat.st_uid != os.geteuid()
            or stat.S_IMODE(parent_stat.st_mode) & 0o077
        ):
            return False, "strata_v2_policy_parent_must_be_private_and_owned"
        policy_fd = -1
        try:
            policy_fd = os.open(policy, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
            policy_stat = os.fstat(policy_fd)
            if (
                not stat.S_ISREG(policy_stat.st_mode)
                or policy_stat.st_uid != os.geteuid()
                or policy_stat.st_nlink != 1
                or stat.S_IMODE(policy_stat.st_mode) & 0o077
                or not 0 < policy_stat.st_size <= 65536
            ):
                return False, "strata_v2_policy_file_must_be_private_regular_single_link_and_bounded"
            digest = hashlib.sha256()
            total = 0
            while True:
                chunk = os.read(policy_fd, 8192)
                if not chunk:
                    break
                total += len(chunk)
                if total > 65536:
                    return False, "strata_v2_policy_file_exceeds_size_bound"
                digest.update(chunk)
            if total != policy_stat.st_size:
                return False, "strata_v2_policy_file_changed_during_preflight"
            if digest.hexdigest() != policy_sha:
                return False, "strata_v2_policy_digest_mismatch"
        except OSError:
            return False, "strata_v2_policy_file_unavailable_or_symlinked"
        finally:
            if policy_fd >= 0:
                os.close(policy_fd)
        if not stat.S_ISDIR(spool_stat.st_mode):
            return False, "strata_v2_spool_parent_not_directory"
        if spool_override and (
            spool_stat.st_uid != os.geteuid() or stat.S_IMODE(spool_stat.st_mode) & 0o077
        ):
            return False, "strata_v2_spool_must_be_private_and_owned"
        if not spool_override and not (stat.S_IMODE(spool_stat.st_mode) & stat.S_ISVTX):
            return False, "strata_v2_default_temp_parent_must_be_sticky"
        return True, "ready"

    def run_strata_task_v2(self, task_id: str, session_id: str, task: dict[str, Any]) -> dict[str, Any]:
        """Run the native SensorGraph worker under the current live AssistX claim.

        Only the claim-authenticated poller calls this after claim_task(). Trust
        policy and binary paths are service configuration, never task fields.
        The task token stays in this process; the native child receives no API
        credential and cannot create or complete AssistX claims.
        """
        if (task_id != self._active_task_id or session_id != self._active_session_id
                or not self.task_token or self._lease_lost.is_set()):
            return {"success": False, "error": "active_executor_claim_required"}
        claims = dict(self.task_claims)
        # The token issuer intentionally omits jti from the response's metadata
        # projection, while the signed bearer itself retains it. The API's live
        # JWT middleware validates that signature/JTI on every heartbeat and
        # completion; do not require a field that the issuer never returns here.
        required_scopes = {"heartbeat", "complete"}
        scopes = claims.get("scopes")
        if (claims.get("task_id") != task_id or claims.get("claim_id") != self._active_claim_id
                or claims.get("agent_id") != adapter.AGENT_ID
                or not required_scopes.issubset(set(scopes or []))
                or type(claims.get("projection_generation")) is not int
                or claims["projection_generation"] <= 0
                or type(claims.get("exp")) is not int or claims["exp"] <= int(time.time()) + 5):
            return {"success": False, "error": "executor_claim_scope_or_expiry_invalid"}
        owner_issuer = claims.get("owner_issuer")
        owner_subject = claims.get("owner_subject")
        if (not isinstance(owner_issuer, str) or not owner_issuer
                or not isinstance(owner_subject, str) or not owner_subject):
            return {"success": False, "error": "canonical_task_owner_claim_missing"}

        task_body = task.get("payload") or task.get("payload_json") or {}
        if isinstance(task_body, str):
            try:
                task_body = json.loads(task_body)
            except json.JSONDecodeError:
                task_body = {}
        if not isinstance(task_body, dict):
            return {"success": False, "error": "invalid_task_payload"}
        evidence = task_body.get("sensorgraft_strata_v2")
        if not isinstance(evidence, dict):
            return {"success": False, "error": "sensorgraft_strata_v2_payload_missing"}
        allowed = {"field_name", "row_index", "source_envelope", "custody_envelope", "replay_proof", "result_bytes"}
        if set(evidence) != allowed:
            return {"success": False, "error": "sensorgraft_strata_v2_payload_shape_invalid"}
        execution_attempt = task.get("execution_attempt")
        if type(execution_attempt) is not int or execution_attempt <= 0:
            return {"success": False, "error": "task_execution_attempt_invalid"}

        ready, readiness_error = strata_task_v2_ready(self)
        if not ready:
            return {"success": False, "error": readiness_error}
        binary = os.getenv("ASSISTX_STRATA_TASK_V2_BIN", "").strip()
        policy = os.getenv("ASSISTX_STRATA_TRUSTED_POLICY", "").strip()
        policy_sha = os.getenv("ASSISTX_STRATA_TRUSTED_POLICY_SHA256", "").strip()
        spool_override = os.getenv("ASSISTX_STRATA_TASK_SPOOL_DIR", "").strip()
        # The container's default /tmp must be sticky; each invocation gets a
        # separate owner-only TemporaryDirectory beneath it.
        spool = spool_override or tempfile.gettempdir()

        request = {
            "schema": "assistx.strata-task.v2", "task_id": task_id,
            "claim_id": self._active_claim_id, "agent_id": adapter.AGENT_ID,
            "owner_issuer": owner_issuer, "owner_subject": owner_subject,
            "projection_generation": claims["projection_generation"],
            "execution_attempt": execution_attempt, **evidence,
        }
        proc: subprocess.Popen[str] | None = None
        try:
            request_bytes = json.dumps(
                request, ensure_ascii=False, separators=(",", ":"), allow_nan=False
            ).encode("utf-8")
            if not request_bytes or len(request_bytes) > 1_048_576:
                return {"success": False, "error": "strata_v2_request_size_invalid"}
            with tempfile.TemporaryDirectory(prefix="assistx-strata-v2-", dir=spool) as directory:
                request_path = os.path.join(directory, "request.json")
                journal_path = os.path.join(directory, "receipt.journal")
                snapshot_path = os.path.join(directory, "snapshot.journal")
                fd = os.open(request_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                with os.fdopen(fd, "wb") as stream:
                    stream.write(request_bytes)
                    stream.flush()
                    os.fsync(stream.fileno())
                now_unix = str(int(time.time()))
                command = [binary, request_path, policy, policy_sha, now_unix, journal_path, snapshot_path]
                remaining = max(0, claims["exp"] - int(time.time()) - 3)
                timeout = min(max(1, int(os.getenv("ASSISTX_STRATA_TASK_TIMEOUT", "240"))), remaining)
                if timeout < 5:
                    return {"success": False, "error": "executor_claim_too_close_to_expiry"}
                started = time.monotonic()
                child_env = {
                    key: os.environ[key]
                    for key in ("PATH", "HOME", "LANG", "LC_ALL", "LD_LIBRARY_PATH")
                    if os.environ.get(key) is not None
                }
                proc = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    env=child_env,
                    start_new_session=(os.name == "posix"),
                )
                self._active_process = proc
                error = ""
                stdout = stderr = ""
                deadline = started + timeout
                while True:
                    if self._lease_lost.is_set():
                        error = "executor_lease_lost"
                        _terminate_process(proc)
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        error = "timeout"
                        _terminate_process(proc)
                        break
                    try:
                        # communicate() drains both pipes while waiting; polling
                        # first can deadlock when a receipt/export fills stdout.
                        stdout, stderr = proc.communicate(timeout=min(0.2, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        continue
                if error:
                    stdout, stderr = proc.communicate()
                self._active_process = None
                elapsed = time.monotonic() - started
                if error:
                    return {"success": False, "error": error, "stderr": (stderr or "")[-4000:], "elapsed": elapsed}
                if proc.returncode != 0:
                    return {
                        "success": False,
                        "error": f"strata_v2_exit_{proc.returncode}",
                        "stderr": (stderr or "")[-4000:],
                        "elapsed": elapsed,
                    }
                if self._lease_lost.is_set() or not self.task_token:
                    return {"success": False, "error": "executor_lease_lost", "elapsed": elapsed}
                try:
                    result = json.loads(stdout or "")
                except json.JSONDecodeError:
                    return {
                        "success": False,
                        "error": "strata_v2_invalid_result_json",
                        "stderr": (stderr or "")[-4000:],
                        "elapsed": elapsed,
                    }
                export = result.get("export") if isinstance(result, dict) else None
                records = export.get("records") if isinstance(export, dict) else None
                journal_head = result.get("journal_head") if isinstance(result, dict) else None
                def valid_hash(value: Any) -> bool:
                    return (
                        isinstance(value, str)
                        and len(value) == 64
                        and all(char in "0123456789abcdef" for char in value)
                    )
                if (
                    not isinstance(result, dict)
                    or result.get("schema") != "assistx.strata-task-result.v2"
                    or result.get("task_id") != task_id
                    or result.get("claim_id") != self._active_claim_id
                    or result.get("agent_id") != adapter.AGENT_ID
                    or result.get("projection_generation") != claims["projection_generation"]
                    or result.get("execution_attempt") != execution_attempt
                    or result.get("production_admission") is not False
                    or not valid_hash(journal_head)
                    or not valid_hash(result.get("request_sha256"))
                    or not valid_hash(result.get("result_sha256"))
                    or not valid_hash(result.get("capability_id"))
                    or not valid_hash(result.get("dispatch_provenance_sha256"))
                    or not isinstance(export, dict)
                    or export.get("complete") is not True
                    or export.get("production_admission") is not False
                    or export.get("read_only") is not True
                    or export.get("journal_head") != journal_head
                    or export.get("batch_head") != journal_head
                    or not isinstance(records, list)
                    or len(records) != 1
                ):
                    return {
                        "success": False,
                        "error": "strata_v2_result_identity_or_receipt_mismatch",
                        "elapsed": elapsed,
                    }
                for output_path in (journal_path, snapshot_path):
                    output_stat = os.stat(output_path, follow_symlinks=False)
                    if (not stat.S_ISREG(output_stat.st_mode) or output_stat.st_uid != os.geteuid()
                            or output_stat.st_nlink != 1 or stat.S_IMODE(output_stat.st_mode) & 0o077
                            or output_stat.st_size <= 0):
                        return {"success": False, "error": "strata_v2_receipt_file_invalid", "elapsed": elapsed}
                return {
                    "success": True,
                    "result": result,
                    "output": json.dumps(result, separators=(",", ":")),
                    "elapsed": elapsed,
                }
        except Exception as exc:
            if proc is not None:
                try:
                    if proc.poll() is None:
                        _terminate_process(proc)
                    proc.communicate(timeout=2.0)
                except Exception:
                    logger.exception("failed to reap SensorGraph V2 child task=%s", task_id)
            self._active_process = None
            logger.exception("SensorGraph V2 worker failed task=%s", task_id)
            return {"success": False, "error": f"strata_v2_worker_error:{type(exc).__name__}", "elapsed": 0.0}

    def get_context(self, task_id: str, query: str):
        if self._lease_lost.is_set():
            return {}
        try:
            result = client_request(
                self,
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
        except requests.RequestException as exc:
            logger.warning("Context lookup failed for task %s: %s", task_id, exc)
            return {}

    def heartbeat(self, task_id: str, session_id: str, claim_id: str, status: str = "RUNNING") -> None:
        if (
            task_id != self._active_task_id
            or claim_id != self._active_claim_id
            or session_id != self._active_session_id
        ):
            raise RuntimeError("heartbeat identity does not match active executor claim")
        heartbeat_once(self, status)

    def complete_task(
        self,
        task_id: str,
        session_id: str,
        status: str,
        summary=None,
        result=None,
        claim_id=None,
    ) -> None:
        try:
            stop_heartbeat(self)
            if self._lease_lost.is_set():
                logger.error(
                    "refusing authoritative completion after lease loss task=%s claim=%s",
                    task_id,
                    claim_id,
                )
                return
            client_request(
                self,
                "POST",
                f"/api/tasks/{task_id}/complete",
                json={
                    "agent_id": adapter.AGENT_ID,
                    "status": status,
                    "summary": summary or "",
                    "result": result or {},
                    "session_id": session_id,
                    "claim_id": claim_id,
                },
            )
        finally:
            clear_task_credential(self)

    def strict_run_hermes(
        prompt: str,
        timeout: int | None = None,
        model: str | None = None,
        provider: str | None = None,
        toolsets: str | None = None,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        with _CLIENT_LOCK:
            client = getattr(adapter, "_strict_executor_client", None)
        if client is None or not client.task_token:
            return {
                "success": False,
                "error": "executor_task_token_missing",
                "output": "",
                "session_id": None,
                "elapsed": 0.0,
            }
        if client._lease_lost.is_set():
            return {
                "success": False,
                "error": "executor_lease_lost",
                "output": "",
                "session_id": None,
                "elapsed": 0.0,
            }

        effective_timeout = int(timeout or getattr(adapter, "HERMES_TIMEOUT", 300))
        cmd = [
            adapter.HERMES_BIN,
            "chat",
            "-q",
            prompt,
            "--quiet",
            "--pass-session-id",
            "--max-turns",
            str(max(1, int(os.getenv("HERMES_MAX_TURNS", "20")))),
        ]
        selected_model = model or getattr(adapter, "HERMES_MODEL", None)
        selected_provider = provider or getattr(adapter, "HERMES_PROVIDER", None)
        if selected_model:
            cmd += ["-m", selected_model]
        if selected_provider:
            cmd += ["--provider", selected_provider]

        env = dict(os.environ)
        env["HERMES_ACCEPT_HOOKS"] = "1"
        env["HERMES_EXECUTOR_TOKEN"] = client.task_token
        env["OPENAI_API_KEY"] = client.task_token
        for protected_name in (
            "ASSISTX_EXECUTOR_BOOTSTRAP_TOKEN",
            "ASSISTX_EXECUTOR_SERVICE_TOKEN",
            "ASSISTX_EXECUTOR_SIGNING_KEY_FILE",
            "ASSISTX_EXECUTOR_SIGNING_KEY_PEM",
            "AUTO_ROUTER_ADMIN_TOKEN",
            "AUTO_ROUTER_INTERNAL_SERVICE_TOKEN",
            "ASSISTX_IMPROVEMENT_ATTESTATION_SECRET",
            "ASSISTX_IMPROVEMENT_VERIFY_KEYS",
            "ASSISTX_REPOSITORY_ROOTS_JSON",
            "ASSISTX_IMPROVEMENT_WORKTREE_ROOT",
        ):
            env.pop(protected_name, None)
        if toolsets:
            env["HERMES_TOOLSETS"] = toolsets

        started = time.monotonic()
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                cwd=cwd,
                start_new_session=(os.name == "posix"),
            )
        except FileNotFoundError:
            return {
                "success": False,
                "error": "hermes_binary_not_found",
                "output": "",
                "session_id": None,
                "elapsed": 0.0,
            }
        client._active_process = proc
        error = ""
        while proc.poll() is None:
            if client._lease_lost.wait(0.25):
                error = "executor_lease_lost"
                _terminate_process(proc)
                break
            if time.monotonic() - started >= effective_timeout:
                error = "timeout"
                _terminate_process(proc)
                break
        stdout, stderr = proc.communicate()
        client._active_process = None
        elapsed = time.monotonic() - started
        session_id = None
        for line in (stdout or "").splitlines():
            if "session_id:" in line or "Session ID:" in line:
                parts = line.split(":", 1)
                if len(parts) == 2:
                    session_id = parts[1].strip()
                    break
        if error:
            return {
                "success": False,
                "error": error,
                "output": stdout or "",
                "stderr": stderr or "",
                "session_id": session_id,
                "elapsed": elapsed,
            }
        if proc.returncode != 0:
            return {
                "success": False,
                "error": f"exit_code_{proc.returncode}",
                "output": stdout or "",
                "stderr": stderr or "",
                "session_id": session_id,
                "elapsed": elapsed,
            }
        return {
            "success": True,
            "output": (stdout or "").strip(),
            "session_id": session_id,
            "elapsed": elapsed,
        }

    def strict_self_task_call(*args, **kwargs):
        if not _truthy("HERMES_SELFTASK_ENABLED", "false"):
            return {
                "success": False,
                "error": "self_tasks_disabled_in_strict_executor",
                "output": "",
                "elapsed": 0.0,
            }
        with _CLIENT_LOCK:
            client = getattr(adapter, "_strict_executor_client", None)
        if client is None or not client.task_token or client._lease_lost.is_set():
            return {
                "success": False,
                "error": "self_task_requires_active_claim",
                "output": "",
                "elapsed": 0.0,
            }
        return original_self_task_call(*args, **kwargs)

    with _PATCH_LOCK:
        adapter.AssistXClient.__init__ = client_init
        adapter.AssistXClient._request = client_request
        adapter.AssistXClient.claim_task = claim_task
        adapter.AssistXClient.get_context = get_context
        adapter.AssistXClient.strata_task_v2_ready = strata_task_v2_ready
        adapter.AssistXClient.run_strata_task_v2 = run_strata_task_v2
        adapter.AssistXClient.heartbeat = heartbeat
        adapter.AssistXClient.complete_task = complete_task
        adapter.run_hermes = strict_run_hermes
        adapter.call_self_task_llm = strict_self_task_call
        adapter._strict_executor_auth_installed = True
