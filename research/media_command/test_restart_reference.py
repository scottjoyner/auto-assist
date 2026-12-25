from pathlib import Path
import sqlite3
import tempfile
import unittest

from clock_reference import CoordinatorClock, MAX_TICK, restart_plan
from restart_reference import RestartReceipt, RestartStore, StaleEpoch, pack


class RestartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "fixture.sqlite"
        self.store = RestartStore.create(self.path, 100)
        self.addCleanup(self.store.close)

    def open_peer(self):
        peer = RestartStore(self.path)
        self.addCleanup(peer.close)
        return peer

    def test_restart_reopen(self):
        self.store.claim(0, "a", 120)
        self.store.claim(0, "b", 110)
        self.assertEqual(self.store.restart(0), RestartReceipt(1, 120, 2))
        peer = self.open_peer()
        self.assertEqual(peer.state(), (1, 120))
        self.assertEqual(peer.db.execute("SELECT state FROM lease ORDER BY job").fetchall(), [("expired",), ("expired",)])
        self.assertEqual(peer.restart(1), RestartReceipt(2, 120, 0))

    def test_stale_peer_cannot_write(self):
        peer = self.open_peer()
        self.store.restart(0)
        for action in (lambda: peer.restart(0), lambda: peer.persist(0, 101),
                       lambda: peer.claim(0, "stale", 101)):
            with self.assertRaises(StaleEpoch):
                action()
        self.assertEqual(peer.state(), (1, 100))

    def test_clock_callback_and_latch(self):
        receipt = self.store.restart(0)
        samples = iter((0, 2_000_000, 3_000_000))
        clock = CoordinatorClock(restart_plan(receipt.clock, ()),
                                 lambda n: self.store.persist(receipt.epoch, n),
                                 lambda: next(samples))
        self.assertEqual(clock.advance(), 102)
        self.open_peer().restart(1)
        with self.assertRaises(StaleEpoch):
            clock.advance()
        with self.assertRaisesRegex(RuntimeError, "held"):
            clock.advance()

    def test_rollback_after_lease_update(self):
        self.store.claim(0, "a", 120)
        self.store.db.execute("CREATE TRIGGER fail_epoch BEFORE UPDATE OF epoch ON coordinator BEGIN SELECT RAISE(ABORT, 'fixture failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.restart(0)
        peer = self.open_peer()
        self.assertEqual(peer.state(), (0, 100))
        self.assertEqual(peer.db.execute("SELECT state FROM lease").fetchone(), ("active",))
        self.store.db.execute("DROP TRIGGER fail_epoch")
        self.assertEqual(peer.restart(0), RestartReceipt(1, 120, 1))

    def test_writer_contention_fails_closed(self):
        peer = self.open_peer()
        self.store.db.execute("BEGIN IMMEDIATE")
        try:
            with self.assertRaises(sqlite3.OperationalError):
                peer.restart(0)
        finally:
            self.store.db.rollback()
        self.assertEqual(peer.state(), (0, 100))

    def test_unsigned_high_ticks(self):
        self.store.persist(0, 1 << 63)
        self.store.claim(0, "high", MAX_TICK - 1)
        self.assertEqual(self.store.restart(0), RestartReceipt(1, MAX_TICK - 1, 1))
        self.assertEqual(self.open_peer().state(), (1, MAX_TICK - 1))

    def test_inconsistent_census(self):
        self.store.claim(0, "a", 120)
        self.store.db.execute("UPDATE lease SET epoch=?", (pack(1),))
        with self.assertRaisesRegex(RuntimeError, "inconsistent"):
            self.store.restart(0)
        self.assertEqual(self.store.state(), (0, 100))

    def test_epoch_exhaustion(self):
        self.store.db.execute("UPDATE coordinator SET epoch=?", (pack(MAX_TICK),))
        with self.assertRaises(OverflowError):
            self.store.restart(MAX_TICK)
        self.assertEqual(self.store.state(), (MAX_TICK, 100))

    def test_invalid_and_duplicate_claims(self):
        for expiry in (99, 100, True, MAX_TICK):
            with self.assertRaises(ValueError):
                self.store.claim(0, "bad", expiry)
        self.store.claim(0, "a", 120)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.claim(0, "a", 130)
        with self.assertRaises(ValueError):
            self.store.persist(0, 99)
        self.assertEqual(self.store.restart(0), RestartReceipt(1, 120, 1))

    def test_missing_store_not_created(self):
        absent = self.path.with_name("absent.sqlite")
        with self.assertRaises(sqlite3.OperationalError):
            RestartStore(absent)
        self.assertFalse(absent.exists())
        with self.assertRaises(FileExistsError):
            RestartStore.create(self.path)
