from pathlib import Path

import pytest

from assistx.r9700_admission import (
    BONSAI_SERVICE_POLICY,
    inspect_bonsai_service_policy,
    inspect_gpu_memory,
    inspect_launch_fingerprint,
    parse_systemd_properties,
)


def properties(**overrides):
    values = {
        "Id": "fleet-bonsai-r9700.service",
        "LoadState": "loaded",
        "ActiveState": "inactive",
        "MainPID": "0",
        "ControlGroup": "",
        "MemoryAccounting": "yes",
        "MemoryHigh": str(BONSAI_SERVICE_POLICY["MemoryHigh"]),
        "MemoryMax": str(BONSAI_SERVICE_POLICY["MemoryMax"]),
        "MemorySwapMax": "0",
    }
    values.update(overrides)
    return values


def make_cgroup(root: Path, path="user.slice/user-1000.slice/fleet-bonsai.service", **values):
    cgroup = root / path
    cgroup.mkdir(parents=True)
    defaults = {
        "memory.high": BONSAI_SERVICE_POLICY["MemoryHigh"],
        "memory.max": BONSAI_SERVICE_POLICY["MemoryMax"],
        "memory.swap.max": 0,
    }
    defaults.update(values)
    for name, value in defaults.items():
        (cgroup / name).write_text(str(value))
    return cgroup


def test_parse_systemd_properties_and_reject_duplicates():
    assert parse_systemd_properties("LoadState=loaded\nMemorySwapMax=0\n") == {
        "LoadState": "loaded", "MemorySwapMax": "0"
    }
    with pytest.raises(ValueError, match="duplicate"):
        parse_systemd_properties("MemorySwapMax=0\nMemorySwapMax=1\n")
    with pytest.raises(ValueError, match="malformed"):
        parse_systemd_properties("not-a-property\n")


def test_inactive_service_reports_configured_policy_without_claiming_effective_policy():
    result = inspect_bonsai_service_policy(properties())
    assert result["status"] == "PASS"
    assert result["configured"]["status"] == "PASS"
    assert result["effective"] == {"status": "NOT_ACTIVE", "values": None}
    assert result["control_group"] is None


@pytest.mark.parametrize(
    ("key", "value", "reason"),
    [
        ("LoadState", "not-found", "BONSAI_UNIT_NOT_LOADED"),
        ("MemoryAccounting", "no", "BONSAI_CONFIG_MEMORYACCOUNTING_DRIFT"),
        ("MemoryHigh", "max", "BONSAI_CONFIG_MEMORYHIGH_DRIFT"),
        ("MemoryHigh", "15032385536", None),
        ("MemoryMax", "17179869183", "BONSAI_CONFIG_MEMORYMAX_DRIFT"),
        ("MemorySwapMax", "1073741824", "BONSAI_CONFIG_MEMORYSWAPMAX_DRIFT"),
    ],
)
def test_inactive_service_configuration_drift_is_fail_closed(key, value, reason):
    result = inspect_bonsai_service_policy(properties(**{key: value}))
    if reason is None:
        assert result["status"] == "PASS"
    else:
        assert result["status"] == "HOLD"
        assert reason in result["reasons"]


def test_active_service_requires_main_pid_and_control_group(tmp_path):
    result = inspect_bonsai_service_policy(
        properties(ActiveState="active", MainPID="0", ControlGroup=""),
        cgroup_root=tmp_path,
    )
    assert result["status"] == "HOLD"
    assert "BONSAI_ACTIVE_IDENTITY_UNVERIFIED" in result["reasons"]


def test_active_service_verifies_effective_cgroup_limits(tmp_path):
    path = "/user.slice/user-1000.slice/fleet-bonsai.service"
    make_cgroup(tmp_path, path.lstrip("/"))
    result = inspect_bonsai_service_policy(
        properties(ActiveState="active", MainPID="1234", ControlGroup=path),
        cgroup_root=tmp_path,
    )
    assert result["status"] == "PASS"
    assert result["effective"]["status"] == "PASS"
    assert result["effective"]["values"]["MemorySwapMax"] == 0


def test_active_service_effective_swap_drift_is_hold_even_when_unit_config_is_correct(tmp_path):
    path = "/user.slice/user-1000.slice/fleet-bonsai.service"
    make_cgroup(tmp_path, path.lstrip("/"), **{"memory.swap.max": 4096})
    result = inspect_bonsai_service_policy(
        properties(ActiveState="active", MainPID="1234", ControlGroup=path),
        cgroup_root=tmp_path,
    )
    assert result["configured"]["status"] == "PASS"
    assert result["effective"]["status"] == "HOLD"
    assert result["status"] == "HOLD"
    assert "BONSAI_EFFECTIVE_MEMORYSWAPMAX_DRIFT" in result["reasons"]


def test_active_service_missing_cgroup_evidence_is_hold(tmp_path):
    result = inspect_bonsai_service_policy(
        properties(ActiveState="active", MainPID="1234",
                   ControlGroup="/user.slice/user-1000.slice/missing.service"),
        cgroup_root=tmp_path,
    )
    assert result["status"] == "HOLD"
    assert result["effective"]["status"] == "HOLD"
    assert "BONSAI_EFFECTIVE_CGROUP_UNVERIFIED" in result["reasons"]


def test_inactive_service_with_stale_cgroup_or_pid_is_hold():
    result = inspect_bonsai_service_policy(
        properties(MainPID="1234", ControlGroup="/user.slice/stale.service")
    )
    assert result["status"] == "HOLD"
    assert "BONSAI_INACTIVE_IDENTITY_INCONSISTENT" in result["reasons"]


def test_transitional_service_state_is_hold():
    result = inspect_bonsai_service_policy(properties(ActiveState="activating"))
    assert result["status"] == "HOLD"
    assert "BONSAI_SERVICE_STATE_TRANSITIONAL" in result["reasons"]


def test_cgroup_path_traversal_is_rejected(tmp_path):
    result = inspect_bonsai_service_policy(
        properties(ActiveState="active", MainPID="1234",
                   ControlGroup="/user.slice/../../etc"),
        cgroup_root=tmp_path,
    )
    assert result["status"] == "HOLD"
    assert "BONSAI_EFFECTIVE_CGROUP_UNVERIFIED" in result["reasons"]


def test_launch_fingerprint_is_exact_and_fail_closed():
    expected = "a" * 64
    assert inspect_launch_fingerprint(expected, expected)["status"] == "PASS"
    assert inspect_launch_fingerprint("b" * 64, expected)["status"] == "HOLD"
    assert inspect_launch_fingerprint("not-a-hash", expected)["status"] == "HOLD"
    assert inspect_launch_fingerprint(expected, None)["status"] == "HOLD"


def test_effective_cgroup_policy_is_not_inferred_from_unit_configuration(tmp_path):
    # A correct inactive unit only proves the configuration, not a live cgroup.
    result = inspect_bonsai_service_policy(properties(), cgroup_root=tmp_path)
    assert result["configured"]["status"] == "PASS"
    assert result["effective"]["status"] == "NOT_ACTIVE"
    assert result["effective"]["values"] is None



def test_gpu_memory_report_exposes_available_vram_and_gtt():
    result = inspect_gpu_memory(1024, 256, 8192, 1024)
    assert result == {
        "status": "PASS",
        "vram_total_bytes": 1024,
        "vram_used_bytes": 256,
        "vram_available_bytes": 768,
        "gtt_total_bytes": 8192,
        "gtt_used_bytes": 1024,
        "gtt_available_bytes": 7168,
        "reasons": [],
    }


@pytest.mark.parametrize(
    "counters",
    [
        (0, 0, 100, 0),
        (100, 101, 100, 0),
        (100, 0, 0, 0),
        (100, 0, 100, 101),
        (-1, 0, 100, 0),
        (True, 0, 100, 0),
        ("100", 0, 100, 0),
    ],
)
def test_gpu_memory_rejects_invalid_or_inconsistent_counters(counters):
    result = inspect_gpu_memory(*counters)
    assert result == {
        "status": "HOLD",
        "reasons": ["GPU_MEMORY_METRICS_INVALID"],
    }
