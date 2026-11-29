"""Anti-regression guard for the recovered SensorGraph bridge artifacts (wC).

One guard for the w10/wA artifacts recovered in 5b77cd4, 7b742ac and ea5ad69:

* the authoritative r22 specification is present with its §8 x1-370
  physical-authority boundary intact;
* the offline contract and replay tests that make §8 executable are present;
* the recovered commits remain reachable from HEAD; and
* the reviewed ``claim_owner`` validator is importable and still rejects a
  case-insensitive quarantine forgery.

The CI ``Run tests`` step (``pytest -q -m "not integration"
--ignore=tests/integration``) collects this file automatically, so the guard
runs on every push and pull request. Skips only occur when a shallow checkout
lacks the reviewed git objects; the doc/test-file checks always run.
"""

import os
import subprocess
import types
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC_REL = "docs/mcp-outbox-bridge-r22.md"
CONTRACT_TEST_REL = "tests/test_sensorgraph_mcp_contract_w10.py"
REPLAY_TEST_REL = "tests/test_sensorgraph_bridge_replay_w10.py"

# Provenance for the recovered artifacts (docs §8 and its executable tests).
RECOVERED_COMMITS = ("5b77cd49", "7b742ac1", "ea5ad69a")

# Reviewed claim-protocol source that carries the claim_owner validator.
PINNED_CLAIM_COMMIT = "73ab5a57652c7a49f0f568d4638f1e96c546cb6c"
CLAIM_SRC_REL = "src/assistx/outbox_client.py"


def _doc() -> str:
    return (REPO_ROOT / DOC_REL).read_text(encoding="utf-8")


def test_recovered_bridge_artifacts_are_present_and_authoritative():
    """The doc §8 boundary, executable tests and provenance must survive."""
    doc_path = REPO_ROOT / DOC_REL
    assert doc_path.is_file(), DOC_REL
    doc = doc_path.read_text(encoding="utf-8")

    # §8 authority boundary: x1-370 observations are correlation only, never
    # authority to claim/release; the exact claim_owner token is the sole fence.
    assert "## 8. x1-370 physical-authority boundary" in doc
    assert "does not promote" in doc
    assert "claim_owner` token remains the sole release fence" in doc
    assert "correlation metadata, not principals" in doc

    # The offline checks that make the §2/§8 boundary executable must remain.
    for rel in (CONTRACT_TEST_REL, REPLAY_TEST_REL):
        assert (REPO_ROOT / rel).is_file(), rel

    # Provenance: recovered commits stay reachable from HEAD. A shallow CI
    # checkout without these objects degrades to the working-tree checks above.
    for sha in RECOVERED_COMMITS:
        result = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "merge-base", "--is-ancestor", sha, "HEAD"],
            capture_output=True,
        )
        if result.returncode not in (0, 1):
            pytest.skip(
                f"git history unavailable for provenance check: "
                f"{result.stderr.decode(errors='replace').strip()}"
            )
        assert result.returncode == 0, (
            f"recovered commit {sha} is no longer an ancestor of HEAD"
        )


def test_claim_owner_validator_is_importable_and_rejects_forgery():
    """The reviewed claim_owner validator loads and rejects a forged hold."""
    override = os.environ.get("ASSISTX_CLAIM_SRC")
    if override and Path(override).is_file():
        src = Path(override).read_text(encoding="utf-8")
        origin = override
    else:
        result = subprocess.run(
            [
                "git",
                "-C",
                str(REPO_ROOT),
                "show",
                f"{PINNED_CLAIM_COMMIT}:{CLAIM_SRC_REL}",
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            pytest.skip(f"reviewed claim source unavailable: {result.stderr.strip()}")
        src, origin = result.stdout, f"{PINNED_CLAIM_COMMIT}:{CLAIM_SRC_REL}"

    mod = types.ModuleType("assistx_claim_guard")
    mod.__file__ = origin
    exec(compile(src, origin, "exec"), mod.__dict__)

    validator = getattr(mod, "_validate_claim_owner", None)
    assert callable(validator), "claim_owner validator missing from reviewed claim source"

    # An MCP session label is correlation metadata and stays admissible as a
    # claim owner / release fence -- it is not itself an operator principal.
    session_label = "sess-" + "a" * 32
    assert validator(session_label) == session_label

    # SQLite LIKE is ASCII-case-insensitive, so every casing of the quarantine
    # prefix must be rejected or a session could forge an operator hold (§8).
    with pytest.raises(ValueError):
        validator("QUARANTINE:operator-hold")
