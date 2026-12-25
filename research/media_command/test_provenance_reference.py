from dataclasses import replace
import hashlib
from pathlib import Path
import sqlite3
import tempfile
import unittest

from authenticated_completion import AuthenticatedStore
from handoff_reference import Source, produce
from provenance_reference import ProvenanceStore, audit
from restart_reference import StaleEpoch
from wav_fixture import Plan, run_fixture
from worker_receipt import tag

KEY = bytes(range(32))
WAV = Plan(b'\x00\x80\xff\x7f')
PGM = Source(2, 2, b'\x00\x01\xfe\xff')


class ProvenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'media.sqlite'
        self.store = ProvenanceStore.create(self.path, 100)
        self.addCleanup(self.store.close)
        self.store.claim_worker(0, WAV.job, 120, 'worker-a')
        self.store.claim_worker(0, PGM.job(), 120, 'worker-a')

    def wav(self):
        return run_fixture(WAV, 'worker-a', 0, KEY)

    def pgm(self):
        h = produce(PGM, 'worker-a', 0, KEY)
        return h.receipt, h.signature, h.artifact

    def finish(self, plan=WAV, result=None, sample=lambda: 110, store=None):
        if result is None:
            result = self.wav()
        return (store or self.store).complete_media(plan, *result, key_for_worker=lambda _: KEY, sample_tick=sample)

    def counts(self):
        return tuple(self.store.db.execute('SELECT count(*) FROM '+t).fetchone()[0] for t in ('completion', 'provenance', 'artifact_custody'))

    def audit(self):
        return audit(self.path, lambda _: KEY)

    def test_two_real_media_jobs_reopen_and_replay(self):
        a, b = self.wav(), self.pgm()
        self.assertEqual(self.finish(result=a), 'COMMITTED')
        self.assertEqual(self.finish(PGM, b), 'COMMITTED')
        before = self.audit()
        self.assertEqual(before.count, 2)
        peer = ProvenanceStore(self.path)
        self.addCleanup(peer.close)
        peer.restart(0)
        self.assertEqual(self.finish(result=a, store=peer, sample=lambda: self.fail()), 'EXACT_REPLAY')
        self.assertEqual(self.finish(PGM, b, store=peer, sample=lambda: self.fail()), 'EXACT_REPLAY')
        self.assertEqual(self.audit(), before)
        self.assertEqual(self.counts(), (2, 2, 2))

    def test_wrong_media_with_valid_tag(self):
        r, _, data = self.wav()
        bad = data[:-1] + bytes([data[-1] ^ 1])
        r = replace(r, digest=hashlib.sha256(bad).hexdigest())
        with self.assertRaisesRegex(ValueError, 'oracle'):
            self.finish(result=(r, tag(r, KEY), bad))
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_wrong_plan_and_tag(self):
        r, sig, data = self.wav()
        with self.assertRaises(ValueError):
            self.finish(PGM, (r, sig, data))
        with self.assertRaisesRegex(ValueError, 'authentication'):
            self.finish(result=(r, b'x'*32, data))
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_stale_and_expired(self):
        result = self.wav()
        with self.assertRaisesRegex(RuntimeError, 'expired'):
            self.finish(result=result, sample=lambda: 120)
        self.store.restart(0)
        with self.assertRaises(StaleEpoch):
            self.finish(result=result)
        self.assertEqual(self.counts(), (0, 0, 0))

    def test_ignored_provenance_rolls_back_all(self):
        self.store.db.execute('CREATE TRIGGER ignore_prov BEFORE INSERT ON provenance BEGIN SELECT RAISE(IGNORE); END')
        with self.assertRaisesRegex(RuntimeError, 'insertion'):
            self.finish()
        self.assertEqual(self.counts(), (0, 0, 0))
        self.assertEqual(self.store.state(), (0, 100))
        self.assertEqual(self.store.db.execute('SELECT state FROM lease WHERE job=?', (WAV.job,)).fetchone(), ('active',))

    def test_tamper_artifact_and_replay(self):
        result = self.wav()
        self.finish(result=result)
        self.store.db.execute('UPDATE artifact_custody SET payload=?', (b'x'*len(result[2]),))
        with self.assertRaises(ValueError):
            self.audit()
        with self.assertRaisesRegex(RuntimeError, 'readback'):
            self.finish(result=result)

    def test_tamper_source_and_receipt_and_signature(self):
        self.finish()
        for table, col, bad in [('provenance', 'source', b'abcd'), ('artifact_custody', 'canonical', b'x'), ('artifact_custody', 'signature', b'x'*32)]:
            original = self.store.db.execute('SELECT '+col+' FROM '+table).fetchone()[0]
            self.store.db.execute('UPDATE '+table+' SET '+col+'=?', (bad,))
            with self.subTest(col=col), self.assertRaises(ValueError):
                self.audit()
            self.store.db.execute('UPDATE '+table+' SET '+col+'=?', (original,))
        self.assertEqual(self.audit().count, 1)

    def test_missing_and_orphan_records(self):
        self.finish()
        row = self.store.db.execute('SELECT * FROM provenance').fetchone()
        self.store.db.execute('DELETE FROM provenance')
        with self.assertRaisesRegex(RuntimeError, 'incomplete'):
            self.audit()
        self.store.db.execute('INSERT INTO provenance VALUES (?,?,?)', row)
        self.store.db.execute('DELETE FROM completion')
        with self.assertRaisesRegex(RuntimeError, 'incomplete'):
            self.audit()

    def test_assignment_and_lease_tamper(self):
        self.finish()
        self.store.db.execute("UPDATE worker_assignment SET worker='worker-b' WHERE job=?", (WAV.job,))
        with self.assertRaises(ValueError):
            self.audit()
        self.store.db.execute("UPDATE worker_assignment SET worker='worker-a' WHERE job=?", (WAV.job,))
        self.store.db.execute("UPDATE lease SET state='active' WHERE job=?", (WAV.job,))
        with self.assertRaisesRegex(RuntimeError, 'terminal'):
            self.audit()

    def test_readonly_missing_db_and_legacy_bypass_detected(self):
        absent = self.path.with_name('missing.sqlite')
        with self.assertRaises(sqlite3.OperationalError):
            audit(absent, lambda _: KEY)
        self.assertFalse(absent.exists())
        with self.assertRaisesRegex(RuntimeError, 'provenance'):
            self.store.complete_worker(*self.wav(), key_for_worker=lambda _: KEY, sample_tick=lambda: 110)
        legacy = AuthenticatedStore(self.path)
        self.addCleanup(legacy.close)
        r, sig, data = self.wav()
        legacy.complete_worker(r, sig, payload=data, key_for_worker=lambda _: KEY, sample_tick=lambda: 110)
        with self.assertRaisesRegex(RuntimeError, 'incomplete'):
            self.audit()

    def test_external_digest_detects_complete_deletion(self):
        self.finish()
        before = self.audit()
        self.store.db.execute('DELETE FROM provenance')
        self.store.db.execute('DELETE FROM completion')
        self.store.db.execute('DELETE FROM artifact_custody')
        after = self.audit()
        self.assertEqual(after.count, 0)
        self.assertNotEqual(before.digest, after.digest)

    def test_audit_requires_trusted_key(self):
        self.finish()
        with self.assertRaises(ValueError):
            audit(self.path, lambda _: b'x'*32)

    def test_custody_tamper_during_manifest_insert_rolls_back(self):
        self.store.db.execute("CREATE TRIGGER corrupt_custody AFTER INSERT ON provenance BEGIN UPDATE artifact_custody SET payload=X'01' WHERE job=NEW.job; END")
        with self.assertRaisesRegex(RuntimeError, 'custody readback'):
            self.finish()
        self.assertEqual(self.counts(), (0, 0, 0))
        self.assertEqual(self.store.state(), (0, 100))

    def test_orphan_custody_rejected(self):
        self.finish()
        self.store.db.execute('DELETE FROM provenance')
        self.store.db.execute('DELETE FROM completion')
        with self.assertRaisesRegex(RuntimeError, 'incomplete'):
            self.audit()
