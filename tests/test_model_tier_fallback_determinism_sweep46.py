"""Hermetic regression tests for deterministic model-tier fallback routing.

``_route_by_shape`` is the fallback used by ``classify_model_tier`` when a task
carries no usable id. Its docstring promises a *stable* per-task hash. The base
implementation seeds that hash with ``hash(str(payload))``; Python randomizes
``hash`` of str per interpreter process (PYTHONHASHSEED), so the same task can
be routed to a different model tier after an API worker restarts.

These tests use only synthetic in-memory dicts and subprocesses that import the
local source tree. No service, DB, Redis, network, credential or live fleet
fixture is used.
"""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
from pathlib import Path

import pytest

from assistx.agents import hermes_agent_adapter as adapter

_SRC = Path(__file__).resolve().parents[1] / "src"
_PAYLOAD = {"prompt": "determinism probe", "n": 1}


def _route_in_process_with_hash_secret(tmp_path: Path, seed: str) -> str:
    """Ask a fresh interpreter with a fixed hash secret for the fallback tier."""
    env = dict(os.environ)
    env["PYTHONHASHSEED"] = seed
    env["PYTHONPATH"] = f"{_SRC}{os.pathsep}{env.get('PYTHONPATH', '')}"
    # Keep every subprocess artifact inside the caller-provided scratch dir.
    env["TMPDIR"] = str(tmp_path)
    env["TEMP"] = str(tmp_path)
    env["TMP"] = str(tmp_path)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPYCACHEPREFIX"] = str(tmp_path / "pycache")
    code = (
        "from assistx.agents.hermes_agent_adapter import _route_by_shape; "
        "print(_route_by_shape({}, {'prompt': 'determinism probe', 'n': 1}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _stable_reference_tier() -> str:
    """The process-independent tier implied by the documented stable seed."""
    seed = hashlib.sha256(str(_PAYLOAD).encode("utf-8")).hexdigest()
    digest = int(hashlib.sha256(seed.encode("utf-8")).hexdigest(), 16)
    capable = [t for t in adapter._MODEL_TIER_ORDER if t != "cpu-micro"]
    return capable[digest % len(capable)]


def _route_with_fake_hash(monkeypatch: pytest.MonkeyPatch, injected: int) -> str:
    """Simulate an interpreter whose ``hash`` secret yields ``injected``."""
    monkeypatch.setattr(adapter, "hash", lambda _value: injected, raising=False)
    return adapter._route_by_shape({}, _PAYLOAD)


def test_fallback_route_is_stable_across_interpreter_hash_seeds(tmp_path: Path) -> None:
    first = _route_in_process_with_hash_secret(tmp_path, "1")
    second = _route_in_process_with_hash_secret(tmp_path, "2")
    assert first == second, (
        "the same task payload must not change model tier when an API worker "
        f"restarts with a different hash secret: {first!r} != {second!r}"
    )


def test_fallback_route_uses_sha256_not_builtin_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = _stable_reference_tier()
    assert _route_with_fake_hash(monkeypatch, 0) == expected
    assert _route_with_fake_hash(monkeypatch, 1) == expected


def test_fallback_never_selects_cpu_micro(monkeypatch: pytest.MonkeyPatch) -> None:
    capable = [t for t in adapter._MODEL_TIER_ORDER if t != "cpu-micro"]
    for injected in (0, 1, 7, 41):
        assert _route_with_fake_hash(monkeypatch, injected) in capable


def test_fallback_route_does_not_depend_on_injected_hash_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = _route_with_fake_hash(monkeypatch, 0)
    assert _route_with_fake_hash(monkeypatch, 1) == expected


def test_explicit_task_id_bypasses_payload_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    task = {"id": "task-46"}
    a = adapter._route_by_shape(task, _PAYLOAD)
    monkeypatch.setattr(adapter, "hash", lambda _value: 999, raising=False)
    b = adapter._route_by_shape(task, _PAYLOAD)
    assert a == b


def test_keyword_classification_does_not_use_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter, "hash", lambda _value: 0, raising=False)
    task = {"title": "compress this large context window"}
    assert adapter.classify_model_tier(task) == "compress-tiny"
