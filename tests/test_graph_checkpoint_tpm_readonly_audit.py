"""Safety contract for the operator's physical TPM discovery script."""
import subprocess
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "scripts"
    / "audit_graph_checkpoint_tpm_readonly.sh"
)


def test_tpm_readonly_audit_is_valid_bash():
    result = subprocess.run(
        ["bash", "-n", str(SCRIPT)],
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
    )
    assert result.returncode == 0, result.stderr


def test_tpm_readonly_audit_only_uses_getcap_commands():
    source = SCRIPT.read_text()
    normalized = source
    for character in "()'\"":
        normalized = normalized.replace(character, " ")
    invoked_tools = {
        token.rstrip(",;:")
        for token in normalized.split()
        if token.startswith("tpm2_")
    }
    assert invoked_tools == {"tpm2_getcap"}
    for capability in (
        "properties-fixed",
        "properties-variable",
        "pcrs",
        "handles-nv-index",
    ):
        assert capability in source


def test_tpm_readonly_audit_pins_path_and_checks_tool_custody():
    source = SCRIPT.read_text()
    assert "PATH=/usr/sbin:/usr/bin:/sbin:/bin" in source
    assert "resolve_tpm_tool" in source
    assert '"$tool_path" "$capability"' in source
    assert 'tpm2_getcap "$capability"' not in source


def test_tpm_readonly_audit_contains_no_nv_mutation_or_clear_command():
    source = SCRIPT.read_text()
    forbidden = (
        "tpm2_nvdefine",
        "tpm2_nvwrite",
        "tpm2_nvextend",
        "tpm2_nvundefine",
        "tpm2_nvsetbits",
        "tpm2_nvread",
        "tpm2_nvincrement",
        "tpm2_clear",
        "tpm2_startup",
    )
    for tool in forbidden:
        assert tool not in source
    assert "sudo " not in source
    assert "apt-get " not in source
