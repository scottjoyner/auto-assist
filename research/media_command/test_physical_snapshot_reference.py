from dataclasses import replace
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest

from handoff_reference import Source, produce
from provenance_reference import Audit, ProvenanceStore, audit
from physical_snapshot_reference import MAX_BYTES, Pin, export, restore
from wav_fixture import Plan, run_fixture

KEY = bytes(range(32))


def key(_):
    return KEY


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / 'source.sqlite'
        self.snapshot = self.root / 'snapshot.sqlite'
        self.target = self.root / 'restored.sqlite'
        self.store = ProvenanceStore.create(self.source, 100)
        self.addCleanup(self.store.close)
        self.plan = Plan(b'\x00\x80\xff\x7f')
        self.store.claim_worker(0, self.plan.job, 120, 'worker-a')
        self.result = run_fixture(self.plan, 'worker-a', 0, KEY)
        self.store.complete_media(self.plan, *self.result, key_for_worker=key, sample_tick=lambda: 110)

    def export(self, expected=None):
        return export(self.source, self.snapshot, expected_history=expected if expected is not None else audit(self.source, key), key_for_worker=key)

    def restore(self, pin):
        return restore(self.snapshot, self.target, pin=pin, key_for_worker=key)

    def test_real_multi_job_restore_and_replay(self):
        image = Source(2, 2, b'\x00\x01\xfe\xff')
        self.store.claim_worker(0, image.job(), 120, 'worker-a')
        h = produce(image, 'worker-a', 0, KEY)
        self.store.complete_media(image, h.receipt, h.signature, h.artifact, key_for_worker=key, sample_tick=lambda: 111)
        self.store.restart(0)
        before = audit(self.source, key)
        pin = self.export(before)
        self.assertEqual((pin.history.count, pin.epoch, pin.clock), (2, 1, 111))
        self.assertEqual(self.restore(pin), pin)
        self.assertEqual(self.target.read_bytes(), self.snapshot.read_bytes())
        peer = ProvenanceStore(self.target)
        self.addCleanup(peer.close)
        self.assertEqual(peer.state(), (1, 111))
        self.assertEqual(peer.complete_media(self.plan, *self.result, key_for_worker=key, sample_tick=lambda: self.fail()), 'EXACT_REPLAY')
        self.assertEqual(peer.complete_media(image, h.receipt, h.signature, h.artifact, key_for_worker=key, sample_tick=lambda: self.fail()), 'EXACT_REPLAY')
        self.assertEqual(audit(self.target, key), before)

    def test_active_and_expired_incomplete_leases_refused(self):
        self.store.claim_worker(0, 'other', 120, 'worker-a')
        with self.assertRaisesRegex(ValueError, 'active lease'):
            self.export()
        self.store.restart(0)
        with self.assertRaisesRegex(ValueError, 'nonterminal'):
            self.export()
        self.assertFalse(self.snapshot.exists())

    def test_expected_history_required(self):
        with self.assertRaisesRegex(ValueError, 'trusted history mismatch'):
            self.export(Audit(0, '0'*64))
        self.assertFalse(self.snapshot.exists())

    def test_raw_tamper_and_truncation_rejected(self):
        pin = self.export()
        data = self.snapshot.read_bytes()
        for bad in (data[:-1], data[:-1]+bytes([data[-1]^1])):
            self.snapshot.write_bytes(bad)
            with self.assertRaisesRegex(ValueError, 'byte pin'):
                self.restore(pin)
            self.assertFalse(self.target.exists())

    def test_wrong_logical_pin_rejected(self):
        pin = self.export()
        for changed in (replace(pin, clock=pin.clock+1), replace(pin, history=Audit(0, '0'*64))):
            with self.assertRaisesRegex(ValueError, 'logical pin'):
                self.restore(changed)
        self.assertFalse(self.target.exists())

    def test_existing_paths_and_sidecar_not_overwritten(self):
        pin = self.export()
        original = self.snapshot.read_bytes()
        with self.assertRaises(FileExistsError):
            self.export()
        self.assertEqual(self.snapshot.read_bytes(), original)
        self.target.write_bytes(b'keep')
        with self.assertRaises(FileExistsError):
            self.restore(pin)
        self.assertEqual(self.target.read_bytes(), b'keep')
        self.target.unlink()
        side = Path(str(self.target)+'-wal')
        side.write_bytes(b'keep wal')
        with self.assertRaises(FileExistsError):
            self.restore(pin)
        self.assertFalse(self.target.exists())
        self.assertEqual(side.read_bytes(), b'keep wal')

    def test_wrong_key_rejected_without_publish(self):
        pin = self.export()
        with self.assertRaises(ValueError):
            restore(self.snapshot, self.target, pin=pin, key_for_worker=lambda _: b'x'*32)
        self.assertFalse(self.target.exists())

    def test_oversized_file_and_symlink_refused(self):
        pin = self.export()
        with self.snapshot.open('r+b') as f:
            f.truncate(MAX_BYTES+1)
        with self.assertRaisesRegex(ValueError, 'size'):
            self.restore(pin)
        self.snapshot.unlink()
        self.snapshot.symlink_to(self.source)
        with self.assertRaises(OSError):
            self.restore(pin)
        self.assertFalse(self.target.exists())

    def test_raw_pin_matches_but_invalid_database_refused(self):
        pin = self.export()
        data = b'not a sqlite database'
        self.snapshot.write_bytes(data)
        bad = replace(pin, size=len(data), sha256=hashlib.sha256(data).hexdigest())
        with self.assertRaises(sqlite3.DatabaseError):
            self.restore(bad)
        self.assertFalse(self.target.exists())

    def test_corrupt_artifact_refused_at_export(self):
        history = audit(self.source, key)
        self.store.db.execute("UPDATE artifact_custody SET payload=X'00'")
        with self.assertRaises(ValueError):
            self.export(history)
        self.assertFalse(self.snapshot.exists())

    def test_missing_source_not_created(self):
        absent = self.root / 'absent.sqlite'
        with self.assertRaises(sqlite3.OperationalError):
            export(absent, self.snapshot, expected_history=Audit(0, '0'*64), key_for_worker=key)
        self.assertFalse(absent.exists())
        self.assertFalse(self.snapshot.exists())

    def test_invalid_pin_refused(self):
        for args in (('A'*64, 1, Audit(0, '0'*64), 0, 0), ('0'*64, True, Audit(0, '0'*64), 0, 0), ('0'*64, 1, Audit(65, '0'*64), 0, 0)):
            with self.assertRaises(ValueError):
                Pin(*args)

    def test_wal_source_backup_includes_committed_history(self):
        self.assertEqual(self.store.db.execute('PRAGMA journal_mode=WAL').fetchone(), ('wal',))
        image = Source(1, 2, b'\x00\xff')
        self.store.claim_worker(0, image.job(), 120, 'worker-a')
        h = produce(image, 'worker-a', 0, KEY)
        self.store.complete_media(image, h.receipt, h.signature, h.artifact, key_for_worker=key, sample_tick=lambda: 111)
        pin = self.export()
        self.assertEqual(pin.history.count, 2)
        self.restore(pin)
        self.assertEqual(audit(self.target, key), pin.history)

    def test_export_size_budget(self):
        history = audit(self.source, key)
        self.store.db.execute('CREATE TABLE padding (data BLOB)')
        self.store.db.execute('INSERT INTO padding VALUES (zeroblob(?))', (MAX_BYTES,))
        with self.assertRaisesRegex(ValueError, 'source exceeds'):
            self.export(history)
        self.assertFalse(self.snapshot.exists())
