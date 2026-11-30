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

    def test_replaced_socket_is_never_unlinked_at_teardown(self):
        """Cleanup requires the bind-time (dev, ino) receipt-boundary identity.

        A socket swapped in after bind carries different metadata and must
        survive teardown. Socket, stat and filesystem state are all injected,
        so no bind, listener, directory, DB or network traffic is created.
        """
        class SyntheticListener:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def bind(self, path):
                pass

            def listen(self, backlog):
                pass

            def settimeout(self, value):
                pass

            def accept(self):
                raise TimeoutError("synthetic accept timeout")

        replaced = _record(stat.S_IFSOCK | 0o660, ino=99, dev=99)
        with patch.object(listener, "_validate_directory", return_value=None), \
             patch.object(listener, "_validate_socket", return_value=(11, 7)), \
             patch.object(listener.socket, "socket", return_value=SyntheticListener()), \
             patch.object(Path, "exists", return_value=False), \
             patch.object(Path, "is_symlink", return_value=False), \
             patch.object(Path, "lstat", return_value=replaced), \
             patch.object(Path, "unlink", side_effect=AssertionError("replaced socket unlinked")):
            result = listener.serve_rootless_candidate(
                socket_dir=DIR_PATH,
                allowed_peer_uid=UID + 1,
                client_gid=GID,
                session_factory=lambda: object(),
                max_connections=1,
                max_lifetime_seconds=0.2,
            )

        self.assertEqual(result["decision"], "HOLD")
        self.assertEqual(result["accepted_candidate_commands"], 0)
        self.assertEqual(result["rejected_connections"], 0)
        self.assertEqual(result["unconfirmed_socket_replies"], 0)


if __name__ == "__main__":
    unittest.main()
