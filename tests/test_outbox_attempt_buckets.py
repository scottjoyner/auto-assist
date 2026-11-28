"""Stdlib-only validation of the additive forward-port module (scratch only).

Never opens the live outbox DB. Run:
    python3 -m unittest -v tests/test_outbox_attempt_buckets.py
"""
import hashlib
import importlib.util
import os
import sqlite3
import tempfile
import unittest
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "attempt_buckets", ROOT / "src/assistx/outbox_attempt_buckets.py"
)
MOD = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MOD)
classify = MOD.classify_outbox_attempt_count


class AttemptBucketContract(unittest.TestCase):
    def test_boundaries_with_cap_nine_and_default_ten(self):
        cases = {
            ("pending", 0): "pending", ("pending", 1): "retry",
            ("pending", 8): "retry", ("pending", 9): "dead",
            ("failed", 0): "invalid", ("failed", 3): "retry",
            ("dead", 0): "dead", ("claimed", 3): "claimed",
            ("delivered", 3): "delivered", ("bogus", 0): "invalid",
        }
        for (status, count), expected in cases.items():
            with self.subTest(status=status, attempt_count=count):
                self.assertEqual(classify(status, count, 9), expected)
        self.assertEqual(MOD.MAX_RETRIES, 10)
        self.assertEqual(classify("pending", 9), "retry")
        self.assertEqual(classify("pending", 10), "dead")
        self.assertEqual(classify("pending", 9, 9), "dead")

    def test_malformed_counts_fail_closed(self):
        for bad in (-1, -9, "0", 0.0, True, None):
            with self.subTest(attempt_count=bad):
                self.assertEqual(classify("pending", bad, 9), "invalid")
        self.assertEqual(classify("pending", 0, -1), "invalid")

    def test_distribution_invariant(self):
        rows = [("pending", 0)] * 28 + [("pending", 3)] * 6 + [("pending", 9)] * 14
        counts = Counter(classify(s, c, 9) for s, c in rows)
        self.assertEqual(len(rows), 48)
        self.assertEqual([counts[k] for k in ("pending", "retry", "dead")], [28, 6, 14])
        self.assertEqual(sum(counts.values()), len(rows))
        self.assertTrue(set(counts).issubset(set(MOD.ATTEMPT_BUCKETS)))

    def test_probe_is_read_only_and_derives_buckets(self):
        with tempfile.TemporaryDirectory(dir=str(ROOT)) as tmp:
            db = os.path.join(tmp, "probe.db")
            now = datetime.now(timezone.utc).isoformat()
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE outbox (status TEXT, attempt_count INTEGER, created_at TEXT)")
            conn.executemany(
                "INSERT INTO outbox VALUES (?, ?, ?)",
                [("pending", 0, now)] * 28 + [("pending", 3, now)] * 6
                + [("pending", 9, now)] * 14,
            )
            conn.commit()
            conn.close()

            def digest():
                with open(db, "rb") as handle:
                    return hashlib.sha256(handle.read()).hexdigest()

            before = digest()
            health = MOD.read_queue_health(db, max_retries=9)
            self.assertEqual(before, digest())
            self.assertEqual(health["total"], 48)
            self.assertEqual(health["attempt_buckets"]["pending"], 28)
            self.assertEqual(health["attempt_buckets"]["retry"], 6)
            self.assertEqual(health["attempt_buckets"]["dead"], 14)
            self.assertEqual(health["attempt_buckets"]["invalid"], 0)
            self.assertEqual(sum(health["attempt_buckets"].values()), health["total"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
