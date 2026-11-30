"""Pure fail-closed units for the rootless research socket metadata boundary.

All stat results are synthesized with unittest.mock; these tests create no
directory, socket, listener, database connection or network traffic.
"""
from __future__ import annotations

import errno
import os
import stat
import unittest
from pathlib import Path
from unittest.mock import patch

from assistx import hermes_broker_rootless_research as listener

DIR_PATH = Path("/tmp/opencode/rootless-boundary-unit/sock")
SOCKET_PATH = DIR_PATH / "broker.sock"
UID = os.geteuid()
GID = os.getegid()


def _record(mode, *, uid=UID, gid=GID, ino=7, dev=11):
    return os.stat_result((mode, ino, dev, 1, uid, gid, 0, 0, 0, 0))


class RootlessMetadataFailClosedTests(unittest.TestCase):
    def test_path_arguments_rejected_before_any_metadata_read(self):
        with patch.object(Path, "lstat", side_effect=AssertionError("metadata read")):
            for path in (Path("relative/sock"), Path("/")):
                with self.subTest(path=path):
                    with self.assertRaisesRegex(
                        listener.CandidateBrokerListenerError, "unsafe_socket_directory"
                    ):
                        listener._validate_directory(path, client_gid=GID)

    def test_untrusted_directory_metadata_fails_closed(self):
        cases = {
            "regular_file": _record(stat.S_IFREG | 0o2710),
            "symlink": _record(stat.S_IFLNK | 0o2710),
            "loose_mode": _record(stat.S_IFDIR | 0o2770),
            "wrong_owner": _record(stat.S_IFDIR | 0o2710, uid=UID + 1),
            "wrong_group": _record(stat.S_IFDIR | 0o2710, gid=GID + 1),
        }
        for name, record in cases.items():
            with self.subTest(case=name):
                with patch.object(Path, "lstat", return_value=record):
                    with self.assertRaisesRegex(
                        listener.CandidateBrokerListenerError, "unsafe_socket_directory"
                    ):
                        listener._validate_directory(DIR_PATH, client_gid=GID)

    def test_missing_directory_metadata_fails_closed(self):
        missing = OSError(errno.ENOENT, "synthetic")
        with patch.object(Path, "lstat", side_effect=missing):
            with self.assertRaisesRegex(
                listener.CandidateBrokerListenerError, "socket_directory_unavailable"
            ):
                listener._validate_directory(DIR_PATH, client_gid=GID)

    def test_untrusted_socket_metadata_fails_closed(self):
        cases = {
            "regular_file": _record(stat.S_IFREG | 0o660),
            "loose_mode": _record(stat.S_IFSOCK | 0o600),
            "wrong_owner": _record(stat.S_IFSOCK | 0o660, uid=UID + 1),
            "wrong_group": _record(stat.S_IFSOCK | 0o660, gid=GID + 1),
        }
        for name, record in cases.items():
            with self.subTest(case=name):
                with patch.object(Path, "lstat", return_value=record):
                    with self.assertRaisesRegex(
                        listener.CandidateBrokerListenerError, "unsafe_socket_permissions"
                    ):
                        listener._validate_socket(SOCKET_PATH, client_gid=GID)

    def test_missing_socket_metadata_fails_closed(self):
        missing = OSError(errno.ENOENT, "synthetic")
        with patch.object(Path, "lstat", side_effect=missing):
            with self.assertRaisesRegex(
                listener.CandidateBrokerListenerError, "socket_permissions_unavailable"
            ):
                listener._validate_socket(SOCKET_PATH, client_gid=GID)

    def test_qualified_socket_returns_device_and_inode_only(self):
        with patch.object(
            Path, "lstat", return_value=_record(stat.S_IFSOCK | 0o660)
        ):
            self.assertEqual(
                listener._validate_socket(SOCKET_PATH, client_gid=GID), (11, 7)
            )


if __name__ == "__main__":
    unittest.main()
