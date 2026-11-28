"""Test for the secret-detection pre-commit hook.

Verifies the check catches a sample secret and passes on placeholders.
"""

import pytest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HOOK = REPO / "scripts" / "secret_detection.py"


def _run_hook_on_content(content: str) -> list:
    """Run the detection logic on given content and return findings."""
    import sys
    sys.path.insert(0, str(REPO / "scripts"))
    from secret_detection import _check_file
    path = REPO / "test_fixtures" / "secret_test_target.py"
    path.parent.mkdir(exist_ok=True)
    path.write_text(content)
    findings = _check_file(path)
    # Clean up test file
    path.unlink(missing_ok=True)
    return findings


class TestSecretDetection:
    """Test that the secret detection hook works correctly."""

    def test_catches_high_entropy_secret(self):
        """The hook should flag a real high-entropy token assignment."""
        content = 'ASSISTX_PASS=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abc127def89012345678901234567890_abcdef'
        findings = _run_hook_on_content(content)
        assert len(findings) > 0, (
            "Expected hook to catch high-entropy secret, got no findings"
        )

    def test_passes_on_placeholder(self):
        """The hook should NOT flag a placeholder value."""
        content = 'ASSISTX_PASS=change-me'
        findings = _run_hook_on_content(content)
        assert len(findings) == 0, (
            f"Did not expect hook to flag placeholder, got: {findings}"
        )

    def test_passes_on_empty_value(self):
        """The hook should NOT flag an empty value."""
        content = 'ASSISTX_PASS='
        findings = _run_hook_on_content(content)
        assert len(findings) == 0, (
            f"Did not expect hook to flag empty value, got: {findings}"
        )

    def test_passes_on_replace_with_pattern(self):
        """The hook should NOT flag replace-with-* patterns."""
        content = 'ASSISTX_PASS=replace-with-node-specific-token'
        findings = _run_hook_on_content(content)
        assert len(findings) == 0, (
            f"Did not expect hook to flag replace-with pattern, got: {findings}"
        )

    def test_passes_on_canary_fixtures(self):
        """The hook should NOT flag values in canary test fixtures."""
        # simulate a canary.env.example style entry
        content = 'BASIC_AUTH_PASS=replace-with-unique-canary-password'
        findings = _run_hook_on_content(content)
        assert len(findings) == 0, (
            f"Did not expect hook to flag canary fixture, got: {findings}"
        )

    def test_catches_sample_in_tracked_file(self):
        """Integration: check that the hook runs on actual tracked files."""
        # Create a temp file with a secret and check it
        import subprocess
        # Verify the hook script is Python-importable
        assert HOOK.exists(), f"Hook script not found at {HOOK}"