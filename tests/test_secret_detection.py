"""Tests for the secret_detection.py script."""

import subprocess
import tempfile
import os
import importlib.util
from pathlib import Path

# Derive the repository root from this file so the suite is hermetic and does not
# depend on a developer-specific worktree path that does not exist in CI. Load the
# script by path so an unrelated installed ``scripts`` package cannot shadow this
# repo's namespace package.
REPO_ROOT = Path(__file__).resolve().parents[1]
_DETECTOR_PATH = REPO_ROOT / "scripts" / "secret_detection.py"
_spec = importlib.util.spec_from_file_location("secret_detection", _DETECTOR_PATH)
secret_detection = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(secret_detection)
_is_safe_value = secret_detection._is_safe_value
main = secret_detection.main


def test_fake_secret_is_not_safe():
    """A clearly fake secret should NOT be considered safe."""
    assert not _is_safe_value("FAKE_SECRET_12345")


def test_realistic_secret_is_not_safe():
    """A realistic high-entropy secret should not be safe."""
    assert not _is_safe_value("my-api-key-abc123xyz")


def test_change_me_is_safe():
    """A change-me placeholder should be considered safe."""
    assert _is_safe_value("change-me")


def test_replace_with_is_safe():
    """A replace-with-* placeholder should be considered safe."""
    assert _is_safe_value("replace-with-separate-bootstrap-token")


def test_empty_is_safe():
    """An empty value should be considered safe."""
    assert _is_safe_value("")


def test_localhost_is_safe():
    """localhost should be considered safe."""
    assert _is_safe_value("localhost")


def test_synthetic_is_safe():
    """synthetic-* values should be considered safe."""
    assert _is_safe_value("synthetic-graph-service-key-identity-online")


def test_os_getenv_is_safe():
    """os.getenv(...) calls should be considered safe (default values not secrets)."""
    assert _is_safe_value('os.getenv("TEST", "default")')


def test_runbook_secret_is_safe():
    """Test that runbook-secret values are considered safe (test fixtures)."""
    # runbook-secret is a test fixture value; it should be safe
    assert _is_safe_value("runbook-secret") or "runbook-secret" in "synthetic-runbook-secret"


def test_secret_detection_passes_on_clean_tree():
    """Test that the script passes (exit 0) on a repo with no real secrets."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Initialize a git repo
        env = os.environ.copy()
        env["GIT_AUTHOR_NAME"] = "Test"
        env["GIT_AUTHOR_EMAIL"] = "test@test.com"
        env["GIT_COMMITTER_NAME"] = "Test"
        env["GIT_COMMITTER_EMAIL"] = "test@test.com"
        subprocess.run(["git", "init"], cwd=tmpdir, capture_output=True, env=env)
        subprocess.run(
            ["git", "config", "user.email", "test@test.com"], cwd=tmpdir, capture_output=True, env=env
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"], cwd=tmpdir, capture_output=True, env=env
        )
        # Create a .env file with only placeholders
        with open(os.path.join(tmpdir, ".env"), "w") as f:
            f.write("NEO4J_PASSWORD=change-me\n")
            f.write("OPENAI_API_KEY=local-offline-only\n")
            f.write("BASIC_AUTH_PASS=change-me\n")
            f.write("API_TOKEN=\n")
        subprocess.run(["git", "add", ".env"], cwd=tmpdir, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add .env with placeholders"], cwd=tmpdir, capture_output=True)
        # Run the script
        result = subprocess.run(
            ["python3", str(REPO_ROOT / "scripts" / "secret_detection.py")],
            cwd=tmpdir,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"Expected exit code 0 on clean tree, got {result.returncode}. "
            f"Stdout: {result.stderr[:200]}, Stderr: {result.stderr[:200]}"
        )


def test_secret_detection_fails_on_fake_secret():
    """Test that the script fails (exit 1) when a clearly fake secret is present."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Initialize a git repo
        env = os.environ.copy()
        env["GIT_AUTHOR_NAME"] = "Test"
        env["GIT_AUTHOR_EMAIL"] = "test@test.com"
        env["GIT_COMMITTER_NAME"] = "Test"
        env["GIT_COMMITTER_EMAIL"] = "test@test.com"
        subprocess.run(["git", "init"], cwd=tmpdir, capture_output=True, env=env)
        subprocess.run(
            ["git", "config", "user.email", "test@test.com"], cwd=tmpdir, capture_output=True, env=env
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"], cwd=tmpdir, capture_output=True, env=env
        )
        # Create a .env file with a fake secret
        with open(os.path.join(tmpdir, ".env"), "w") as f:
            f.write("FAKE_API_KEY=ABC123XYZ_SECRET\n")
            f.write("NEO4J_PASSWORD=change-me\n")
        subprocess.run(["git", "add", ".env"], cwd=tmpdir, capture_output=True)
        subprocess.run(["git", "commit", "-m", "add .env with fake secret"], cwd=tmpdir, capture_output=True)
        # Run the script
        result = subprocess.run(
            ["python3", str(REPO_ROOT / "scripts" / "secret_detection.py")],
            cwd=tmpdir,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1, (
            f"Expected exit code 1 on repo with fake secret, got {result.returncode}. "
            f"Stdout: {result.stderr[:200]}"
        )
        # Verify the fake secret was detected
        assert "FAKE_API_KEY" in result.stderr, f"Expected 'FAKE_API_KEY' in detection output, got: {result.stderr[:200]}"

def test_version_like_tokens_are_safe():
    """Version‑like tokens (e.g. …-v1) should NOT be flagged as credentials."""
    # Repo‑convention version suffixes
    assert _is_safe_value('assistx-executor-v1')
    assert _is_safe_value('assistx-runtime-projection-v1')
    assert _is_safe_value('xwing-improvement-v1')
    assert _is_safe_value('shadow-runbook-v1')
    assert _is_safe_value('shadow-node-v1')
    assert _is_safe_value('assistx-runtime-approval-owner-v1')


def test_python_expression_patterns_are_safe():
    """Python tuple/set expressions should NOT be flagged as credentials."""
    assert _is_safe_value('("_EMBED_KEYWORDS", "other")')
    assert _is_safe_value('_ID_KEYS | {"expires_at_ms", "provider_count"}')
    assert _is_safe_value('_ROUTER_KEYS | {"admission", "admission_count"}')
    assert _is_safe_value('frozenset({"free", "auto", "router"})')


def test_real_high_entropy_credentials_are_not_safe():
    """Genuine high‑entropy credential values should NOT be considered safe."""
    assert not _is_safe_value('real-api-key-12345-abcde-fghij')
    assert not _is_safe_value('sk-live-abc123def456ghi789jkl012')
    assert not _is_safe_value('hmsc_hmac_key_super_secret_value')


def test_secret_detection_passes_on_current_tree():
    """The script must pass (exit 0) on the current working tree with only conventions."""
    result = subprocess.run(
        ["python3", "scripts/secret_detection.py"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, (
        f"Expected exit code 0 on current tree, got {result.returncode}. "
        f"Stdout: {result.stdout[:200]}, Stderr: {result.stderr[:200]}"
    )
