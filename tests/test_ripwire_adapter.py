import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from assistx.ripwire_adapter import RipwireAdapter


def _fake_ripwire(tmp_path: Path, *, gate_exit: int = 0) -> Path:
    binary = tmp_path / "ripwire"
    binary.write_text(
        f'''#!/bin/sh
if [ "$1" = "--version" ]; then
  echo "ripwire 0.6.5 (fixture)"
  exit 0
fi
case "$*" in
  *--test-gate*) echo '{{"gate":"fixture"}}'; exit {gate_exit} ;;
  *) echo '{{"nodes":[{{"id":"fixture"}}]}}'; exit 0 ;;
esac
'''
    )
    binary.chmod(0o755)
    return binary


def test_orient_is_bounded_and_persists_raw_evidence(tmp_path):
    binary = _fake_ripwire(tmp_path)
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    repo = tmp_path / "repo"
    repo.mkdir()
    result = RipwireAdapter(
        str(binary), expected_version="0.6.5", expected_sha256=digest
    ).orient(
        str(repo), "fix notification grouping",
        evidence_dir=str(tmp_path / "evidence"), max_tokens=900,
    )

    assert result.status == "ok"
    assert result.binary.version == "0.6.5"
    assert "--for=fix notification grouping" in result.command
    assert "--token-budget=900" in result.command
    assert Path(result.stdout_path).read_bytes() == b'{"nodes":[{"id":"fixture"}]}\n'
    assert result.payload == {"nodes": [{"id": "fixture"}]}
    metadata = json.loads(Path(result.metadata_path).read_text())
    raw = Path(result.stdout_path).read_bytes()
    assert metadata["stdout_sha256"] == hashlib.sha256(raw).hexdigest()


def test_test_gate_preserves_findings_exit_four(tmp_path):
    binary = _fake_ripwire(tmp_path, gate_exit=4)
    repo = tmp_path / "repo"
    repo.mkdir()
    result = RipwireAdapter(str(binary), expected_version="0.6.5").test_gate(
        str(repo), evidence_dir=str(tmp_path / "evidence")
    )
    assert result.exit_code == 4
    assert result.status == "findings"
    assert result.payload == {"gate": "fixture"}


def test_binary_digest_mismatch_fails_closed(tmp_path):
    binary = _fake_ripwire(tmp_path)
    with pytest.raises(RuntimeError, match="SHA-256"):
        RipwireAdapter(str(binary), expected_sha256="0" * 64).verify_binary()


def _install_fake_subprocess(monkeypatch, tmp_path: Path, *, stdout: bytes,
                             exit_code: int = 0) -> Path:
    """Return a repository path with all Ripwire subprocess calls faked."""
    binary = tmp_path / "ripwire"
    binary.write_bytes(b"fixture binary bytes")
    repo = tmp_path / "repo"
    repo.mkdir()

    def fake_run(command, **kwargs):
        if "--version" in command:
            # verify_binary runs with text=True, so version output is str.
            return subprocess.CompletedProcess(
                command, 0, "ripwire 0.6.5 (fixture)\n", ""
            )
        return subprocess.CompletedProcess(command, exit_code, stdout, b"")

    monkeypatch.setattr("assistx.ripwire_adapter.subprocess.run", fake_run)
    return repo


def _run_orient(monkeypatch, tmp_path: Path, *, stdout: bytes,
                exit_code: int = 0):
    repo = _install_fake_subprocess(monkeypatch, tmp_path, stdout=stdout,
                                    exit_code=exit_code)
    adapter = RipwireAdapter(str(tmp_path / "ripwire"), expected_version="0.6.5")
    return adapter.orient(str(repo), "fix grouping",
                          evidence_dir=str(tmp_path / "evidence"))


def test_valid_json_stdout_still_succeeds(monkeypatch, tmp_path):
    result = _run_orient(monkeypatch, tmp_path, stdout=b'{"nodes":[]}\n')

    assert result.status == "ok"
    assert result.payload == {"nodes": []}
    assert result.reason is None
    metadata = json.loads(Path(result.metadata_path).read_text())
    assert metadata["status"] == "ok"
    assert metadata["payload"] == {"nodes": []}


@pytest.mark.parametrize("stdout, reason", [
    (b"", "empty stdout"),
    (b"this is not json\n", "stdout is not valid UTF-8 JSON"),
    (b"\xff\xfe\x00", "stdout is not valid UTF-8 JSON"),
    (b'"a bare string"\n', "stdout JSON is not an object"),
    (b"[1, 2, 3]\n", "stdout JSON is not an object"),
    (b"null\n", "stdout JSON is not an object"),
])
def test_unusable_stdout_fails_closed(monkeypatch, tmp_path, stdout, reason):
    result = _run_orient(monkeypatch, tmp_path, stdout=stdout)

    assert result.status == "error"
    assert result.payload is None
    assert reason in result.reason
    assert Path(result.stdout_path).read_bytes() == stdout  # raw evidence kept
    metadata = json.loads(Path(result.metadata_path).read_text())
    assert metadata["status"] == "error"
    assert metadata["payload"] is None
    assert reason in metadata["reason"]


def test_findings_exit_with_unusable_stdout_fails_closed(monkeypatch, tmp_path):
    repo = _install_fake_subprocess(monkeypatch, tmp_path,
                                    stdout=b"garbage\n", exit_code=4)
    result = RipwireAdapter(
        str(tmp_path / "ripwire"), expected_version="0.6.5"
    ).test_gate(str(repo), evidence_dir=str(tmp_path / "evidence"))

    # The exit-4 test gate normally reports "findings", but unusable stdout
    # carries no trustworthy findings and must not look successful.
    assert result.exit_code == 4
    assert result.status == "error"
    assert result.payload is None
    assert result.reason


@pytest.mark.parametrize("stdout", [b"", b"broken json\n", b'["not an object"]\n'])
def test_status_only_downstream_consumer_cannot_mistake_failure_for_success(
        monkeypatch, tmp_path, stdout):
    result = _run_orient(monkeypatch, tmp_path, stdout=stdout)

    # A consumer that branches on status alone (ignoring payload) must not
    # enter a success branch for any unusable-stdout case.
    assert result.status not in {"ok", "findings"}
    assert not (result.status == "ok" and result.payload is not None)
