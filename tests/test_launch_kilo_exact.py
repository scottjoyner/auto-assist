#!/usr/bin/env python3
"""Tests for launch_kilo_exact.py - narrowest launch/registration helper."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

# Add the scripts directory to the path
sys.path.insert(0, str(pathlib.Path(__file__).parent))


class TestLaunchKiloExact(unittest.TestCase):
    """Test cases for the launch_kilo_exact helper."""

    def setUp(self):
        """Set up test fixtures."""
        self.temp_dir = pathlib.Path(tempfile.mkdtemp())
        self.trace_exporter_path = pathlib.Path(__file__).parent / "export_opencode_session_traces.py"

    def tearDown(self):
        """Clean up test fixtures."""
        if self.temp_dir.exists():
            import shutil

            shutil.rmtree(self.temp_dir)

    def test_route_kind_exact_model(self):
        """Test that exact model IDs are correctly identified as 'exact'."""
        from scripts.launch_kilo_exact import route_kind

        exact_model = "kilo/meta-llama/Meta-Llama-3.1-405B-Instruct"
        self.assertEqual(route_kind(exact_model), "exact")

        # Router aliases should be identified as 'alias'
        alias_model = "kilo/auto"
        self.assertEqual(route_kind(alias_model), "alias")

        openrouter_alias = "openrouter/free"
        self.assertEqual(route_kind(openrouter_alias), "alias")

    def test_is_exact_kilo_free_model(self):
        """Test exact Kilo free model identification."""
        from scripts.launch_kilo_exact import is_exact_kilo_free_model

        # Test with a known exact Kilo free model
        result = is_exact_kilo_free_model("kilo/meta-llama/Meta-Llama-3.1-405B-Instruct")
        self.assertTrue(result)

        # Test with a non-Kilo model
        result = is_exact_kilo_free_model("openrouter/meta-llama/Meta-Llama-3.1-405B-Instruct")
        self.assertFalse(result)

        # Test with a router alias
        result = is_exact_kilo_free_model("kilo/auto")
        self.assertFalse(result)

    def test_route_kind_router_alias(self):
        """Test that router alias tokens are correctly identified."""
        from scripts.launch_kilo_exact import route_kind

        for alias in ["free", "auto", "router", "any", "best", "default"]:
            with self.subTest(alias=alias):
                model_id = f"kilo/{alias}"
                self.assertEqual(route_kind(model_id), "alias")

    def test_validate_kilo_model_router_alias_rejection(self):
        """Test that router aliases are rejected for real work."""
        from scripts.launch_kilo_exact import validate_kilo_model

        # Use proper router alias tokens from ROUTE_ALIAS_TOKENS
        router_aliases = ["kilo/auto", "kilo/free", "kilo/router", "kilo/any", "kilo/best", "kilo/default"]

        for alias in router_aliases:
            with self.subTest(alias=alias):
                with self.assertRaises(ValueError) as cm:
                    validate_kilo_model(alias)

                self.assertIn("Router aliases are not allowed", str(cm.exception))

    def test_validate_kilo_model_validation_error(self):
        """Test validation error for non-Kilo models."""
        from scripts.launch_kilo_exact import validate_kilo_model

        # Mock the is_exact_kilo_free_model to return False for non-Kilo models
        with patch("scripts.launch_kilo_exact.is_exact_kilo_free_model") as mock_is_kilo:
            mock_is_kilo.return_value = False

            with self.assertRaises(ValueError) as cm:
                validate_kilo_model("openrouter/meta-llama/Meta-Llama-3.1-405B-Instruct")

            self.assertIn("not an explicitly qualified exact Kilo free model", str(cm.exception))

    def test_launch_opencode_noninteractive_command_construction(self):
        """Test that the noninteractive launch command is correctly constructed."""
        from scripts.launch_kilo_exact import _opencode_binary, launch_opencode_noninteractive

        with patch("scripts.launch_kilo_exact._opencode_binary") as mock_opencode:
            mock_opencode.return_value = "/fake/opencode"

            model_id = "kilo/meta-llama/Meta-Llama-3.1-405B-Instruct"
            objective = "Test objective"
            worktree = "/fake/worktree"
            pid = 12345
            session_id = "test-session-123"

            with patch("subprocess.run") as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")

                launch_opencode_noninteractive(
                    model_id=model_id,
                    objective=objective,
                    worktree=worktree,
                    pid=pid,
                    session_id=session_id,
                )

                # Verify command construction
                mock_run.assert_called_once()
                call_args = mock_run.call_args
                cmd = call_args[0][0]

                self.assertEqual(cmd[0], "/fake/opencode")
                self.assertEqual(cmd[1], "run")
                self.assertEqual(cmd[2], "--model")
                self.assertEqual(cmd[3], model_id)
                self.assertEqual(cmd[4], "--worktree")
                self.assertEqual(cmd[5], worktree)
                self.assertEqual(cmd[6], "--no-interactive")
                self.assertEqual(cmd[7], "--stdin")
                self.assertEqual(cmd[8], "/dev/null")
                self.assertEqual(cmd[9], objective)

    def test_register_launch_basic(self):
        """Test basic launch registration."""
        from scripts.launch_kilo_exact import register_launch

        model_id = "kilo/meta-llama/Meta-Llama-3.1-405B-Instruct"
        objective = "Test objective"
        worktree = "/fake/worktree"
        pid = 12345
        session_id = "test-session-123"
        status = "launched"

        result = register_launch(
            model_id=model_id,
            objective=objective,
            worktree=worktree,
            pid=pid,
            session_id=session_id,
            status=status,
        )

        self.assertEqual(result["session_id"], session_id)
        self.assertEqual(result["requested_model"], model_id)
        self.assertEqual(result["resolved_model"], None)
        self.assertEqual(result["effective_model"], model_id)
        self.assertEqual(result["route_kind"], "exact")
        self.assertEqual(result["model_attribution"], "exact-request")
        self.assertEqual(result["model_identity_complete"], True)
        self.assertEqual(result["worktree"], worktree)
        self.assertEqual(result["fleet_pid"], pid)
        self.assertEqual(result["objective"], objective)
        self.assertEqual(result["status"], status)

    def test_register_launch_with_trace_exporter(self):
        """Test launch registration with trace exporter integration."""
        from scripts.launch_kilo_exact import register_launch

        model_id = "kilo/meta-llama/Meta-Llama-3.1-405B-Instruct"
        objective = "Test objective"
        worktree = "/fake/worktree"
        pid = 12345
        session_id = "test-session-123"
        status = "launched"

        result = register_launch(
            model_id=model_id,
            objective=objective,
            worktree=worktree,
            pid=pid,
            session_id=session_id,
            status=status,
            trace_exporter_path=self.trace_exporter_path,
        )

        # Should still work even if trace exporter integration fails
        self.assertEqual(result["session_id"], session_id)
        self.assertEqual(result["requested_model"], model_id)

    @patch("scripts.launch_kilo_exact.validate_kilo_model")
    @patch("scripts.launch_kilo_exact.launch_opencode_noninteractive")
    @patch("scripts.launch_kilo_exact.register_launch")
    @patch("uuid.uuid4")
    def test_launch_kilo_exact_success(self, mock_uuid, mock_register, mock_launch, mock_validate):
        """Test successful launch of exact Kilo model."""
        from scripts.launch_kilo_exact import launch_kilo_exact

        mock_validate.return_value = None
        mock_launch.return_value = MagicMock(returncode=0, stdout="", stderr="")
        mock_register.return_value = {"session_id": "test-session-123"}
        mock_uuid.return_value = "test-session-123"

        result = launch_kilo_exact(
            model_id="kilo/meta-llama/Meta-Llama-3.1-405B-Instruct",
            objective="Test objective",
            worktree="/fake/worktree",
            trace_exporter_path=self.trace_exporter_path,
        )

        self.assertTrue(result["success"])
        self.assertEqual(result["model_id"], "kilo/meta-llama/Meta-Llama-3.1-405B-Instruct")
        self.assertEqual(result["registration"]["session_id"], "test-session-123")

    @patch("scripts.launch_kilo_exact.validate_kilo_model")
    @patch("scripts.launch_kilo_exact.launch_opencode_noninteractive")
    @patch("scripts.launch_kilo_exact.register_launch")
    @patch("uuid.uuid4")
    def test_launch_kilo_exact_failure(self, mock_uuid, mock_register, mock_launch, mock_validate):
        """Test failed launch of exact Kilo model."""
        from scripts.launch_kilo_exact import launch_kilo_exact

        mock_validate.return_value = None
        mock_launch.return_value = MagicMock(returncode=1, stdout="", stderr="Launch failed")
        mock_register.return_value = {"session_id": "test-session-123"}
        mock_uuid.return_value = "test-session-123"

        result = launch_kilo_exact(
            model_id="kilo/meta-llama/Meta-Llama-3.1-405B-Instruct",
            objective="Test objective",
            worktree="/fake/worktree",
            trace_exporter_path=self.trace_exporter_path,
        )

        self.assertFalse(result["success"])
        self.assertEqual(result["registration"]["session_id"], "test-session-123")

    def test_main_dry_run_mode(self):
        """Test main function in dry-run mode."""
        from scripts.launch_kilo_exact import main

        with patch("scripts.launch_kilo_exact.launch_kilo_exact") as mock_launch:
            mock_launch.return_value = {
                "success": True,
                "registration": {"session_id": "test-session-123"},
                "launch_result": {"returncode": 0},
            }

            sys.argv = [
                "launch_kilo_exact.py",
                "--model",
                "kilo/meta-llama/Meta-Llama-3.1-405B-Instruct",
                "--objective",
                "Test objective",
                "--worktree",
                "/fake/worktree",
                "--dry-run",
            ]

            result = main()
            self.assertEqual(result, 0)


if __name__ == "__main__":
    unittest.main()
