import subprocess
from pathlib import Path

from assistx.tpm_tool_custody import resolve_tpm_tool


def test_resolve_preserves_tpm2tools_symlink_command_name(tmp_path):
    target = tmp_path / "tpm2"
    target.write_text(
        "#!" + "/usr/bin/env python3" + "\n"
        "import pathlib,sys\n"
        "print(pathlib.Path(sys.argv[0]).name)\n",
        encoding="utf-8",
    )
    target.chmod(0o700)
    alias = tmp_path / "tpm2_nvread"
    alias.symlink_to(target)

    executable = resolve_tpm_tool(alias, label="tpm2_nvread")

    assert executable == str(alias)
    assert Path(executable).is_symlink()
    result = subprocess.run(
        [executable], capture_output=True, text=True, check=True, timeout=5
    )
    assert result.stdout.strip() == "tpm2_nvread"


def test_resolve_accepts_caller_owned_regular_executable(tmp_path):
    executable = tmp_path / "tpm2_nvextend"
    executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    executable.chmod(0o700)

    assert resolve_tpm_tool(executable) == str(executable)
