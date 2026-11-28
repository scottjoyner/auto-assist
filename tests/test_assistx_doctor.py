"""Hermetic unittest coverage for scripts/assistx_doctor.py.

Every test injects its own state: the environment comes from ``patch.dict``,
filesystem predicates and subprocess/HTTP calls are monkeypatched, and a fresh
module instance is loaded per test so CLI-set module globals never leak.  No
test spawns a process, performs network I/O, reads ``~/bin``, or reaches a live
service.  The doctor is loaded straight from its file so these tests do not
depend on the repo's pytest/conftest bootstrap.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

_DOCTOR_PATH = Path(__file__).resolve().parents[1] / "scripts" / "assistx_doctor.py"


def _load_doctor():
    """Load a fresh doctor module so CLI-mutated globals stay isolated."""
    spec = importlib.util.spec_from_file_location("assistx_doctor_under_test", _DOCTOR_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tripwire(*_args, **_kwargs):
    raise AssertionError("hermetic test attempted forbidden live IO / service access")


class EnvDerivedPathsTest(unittest.TestCase):
    """Requisition 1: project/src paths come from injected env, not stale checkouts."""

    def test_compose_dir_and_name_come_from_environment(self):
        doctor = _load_doctor()
        root_dir = "/opt/hermetic/compose-root"
        env = {
            doctor.COMPOSE_DIR_ENV: root_dir,
            doctor.COMPOSE_PROJECT_ENV: "wt-ab3bb64",
            "COMPOSE_FILE": "compose.canary.yml:compose.override.yml",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            name, root, files = doctor.compose_sources()

        self.assertEqual(name, "wt-ab3bb64")
        self.assertEqual(root, Path(root_dir))
        self.assertEqual(files, [root / "compose.canary.yml", root / "compose.override.yml"])
        for p in (root, *files):
            self.assertNotIn("auto-assist", str(p))
            self.assertNotIn("auto-assign", str(p))
            self.assertNotIn("bin", p.parts)

    def test_cli_project_overrides_env_name(self):
        doctor = _load_doctor()
        with mock.patch.dict(os.environ, {doctor.COMPOSE_DIR_ENV: "/opt/hermetic/root"}, clear=True), \
             mock.patch.object(doctor.Path, "is_file", return_value=False):
            name, root, files = doctor.compose_sources("cli-project")
        self.assertEqual(name, "cli-project")
        self.assertTrue(all(str(f).startswith(str(root)) for f in files))

    def test_default_root_is_repo_relative_and_home_is_never_touched(self):
        doctor = _load_doctor()
        expected_root = Path(doctor.__file__).resolve().parents[1]
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(doctor.Path, "home", side_effect=_tripwire), \
             mock.patch.object(doctor.Path, "is_file", return_value=False):
            _name, root, files = doctor.compose_sources()
        self.assertEqual(root, expected_root)
        self.assertEqual(files, [expected_root / "docker-compose.yml"])
        # Deliberately do NOT assert on checkout directory names: the canonical
        # checkout is /home/scott/git/auto-assist, so a name-based ban would
        # fail there and pass only in a scratch worktree. The equality above
        # is the real repo-relative guarantee.


class SrcDirEnvTest(unittest.TestCase):
    """Requisition 1 (src half): alert import root comes from injected env."""

    def test_alert_import_root_comes_from_env(self):
        doctor = _load_doctor()
        sentinel_src = "/opt/hermetic/src-root"
        fake_notify = mock.Mock()
        assistx_pkg = types.ModuleType("assistx")
        assistx_pkg.__path__ = []  # mark as a package for `from assistx.alerts import ...`
        alerts_mod = types.ModuleType("assistx.alerts")
        alerts_mod.pushcut_notify = fake_notify
        assistx_pkg.alerts = alerts_mod

        fail_finding = {"check": "endpoint:stub", "status": "fail", "detail": "injected"}
        with mock.patch.dict(os.environ, {doctor.SRC_DIR_ENV: sentinel_src}), \
             mock.patch.dict(sys.modules, {
                 "assistx": assistx_pkg, "assistx.alerts": alerts_mod,
             }), \
             mock.patch.object(doctor, "findings", return_value=[fail_finding]), \
             mock.patch.object(doctor.Path, "mkdir", return_value=None), \
             mock.patch.object(doctor.Path, "write_text", return_value=None):
            original_path = list(sys.path)
            try:
                rc = doctor.main(["--out", "/opt/hermetic/report.json", "--quiet"])
                inserted = sys.path[0] if sys.path else ""
            finally:
                sys.path[:] = original_path

        self.assertEqual(rc, 1)
        self.assertEqual(inserted, sentinel_src)
        self.assertNotIn("auto-assist", inserted)
        self.assertNotIn("auto-assign", inserted)
        fake_notify.assert_called_once()


class ComposeFindingsTest(unittest.TestCase):
    """Requisition 2: missing registered files -> reported FAIL, never repaired."""

    def test_missing_registered_files_are_a_fail_finding_not_a_repair(self):
        doctor = _load_doctor()
        runner = mock.Mock()
        env = {
            doctor.COMPOSE_DIR_ENV: "/opt/hermetic/absent-project",
            doctor.COMPOSE_PROJECT_ENV: "wt-ab3bb64",
            "COMPOSE_FILE": "docker-compose.yml:compose.override.yml",
        }
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(doctor.Path, "is_file", return_value=False), \
             mock.patch.object(doctor.Path, "write_text", side_effect=_tripwire), \
             mock.patch.object(doctor.Path, "write_bytes", side_effect=_tripwire), \
             mock.patch.object(doctor.Path, "mkdir", side_effect=_tripwire):
            out = doctor.compose_findings(runner=runner)

        runner.assert_not_called()  # no subprocess, no docker render
        self.assertEqual(len(out), 1)
        finding = out[0]
        self.assertEqual(finding["check"], "compose:wt-ab3bb64:config-files")
        self.assertEqual(finding["status"], "fail")
        self.assertIn("missing", finding["detail"])
        self.assertIn("docker-compose.yml", finding["detail"])
        self.assertIn("compose.override.yml", finding["detail"])
        # The wt-ab3bb64 case is reported, not silently skipped or repaired.
        self.assertFalse(any("config-reproducible" in f["check"] for f in out))

    def test_injected_runner_is_used_when_files_are_present(self):
        doctor = _load_doctor()
        runner = mock.Mock(return_value=types.SimpleNamespace(stdout="", stderr=""))
        env = {
            doctor.COMPOSE_DIR_ENV: "/opt/hermetic/present-project",
            doctor.COMPOSE_PROJECT_ENV: "hermetic",
            "COMPOSE_FILE": "docker-compose.yml",
        }
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(doctor.Path, "is_file", return_value=True):
            out = doctor.compose_findings(runner=runner)

        runner.assert_called_once()
        argv = runner.call_args.args[0]
        self.assertEqual(argv[:4], ["docker", "compose", "-p", "hermetic"])
        self.assertIn("config", argv)
        self.assertIn("--quiet", argv)
        self.assertEqual(out[-1]["check"], "compose:hermetic:config-reproducible")
        self.assertEqual(out[-1]["status"], "healthy")


class SkipComposeTest(unittest.TestCase):
    """Requisition 3: --skip-compose-check suppresses only compose checks."""

    def test_skip_flag_suppresses_only_compose_checks(self):
        doctor = _load_doctor()
        stub_compose = [
            {"check": "compose:wt-ab3bb64:config-files", "status": "fail", "detail": "stub"}
        ]
        with mock.patch.object(doctor, "http_ok", return_value=(True, "injected ok")), \
             mock.patch.object(doctor.subprocess, "run",
                               return_value=types.SimpleNamespace(stdout="")), \
             mock.patch.object(doctor, "FRESHNESS_CHECKS", []), \
             mock.patch.object(doctor, "held_producers", return_value=(set(), "")), \
             mock.patch.object(doctor, "compose_findings", return_value=stub_compose) as cf:
            doctor.SKIP_COMPOSE_CHECK = False
            doctor.COMPOSE_PROJECT_FILTER = ""
            with_checks = doctor.findings()
            doctor.SKIP_COMPOSE_CHECK = True
            without_checks = doctor.findings()
            self.assertEqual(cf.call_count, 1)  # compose ran only in the first pass
            doctor.SKIP_COMPOSE_CHECK = False

        composes = lambda rows: [f["check"] for f in rows if f["check"].startswith("compose:")]
        others = lambda rows: [f["check"] for f in rows if not f["check"].startswith("compose:")]
        self.assertEqual(composes(with_checks), [stub_compose[0]["check"]])
        self.assertEqual(composes(without_checks), [])
        self.assertTrue(others(with_checks))  # non-compose checks still run
        self.assertEqual(others(with_checks), others(without_checks))  # unchanged by the flag


class HermeticityTest(unittest.TestCase):
    """Requisition 4: no test touches ~/bin, subprocess, network, or live services."""

    def test_tripwires_block_bin_and_live_service_access(self):
        doctor = _load_doctor()
        env = {
            doctor.COMPOSE_DIR_ENV: "/opt/hermetic/absent-project",
            doctor.COMPOSE_PROJECT_ENV: "wt-ab3bb64",
            "COMPOSE_FILE": "docker-compose.yml",
        }
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(doctor.subprocess, "run", side_effect=_tripwire), \
             mock.patch.object(doctor.urllib.request, "urlopen", side_effect=_tripwire), \
             mock.patch.object(doctor.Path, "home", side_effect=_tripwire), \
             mock.patch.object(doctor.Path, "is_file", return_value=True), \
             mock.patch.object(doctor.Path, "write_text", side_effect=_tripwire), \
             mock.patch.object(doctor.Path, "write_bytes", side_effect=_tripwire), \
             mock.patch.object(doctor.Path, "mkdir", side_effect=_tripwire):
            runner = mock.Mock()
            out = doctor.compose_findings(runner=runner)

        # With files present the render path actually runs: the injected
        # runner is reached, so the tripwires had a real chance to fire and
        # the "no live IO" assertions below are not vacuous.
        runner.assert_called_once()
        self.assertEqual([f["status"] for f in out], ["healthy", "healthy"])
        self.assertTrue(all("bin" not in f["check"] for f in out))
        self.assertTrue(all("/home/" not in f["detail"] for f in out))


if __name__ == "__main__":
    unittest.main()
