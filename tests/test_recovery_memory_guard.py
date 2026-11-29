from __future__ import annotations

import json
import stat
import subprocess
from types import SimpleNamespace

import pytest

from assistx.recovery_memory_guard import (
    RecoveryMemoryGuard,
    pressure_level,
    read_meminfo,
    validate_sheddable_units,
)


def write_meminfo(path, *, total_mb=14336, available_mb=900, swap_free_mb=512):
    path.write_text(
        "\n".join(
            [
                f"MemTotal:       {total_mb * 1024} kB",
                f"MemAvailable:  {available_mb * 1024} kB",
                f"SwapFree:      {swap_free_mb * 1024} kB",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def test_pressure_levels_are_deterministic():
    assert pressure_level(2500) == ("NORMAL", [])
    assert pressure_level(1800)[0] == "ELEVATED"
    assert pressure_level(1200)[0] == "CRITICAL"
    assert pressure_level(800)[0] == "EMERGENCY"


def test_protected_units_cannot_be_shed():
    with pytest.raises(ValueError, match="protected"):
        validate_sheddable_units(["falkordb.service"])
    with pytest.raises(ValueError, match="invalid"):
        validate_sheddable_units(["unsafe;shutdown.service"])


def test_emergency_stops_only_allowlisted_model_units_and_sets_flags(tmp_path):
    meminfo = tmp_path / "meminfo"
    write_meminfo(meminfo, available_mb=800)
    calls = []

    def runner(command, **_kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    guard = RecoveryMemoryGuard(
        state_dir=tmp_path / "state",
        sheddable_units=["lmstudio-headless.service", "small-llm.service"],
        runner=runner,
        meminfo_path=meminfo,
        clock=lambda: 1000,
    )
    result = guard.evaluate()

    assert result["level"] == "EMERGENCY"
    assert calls == [
        ["systemctl", "--user", "stop", "lmstudio-headless.service"],
        ["systemctl", "--user", "stop", "small-llm.service"],
    ]
    assert (tmp_path / "state" / "block-neo4j-promotion").is_file()
    assert (tmp_path / "state" / "reject-new-work").is_file()

    # Repeated evaluation does not repeatedly stop already-shed services.
    guard.evaluate()
    assert len(calls) == 2


def test_normal_memory_clears_promotion_and_admission_blocks(tmp_path):
    meminfo = tmp_path / "meminfo"
    state = tmp_path / "state"
    state.mkdir()
    (state / "block-neo4j-promotion").write_text("1\n")
    (state / "reject-new-work").write_text("1\n")
    write_meminfo(meminfo, available_mb=3000)

    result = RecoveryMemoryGuard(
        state_dir=state,
        sheddable_units=[],
        meminfo_path=meminfo,
    ).evaluate()

    assert result["level"] == "NORMAL"
    assert not (state / "block-neo4j-promotion").exists()
    assert not (state / "reject-new-work").exists()


def test_read_meminfo_skips_malformed_lines_and_requires_essentials(tmp_path):
    path = tmp_path / "meminfo"
    path.write_text(
        "\n".join(
            [
                "MemTotal:",
                "Malformed:      ",
                "BadValue: not-a-number kB",
                f"MemTotal: {14336 * 1024} kB",
                f"MemAvailable: {900 * 1024} kB",
                f"SwapFree: {512 * 1024} kB",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    assert read_meminfo(path) == {
        "total_mb": 14336,
        "available_mb": 900,
        "swap_free_mb": 512,
    }

    path.write_text("MemTotal: 1024 kB\n", encoding="utf-8")
    with pytest.raises(ValueError, match="MemTotal and MemAvailable are required"):
        read_meminfo(path)


def test_validation_dedupes_and_rejects_oversized_or_protected_units():
    assert validate_sheddable_units(
        ["alpha.service", "alpha.service", " beta.service "]
    ) == ["alpha.service", "beta.service"]

    with pytest.raises(ValueError, match="protected"):
        validate_sheddable_units(["REDIS-cache.service"])
    with pytest.raises(ValueError, match="invalid"):
        validate_sheddable_units(["x" * 140 + ".service"])


def test_emergency_runner_failure_fails_closed_and_continues(tmp_path):
    meminfo = tmp_path / "meminfo"
    write_meminfo(meminfo, available_mb=800)
    state = tmp_path / "state"
    calls = []

    def runner(command, **_kwargs):
        calls.append(command)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(command, 60, stderr="timed out")
        return SimpleNamespace(returncode=1, stderr="unit not found")

    guard = RecoveryMemoryGuard(
        state_dir=state,
        sheddable_units=["first.service", "second.service"],
        runner=runner,
        meminfo_path=meminfo,
        clock=lambda: 2000,
    )
    result = guard.evaluate()

    # A failed or ambiguous stop must not abort the evaluation: both units are
    # attempted and both promotion/admission guards are raised.
    assert len(calls) == 2
    assert result["level"] == "EMERGENCY"
    assert result["observed_at"] == 2000
    assert result["ok"] is False
    assert result["executed_actions"] == []
    assert [item["unit"] for item in result["failed_actions"]] == [
        "first.service",
        "second.service",
    ]
    assert "TimeoutExpired" in result["failed_actions"][0]["stderr"]
    assert "unit not found" in result["failed_actions"][1]["stderr"]
    assert result["stopped_units"] == []
    assert stat.S_IMODE((state / "block-neo4j-promotion").stat().st_mode) == 0o600
    assert stat.S_IMODE((state / "reject-new-work").stat().st_mode) == 0o600
    assert json.loads((state / "memory-guard.json").read_text(encoding="utf-8"))[
        "failed_actions"
    ] == result["failed_actions"]


def test_emergency_retries_units_that_were_not_stopped(tmp_path):
    meminfo = tmp_path / "meminfo"
    write_meminfo(meminfo, available_mb=800)
    calls = []

    def runner(command, **_kwargs):
        calls.append(command)
        return SimpleNamespace(
            returncode=0 if len(calls) > 1 else 1,
            stderr="" if len(calls) > 1 else "busy",
        )

    guard = RecoveryMemoryGuard(
        state_dir=tmp_path / "state",
        sheddable_units=["model.service"],
        runner=runner,
        meminfo_path=meminfo,
    )

    assert guard.evaluate()["failed_actions"][0]["unit"] == "model.service"
    assert guard.evaluate()["executed_actions"] == [
        {"action": "stop_local_model", "unit": "model.service"}
    ]
    assert len(calls) == 2


def test_corrupt_state_is_ignored_and_replaced(tmp_path):
    meminfo = tmp_path / "meminfo"
    write_meminfo(meminfo, available_mb=3000)
    state = tmp_path / "state"
    state.mkdir()
    (state / "memory-guard.json").write_text("{not json", encoding="utf-8")
    (state / "block-neo4j-promotion").write_text("1\n", encoding="utf-8")

    result = RecoveryMemoryGuard(
        state_dir=state,
        sheddable_units=[],
        meminfo_path=meminfo,
    ).evaluate()

    assert result["level"] == "NORMAL"
    assert not (state / "block-neo4j-promotion").exists()
    persisted = json.loads((state / "memory-guard.json").read_text(encoding="utf-8"))
    assert persisted["level"] == "NORMAL"
    assert stat.S_IMODE((state / "memory-guard.json").stat().st_mode) == 0o600
