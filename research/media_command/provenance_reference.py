"""MC-010G: atomic synthetic media provenance and snapshot audit."""
from dataclasses import dataclass
import hashlib
import sqlite3
import struct

from authenticated_completion import AuthenticatedStore
from completion_reference import Evidence
from custody_reference import bind
from handoff_reference import Source
from restart_reference import pack, unpack
from wav_fixture import Plan
from worker_receipt import Receipt, verify


def describe(plan):
    if type(plan) is Plan:
        return 'wav-half-v1', plan.pcm, plan.job, plan.expected()
    if type(plan) is Source:
        source = struct.pack('>HH', plan.width, plan.height) + plan.pixels
        return 'pgm-invert-v1', source, plan.job(), plan.header() + bytes(255-p for p in plan.pixels)
    raise ValueError('unsupported typed plan')


def reconstruct(recipe, source):
    if type(source) is not bytes:
        raise ValueError('invalid source')
    if recipe == 'wav-half-v1':
        return Plan(source)
    if recipe == 'pgm-invert-v1' and 5 <= len(source) <= 1028:
        return Source(*struct.unpack('>HH', source[:4]), source[4:])
    raise ValueError('unsupported provenance recipe')


class ProvenanceStore(AuthenticatedStore):
    """Trusted fixture; provenance is mandatory through this API."""

    def __init__(self, path):
        super().__init__(path)
        try:
            with self._transaction():
                self.db.execute('CREATE TABLE IF NOT EXISTS provenance (job TEXT PRIMARY KEY NOT NULL, recipe TEXT NOT NULL, source BLOB NOT NULL CHECK(length(source) BETWEEN 1 AND 4096))')
        except BaseException:
            self.close()
            raise

    def complete_worker(self, *args, **kwargs):
        raise RuntimeError('typed media provenance required')

    def complete_media(self, plan, receipt, signature, payload, *, key_for_worker, sample_tick):
        recipe, source, job, expected = describe(plan)
        if type(receipt) is not Receipt or receipt.job != job or type(payload) is not bytes or payload != expected:
            raise ValueError('plan or independent media oracle mismatch')
        receipt.canonical()
        assignment = (pack(receipt.epoch), receipt.worker)
        record = (job, recipe, source)

        def authorize():
            if self.db.execute('SELECT epoch,worker FROM worker_assignment WHERE job=?', (job,)).fetchone() != assignment:
                raise ValueError('unauthorized worker assignment')

        authorize()
        if not verify(receipt, signature, assignment=(receipt.worker, job, receipt.epoch),
                      key=key_for_worker(receipt.worker), payload=payload):
            raise ValueError('receipt authentication failed')

        def readback():
            if self.db.execute('SELECT * FROM provenance WHERE job=?', (job,)).fetchone() != record:
                raise RuntimeError('provenance readback mismatch')

        def persist(replay):
            bind(self.db, receipt, signature, payload, replay)
            if not replay:
                if self.db.execute('INSERT INTO provenance VALUES (?,?,?)', record).rowcount != 1:
                    raise RuntimeError('provenance insertion failed')
                bind(self.db, receipt, signature, payload, True)
            readback()
            authorize()

        evidence = Evidence(job, receipt.epoch, receipt.digest, receipt.size)
        return self._complete(evidence, lambda _: True, sample_tick, authorize,
                              persist)


@dataclass(frozen=True)
class Audit:
    count: int
    digest: str


def audit(path, key_for_worker):
    """Read-only snapshot; reject incomplete or inconsistent terminal history.

    Compare the returned digest to a separately trusted checkpoint to detect
    complete record deletion or rollback. A valid digest is not a signature.
    """
    return _scan(path, key_for_worker)


def _scan(path, key_for_worker, *, collect=None, max_records=None):
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, isolation_level=None)
    try:
        db.execute('BEGIN')
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise RuntimeError('database integrity failure')
        for table in ('provenance', 'artifact_custody'):
            if db.execute('SELECT job FROM completion EXCEPT SELECT job FROM '+table).fetchone() or db.execute('SELECT job FROM '+table+' EXCEPT SELECT job FROM completion').fetchone():
                raise RuntimeError('incomplete provenance history')
        if (db.execute("SELECT 1 FROM provenance WHERE typeof(source)!='blob' OR length(source) NOT BETWEEN 1 AND 4096 LIMIT 1").fetchone() or
                db.execute("SELECT 1 FROM artifact_custody WHERE typeof(canonical)!='blob' OR typeof(signature)!='blob' OR typeof(payload)!='blob' OR length(canonical) NOT BETWEEN 1 AND 512 OR length(signature)!=32 OR length(payload) NOT BETWEEN 1 AND 4140 LIMIT 1").fetchone()):
            raise ValueError('provenance bounds exceeded')
        if max_records is not None and db.execute('SELECT count(*) FROM completion').fetchone()[0] > max_records:
            raise ValueError('snapshot record limit exceeded')
        h = hashlib.sha256(b'MC-PROVENANCE-AUDIT-V1\x00')
        count = 0
        rows = db.execute('SELECT p.*, k.canonical,k.signature,k.payload,c.epoch,c.sha256,c.size,c.publication,a.epoch,a.worker,l.epoch,l.state FROM provenance p JOIN artifact_custody k ON p.job=k.job JOIN completion c ON p.job=c.job LEFT JOIN worker_assignment a ON p.job=a.job LEFT JOIN lease l ON p.job=l.job ORDER BY p.job')
        for job, recipe, source, canonical, sig, artifact, epoch, sha, size, publication, a_epoch, worker, l_epoch, state in rows:
            if epoch != a_epoch or epoch != l_epoch or state != 'expired' or publication != 'HOLD':
                raise RuntimeError('terminal binding mismatch')
            _, _, expected_job, expected = describe(reconstruct(recipe, source))
            receipt = Receipt(worker, job, unpack(epoch), sha, size)
            if (job != expected_job or artifact != expected or receipt.canonical() != canonical or
                    not verify(receipt, sig, assignment=(worker, job, receipt.epoch), key=key_for_worker(worker), payload=artifact)):
                raise ValueError('provenance verification failed')
            fields = (job.encode(), recipe.encode(), source, canonical, sig, artifact, epoch, publication.encode())
            if collect is not None:
                collect(fields)
            for field in fields:
                h.update(struct.pack('>Q', len(field)))
                h.update(field)
            count += 1
        return Audit(count, h.hexdigest())
    finally:
        db.close()
