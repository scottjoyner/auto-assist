"""Hermetic unittest for tools/outbox_attempt_report.py.

Uses only temporary SQLite files under the system temp dir. Never opens the
live outbox DB, contacts a service, or writes outside the temp dir.
Run:
    python3 -m unittest -v tests/test_outbox_attempt_report.py
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "tools" / "outbox_attempt_report.py"


def _run(db_path):
    return subprocess.run(
        [sys.executable, str(CLI), str(db_path)],
        capture_output=True, text=True, timeout=30,
    )


class OutboxAttemptReport(unittest.TestCase):
    def _make_db(self, tmp, rows, secret="sensitive-payload"):
        db = os.path.join(tmp, "outbox.db")
        conn = sqlite3.connect(db)
        try:
            conn.execute(
                "CREATE TABLE outbox (status TEXT, attempt_count INTEGER, payload TEXT)"
            )
            for status, count in rows:
                conn.execute(
                    "INSERT INTO outbox (status, attempt_count, payload) VALUES (?,?,?)",
                    (status, count, secret),
                )
            conn.commit()
        finally:
            conn.close()
        return db

    def test_valid_db_buckets_invariant_readonly_and_no_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = (
                [("pending", 0)] * 3
                + [("pending", 2)] * 2
                + [("dead", 0)]
                + [("claimed", 1)]
                + [("delivered", 4)]
                + [("bogus", 0)]
                + [("pending", "x")]
            )
            db = self._make_db(tmp, rows, secret="TOP-SECRET-DO-NOT-EMIT")
            before = hashlib.sha256(Path(db).read_bytes()).hexdigest()
            proc = _run(db)
            after = hashlib.sha256(Path(db).read_bytes()).hexdigest()
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["total"], len(rows))
            ab = report["attempt_buckets"]
            self.assertEqual(ab["pending"], 3)
            self.assertEqual(ab["retry"], 2)
            self.assertEqual(ab["dead"], 1)
            self.assertEqual(ab["claimed"], 1)
            self.assertEqual(ab["delivered"], 1)
            self.assertEqual(ab["invalid"], 2)
            self.assertTrue(report["invariant"]["buckets_sum_equals_total"])
            self.assertTrue(report["invariant"]["fail_closed"])
            self.assertEqual(report["invariant"]["unknown_buckets"], [])
            self.assertNotIn("TOP-SECRET-DO-NOT-EMIT", proc.stdout)
            self.assertNotIn("payload", proc.stdout)
            self.assertEqual(before, after)

    def test_output_is_bounded(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._make_db(tmp, [("pending", 0)])
            proc = _run(db)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(
                set(report), {"db_path", "total", "attempt_buckets", "invariant"}
            )
            self.assertEqual(
                set(report["attempt_buckets"]),
                {"pending", "retry", "dead", "claimed", "delivered", "invalid"},
            )

    def test_malformed_garbage_db_exits_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "garbage.db")
            Path(db).write_bytes(b"this is not a sqlite database\n")
            proc = _run(db)
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(proc.stdout.strip(), "")
            self.assertIn("error", proc.stderr.lower())

    def test_missing_outbox_table_exits_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = os.path.join(tmp, "no-table.db")
            conn = sqlite3.connect(db)
            try:
                conn.execute("CREATE TABLE other (x)")
                conn.commit()
            finally:
                conn.close()
            proc = _run(db)
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(proc.stdout.strip(), "")

    def test_unreadable_path_exits_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = _run(os.path.join(tmp, "does-not-exist.db"))
            self.assertEqual(proc.returncode, 1)
            self.assertEqual(proc.stdout.strip(), "")

    def test_no_argument_exits_two(self):
        proc = subprocess.run(
            [sys.executable, str(CLI)], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(proc.returncode, 2)


    def test_empty_outbox_table_invariant_holds(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self._make_db(tmp, [], secret="TOP-SECRET-DO-NOT-EMIT")
            before = hashlib.sha256(Path(db).read_bytes()).hexdigest()
            proc = _run(db)
            after = hashlib.sha256(Path(db).read_bytes()).hexdigest()
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["total"], 0)
            self.assertEqual(set(report["attempt_buckets"].values()), {0})
            self.assertTrue(report["invariant"]["buckets_sum_equals_total"])
            self.assertEqual(report["invariant"]["unknown_buckets"], [])
            self.assertTrue(report["invariant"]["fail_closed"])
            self.assertNotIn("TOP-SECRET-DO-NOT-EMIT", proc.stdout)
            self.assertEqual(before, after)

    def test_all_rows_in_one_bucket_invariant_holds(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = [("pending", 0)] * 7
            db = self._make_db(tmp, rows, secret="TOP-SECRET-DO-NOT-EMIT")
            proc = _run(db)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["total"], len(rows))
            buckets = report["attempt_buckets"]
            self.assertEqual(buckets["pending"], len(rows))
            for name, count in buckets.items():
                if name != "pending":
                    self.assertEqual(count, 0, name)
            self.assertTrue(report["invariant"]["buckets_sum_equals_total"])
            self.assertEqual(report["invariant"]["unknown_buckets"], [])
            self.assertTrue(report["invariant"]["fail_closed"])
            self.assertNotIn("TOP-SECRET-DO-NOT-EMIT", proc.stdout)

    def test_unknown_status_row_is_invalid_invariant_holds(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = [("never-seen-status", 3)]
            db = self._make_db(tmp, rows, secret="TOP-SECRET-DO-NOT-EMIT")
            proc = _run(db)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["total"], len(rows))
            buckets = report["attempt_buckets"]
            self.assertEqual(buckets["invalid"], 1)
            for name, count in buckets.items():
                if name != "invalid":
                    self.assertEqual(count, 0, name)
            self.assertTrue(report["invariant"]["buckets_sum_equals_total"])
            self.assertEqual(report["invariant"]["unknown_buckets"], [])
            self.assertTrue(report["invariant"]["fail_closed"])
            self.assertNotIn("TOP-SECRET-DO-NOT-EMIT", proc.stdout)
            self.assertNotIn("never-seen-status", proc.stdout)


if __name__ == "__main__":
    unittest.main()
