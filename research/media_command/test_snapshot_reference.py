import hashlib
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from handoff_reference import Source, produce
from provenance_reference import ProvenanceStore, audit, describe
from snapshot_reference import MAGIC, MAX_BYTES, MAX_RECORDS, export_snapshot, restore_snapshot
from wav_fixture import Plan, run_fixture
from worker_receipt import Receipt, tag

KEY = bytes(range(32))
WAV = Plan(b'\x00\x80\xff\x7f')
PGM = Source(2, 2, b'\x00\x01\xfe\xff')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def frame(fields):
    return b''.join(struct.pack('>Q', len(field)) + field for field in fields)


def fields(plan, artifact=None):
    recipe, source, job, expected = describe(plan)
    artifact = expected if artifact is None else artifact
    receipt = Receipt('worker-a', job, 0, digest(artifact), len(artifact))
    return [job.encode(), recipe.encode(), source, receipt.canonical(), tag(receipt, KEY),
            artifact, bytes(8), b'HOLD']


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'fixture.sqlite'
        self.store = ProvenanceStore.create(self.path, 100)
        self.addCleanup(self.store.close)

    def add(self, plan, actual=False):
        recipe, source, job, expected = describe(plan)
        self.store.claim_worker(0, job, 120, 'worker-a')
        if actual and type(plan) is Plan:
            r, s, p = run_fixture(plan, 'worker-a', 0, KEY)
        elif actual:
            h = produce(plan, 'worker-a', 0, KEY)
            r, s, p = h.receipt, h.signature, h.artifact
        else:
            p = expected
            r = Receipt('worker-a', job, 0, digest(p), len(p))
            s = tag(r, KEY)
        self.assertEqual(self.store.complete_media(plan, r, s, p, key_for_worker=lambda _: KEY,
                                                   sample_tick=lambda: 110), 'COMMITTED')

    def export(self, pin=None):
        return export_snapshot(self.path, expected_digest=pin or audit(self.path, lambda _: KEY).digest,
                               key_for_worker=lambda _: KEY)

    def restore(self, data, pin=None, key=KEY):
        return restore_snapshot(data, expected_digest=pin or digest(data), key_for_worker=lambda _: key)

    def test_real_two_job_archive_offline_after_close(self):
        self.add(WAV, actual=True)
        self.add(PGM, actual=True)
        pin = audit(self.path, lambda _: KEY).digest
        data = self.export(pin)
        self.assertEqual(digest(data), pin)
        self.store.close()
        with patch('wav_fixture.execute', side_effect=AssertionError('no worker')), patch('handoff_reference.execute', side_effect=AssertionError('no worker')):
            restored = self.restore(data, pin)
        self.assertEqual(len(restored), 2)
        for plan in (WAV, PGM):
            recipe, source, job, expected = describe(plan)
            item = next(x for x in restored if x.receipt.job == job)
            self.assertEqual((item.recipe, item.source, item.artifact, item.publication), (recipe, source, expected, 'HOLD'))

    def test_stable_after_restart_and_empty(self):
        empty = self.export()
        self.assertEqual(empty, MAGIC)
        self.assertEqual(self.restore(empty), ())
        self.add(WAV)
        before = self.export()
        self.store.restart(0)
        self.assertEqual(self.export(), before)

    def test_checkpoint_rejects_coordinated_deletion(self):
        self.add(WAV)
        pin = audit(self.path, lambda _: KEY).digest
        for table in ('provenance', 'artifact_custody', 'completion'):
            self.store.db.execute('DELETE FROM '+table)
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            self.export(pin)
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            self.restore(MAGIC, pin)

    def test_tamper_and_wrong_key(self):
        self.add(WAV)
        data = self.export()
        with self.assertRaisesRegex(ValueError, 'digest mismatch'):
            self.restore(data[:-1] + b'X', digest(data))
        with self.assertRaisesRegex(ValueError, 'verification'):
            self.restore(data, key=b'x'*32)

    def test_signed_wrong_transform_even_with_matching_digest(self):
        f = fields(WAV, WAV.expected()[:-1]+b'X')
        with self.assertRaisesRegex(ValueError, 'verification'):
            self.restore(MAGIC + frame(f))

    def test_order_duplicate_and_publication(self):
        first, second = sorted((fields(WAV), fields(PGM)))
        for bad in (frame(second)+frame(first), frame(first)*2, frame(first[:-1]+[b'OPEN'])):
            with self.subTest(bad=bad[:16]), self.assertRaisesRegex(ValueError, 'order or publication'):
                self.restore(MAGIC+bad)

    def test_truncated_and_oversized_fields(self):
        row = frame(fields(WAV))
        for bad in (b'\x00', row[:-1], struct.pack('>Q', 2**64-1)):
            with self.subTest(bad=bad[:16]), self.assertRaises(ValueError):
                self.restore(MAGIC+bad)
        with self.assertRaisesRegex(ValueError, 'byte bounds'):
            self.restore(b'x'*(MAX_BYTES+1))

    def test_record_limit_on_both_sides(self):
        plans = [Plan(struct.pack('<h', i)) for i in range(MAX_RECORDS+1)]
        for plan in plans:
            self.add(plan)
        with self.assertRaisesRegex(ValueError, 'record limit'):
            self.export()
        data = MAGIC + b''.join(frame(f) for f in sorted(fields(p) for p in plans))
        with self.assertRaisesRegex(ValueError, 'record limit'):
            self.restore(data)

    def test_missing_custody_and_terminal_state_rejected_on_export(self):
        self.add(WAV)
        pin = audit(self.path, lambda _: KEY).digest
        self.store.db.execute("UPDATE lease SET state='active'")
        with self.assertRaisesRegex(RuntimeError, 'terminal'):
            self.export(pin)
        self.store.db.execute("UPDATE lease SET state='expired'")
        self.store.db.execute('DELETE FROM artifact_custody')
        with self.assertRaisesRegex(RuntimeError, 'incomplete'):
            self.export(pin)

    def test_bad_magic_and_untrusted_digest(self):
        with self.assertRaisesRegex(ValueError, 'format'):
            self.restore(b'x'*len(MAGIC))
        for pin in (None, '', 'x'*64):
            with self.assertRaisesRegex(ValueError, 'trusted expected digest'):
                restore_snapshot(MAGIC, expected_digest=pin, key_for_worker=lambda _: KEY)
