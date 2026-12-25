import hashlib
from pathlib import Path
import struct
import tempfile
import unittest

from test_video_preview_reference import KEY, SOURCE, ARTIFACT, manifest_for, review
from video_preview_reference import PreviewStore, preview_job
from video_archive_reference import MAGIC, MAX_ARCHIVE, MAX_JOBS, export_archive, restore_archive, _frame
from worker_receipt import Receipt, tag


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fields(source=SOURCE, artifact=ARTIFACT):
    manifest = manifest_for(source, artifact)
    r = Receipt('worker-a', preview_job(digest(source)), 0, digest(manifest), len(manifest))
    return (r.job.encode(), b'worker-a', bytes(8), r.canonical(), tag(r, KEY), manifest,
            source, artifact, review(source, manifest, artifact)['decoded_sha256'].encode(), b'HOLD')


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'video.sqlite'
        self.store = PreviewStore.create(self.path, 100)
        self.addCleanup(self.store.close)

    def add(self, source=SOURCE, artifact=ARTIFACT):
        f = fields(source, artifact)
        r = Receipt('worker-a', f[0].decode(), 0, digest(f[5]), len(f[5]))
        self.store.claim_worker(0, r.job, 120, r.worker)
        self.assertEqual(self.store.complete_preview(source, f[5], artifact, r, f[4],
                         expected_source=digest(source), key_for_worker=lambda _: KEY,
                         review=review, sample_tick=lambda: 110), 'COMMITTED')

    def export(self, pin=None):
        return export_archive(self.path, expected_digest=pin, key_for_worker=lambda _: KEY, review=review)

    def restore(self, data, pin=None, key=KEY, oracle=review):
        return restore_archive(data, expected_digest=digest(data) if pin is None else pin,
                               key_for_worker=lambda _: key, review=oracle)

    def test_multi_job_deterministic_offline_restore(self):
        self.add()
        self.add(b'other source', b'other artifact')
        data = self.export()
        pin = digest(data)
        self.store.restart(0)
        self.assertEqual(self.export(pin), data)
        expected = tuple(self.store.audit_preview(digest(s), key_for_worker=lambda _: KEY, review=review)
                         for s in (SOURCE, b'other source'))
        self.store.close()
        self.path.unlink()
        self.assertEqual(self.restore(data, pin), tuple(sorted(expected, key=lambda x: x.receipt.job)))

    def test_empty_and_complete_deletion_against_pin(self):
        empty = self.export()
        self.assertEqual(self.restore(empty), ())
        self.add()
        pin = digest(self.export())
        for table in ('completion', 'artifact_custody', 'video_preview', 'worker_assignment', 'lease'):
            self.store.db.execute('DELETE FROM '+table)
        self.assertEqual(self.export(), empty)
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            self.export(pin)
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            self.restore(empty, pin)

    def test_incomplete_history_refused(self):
        self.add()
        self.store.claim_worker(0, 'other', 120, 'worker-a')
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            self.export()
        self.store.restart(0)
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            self.export()

    def test_corrupt_binding_and_orphan_refused(self):
        self.add()
        self.store.db.execute("UPDATE completion SET sha256=?", ('0'*64,))
        with self.assertRaisesRegex(ValueError, 'binding'):
            self.export()
        self.store.db.execute('DELETE FROM video_preview')
        with self.assertRaisesRegex(ValueError, 'incomplete'):
            self.export()

    def test_pin_and_authentication_before_oracle(self):
        self.add()
        data = self.export()
        oracle = lambda *args: self.fail('oracle ran')
        for pin in ('0'*64, None, 'A'*64):
            with self.subTest(pin=pin), self.assertRaises(ValueError):
                restore_archive(data, expected_digest=pin, key_for_worker=lambda _: KEY, review=oracle)
        with self.assertRaisesRegex(ValueError, 'receipt verification'):
            self.restore(data, key=b'x'*32, oracle=oracle)

    def test_rehashed_tamper_and_pixel_mismatch(self):
        f = list(fields())
        for index, replacement in ((3, b'x'), (4, b'x'*32), (7, b'wrong'), (8, b'0'*64)):
            changed = f.copy()
            changed[index] = replacement
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.restore(MAGIC+b'\x01'+_frame(changed))

    def test_order_duplicate_and_hold(self):
        a, b = sorted((fields(), fields(b'other')))
        for rows in ((a, a), (b, a), (a[:-1]+(b'OPEN',),)):
            with self.subTest(count=len(rows)), self.assertRaisesRegex(ValueError, 'order or publication'):
                self.restore(MAGIC+bytes([len(rows)])+b''.join(_frame(f) for f in rows))

    def test_malformed_and_bounds(self):
        data = MAGIC+b'\x01'+_frame(fields())
        for bad in (data[:-1], data+b'x', MAGIC+b'\x01'+struct.pack('>I', 2**32-1),
                    MAGIC+bytes([MAX_JOBS+1]), b'x'*(MAX_ARCHIVE+1), b'x'*len(data)):
            with self.subTest(size=len(bad)), self.assertRaises(ValueError):
                self.restore(bad)

    def test_complete_job_budget(self):
        for i in range(MAX_JOBS):
            self.add(bytes([i]))
        data = self.export()
        self.assertEqual(len(self.restore(data)), MAX_JOBS)
        # Corrupted DB may exceed normal admission; count must fail before review.
        self.store.db.execute('INSERT INTO completion SELECT ?,epoch,sha256,size,publication FROM completion LIMIT 1', ('f'*64,))
        with self.assertRaisesRegex(ValueError, 'job budget'):
            self.export()

    def test_oracle_runs_after_read_transaction(self):
        self.add()
        def interleave(*args):
            # A write on the original connection must succeed: export no longer
            # holds a read transaction, and the captured bytes stay immutable.
            self.store.db.execute("UPDATE video_preview SET decoded=?", ('0'*64,))
            return review(*args)
        data = export_archive(self.path, key_for_worker=lambda _: KEY, review=interleave)
        self.assertEqual(len(self.restore(data)), 1)
        with self.assertRaisesRegex(ValueError, 'pixel digest'):
            self.export()

    def test_missing_database_not_created(self):
        import sqlite3
        path = self.path.with_name('absent.sqlite')
        with self.assertRaises(sqlite3.OperationalError):
            export_archive(path, key_for_worker=lambda _: KEY, review=review)
        self.assertFalse(path.exists())

    def test_all_receipts_validated_before_review(self):
        a, b = sorted((fields(), fields(b'other')))
        b = b[:4]+(b'x'*32,)+b[5:]
        with self.assertRaisesRegex(ValueError, 'receipt verification'):
            self.restore(MAGIC+b'\x02'+_frame(a)+_frame(b), oracle=lambda *args: self.fail('oracle ran'))
