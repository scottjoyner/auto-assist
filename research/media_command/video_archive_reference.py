"""MC-011B.2: portable, bounded terminal video history; no live restore."""
import hmac
import sqlite3
import struct

from video_preview_reference import (MAX_JOBS, MAX_MANIFEST, MAX_MEDIA, Preview,
                                     check_digest, check_manifest, digest,
                                     preview_job, reviewed_digest)
from worker_receipt import Receipt, verify

MAGIC = b'MC-VIDEO-HISTORY-V1\0'
LIMITS = ((64, 64), (1, 128), (8, 8), (1, 512), (32, 32),
          (1, MAX_MANIFEST), (1, MAX_MEDIA), (1, MAX_MEDIA), (64, 64), (4, 4))
MAX_ARCHIVE = len(MAGIC) + 1 + MAX_JOBS * sum(4 + hi for _, hi in LIMITS)
TABLES = ('artifact_custody', 'video_preview', 'worker_assignment', 'lease')


def _frame(fields):
    out = bytearray()
    for field, (lo, hi) in zip(fields, LIMITS, strict=True):
        if type(field) is not bytes or not lo <= len(field) <= hi:
            raise ValueError('archive field bounds exceeded')
        out.extend(struct.pack('>I', len(field)))
        out.extend(field)
    return out


def restore_archive(data, *, expected_digest, key_for_worker, review, expected_sources=None):
    """Return immutable history only; no database, encoder or lease changes.

    expected_sources is an optional independent tuple of source SHA-256 pins.
    None preserves the original digest-only contract; () witnesses empty history.
    A census from the archive itself is not independent evidence.
    """
    if type(data) is not bytes or not len(MAGIC)+1 <= len(data) <= MAX_ARCHIVE:
        raise ValueError('archive byte bounds exceeded')
    if not hmac.compare_digest(digest(data), check_digest(expected_digest)):
        raise ValueError('archive digest mismatch')
    if not data.startswith(MAGIC):
        raise ValueError('archive version mismatch')
    count = data[len(MAGIC)]
    if count > MAX_JOBS:
        raise ValueError('archive job budget exceeded')
    remaining = None
    if expected_sources is not None:
        if type(expected_sources) is not tuple or len(expected_sources) > MAX_JOBS:
            raise ValueError('source census bounds exceeded')
        remaining = {check_digest(pin) for pin in expected_sources}
        if len(remaining) != len(expected_sources) or count != len(remaining):
            raise ValueError('source census count or duplicate mismatch')
    offset = len(MAGIC)+1
    previous = b''
    records = []
    for _ in range(count):
        fields = []
        for lo, hi in LIMITS:
            if len(data)-offset < 4:
                raise ValueError('truncated archive field')
            n = struct.unpack_from('>I', data, offset)[0]
            offset += 4
            if not lo <= n <= hi or n > len(data)-offset:
                raise ValueError('archive field bounds exceeded')
            fields.append(data[offset:offset+n])
            offset += n
        job, worker, epoch, canonical, sig, manifest, source, artifact, pixels, hold = fields
        if job <= previous or hold != b'HOLD':
            raise ValueError('archive order or publication mismatch')
        previous = job
        pin = digest(source)
        if remaining is not None:
            if pin not in remaining:
                raise ValueError('source census membership mismatch')
            remaining.remove(pin)
        check_manifest(source, manifest, artifact, pin)
        receipt = Receipt(worker.decode('ascii'), job.decode('ascii'), int.from_bytes(epoch, 'big'),
                          digest(manifest), len(manifest))
        if (receipt.job != preview_job(pin) or canonical != receipt.canonical() or
                not verify(receipt, sig, assignment=(receipt.worker, receipt.job, receipt.epoch),
                           key=key_for_worker(receipt.worker), payload=manifest)):
            raise ValueError('archive receipt verification failed')
        records.append(Preview(receipt, sig, manifest, source, artifact, check_digest(pixels.decode('ascii'))))
    if offset != len(data):
        raise ValueError('archive trailing bytes')
    if remaining:
        raise ValueError('source census incomplete')
    # Parse and authenticate every record before invoking the expensive oracle.
    for item in records:
        if item.decoded_sha256 != reviewed_digest(item.source, item.manifest, item.artifact, review):
            raise ValueError('archive pixel digest mismatch')
    return tuple(records)


def export_archive(path, *, key_for_worker, review, expected_digest=None, expected_sources=None):
    """Capture a consistent terminal census, then authenticate outside SQLite.

    First capture may create a candidate digest; retain it independently to
    detect deletion/rollback on later exports or imports. An independent source
    census can constrain even first capture. Trusted local DB only.
    """
    db = sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, isolation_level=None)
    try:
        db.execute('BEGIN')
        count = db.execute('SELECT count(*) FROM completion').fetchone()[0]
        if count > MAX_JOBS:
            raise ValueError('archive job budget exceeded')
        for table in TABLES:
            if (db.execute('SELECT count(*) FROM '+table).fetchone()[0] != count or
                    db.execute('SELECT job FROM '+table+' EXCEPT SELECT job FROM completion').fetchone() or
                    db.execute('SELECT job FROM completion EXCEPT SELECT job FROM '+table).fetchone()):
                raise ValueError('nonterminal or incomplete history')
        # Bound the fields before loading BLOBs into Python.
        if (db.execute("SELECT 1 FROM artifact_custody WHERE typeof(canonical)!='blob' OR typeof(signature)!='blob' OR typeof(payload)!='blob' OR length(canonical) NOT BETWEEN 1 AND 512 OR length(signature)!=32 OR length(payload) NOT BETWEEN 1 AND ? LIMIT 1", (MAX_MANIFEST,)).fetchone() or
                db.execute("SELECT 1 FROM video_preview WHERE typeof(source)!='blob' OR typeof(artifact)!='blob' OR typeof(decoded)!='text' OR length(source) NOT BETWEEN 1 AND ? OR length(artifact) NOT BETWEEN 1 AND ? OR length(decoded)!=64 LIMIT 1", (MAX_MEDIA, MAX_MEDIA)).fetchone() or
                db.execute("SELECT 1 FROM completion WHERE typeof(job)!='text' OR length(job)!=64 OR typeof(epoch)!='blob' OR length(epoch)!=8 OR typeof(sha256)!='text' OR length(sha256)!=64 OR typeof(size)!='integer' OR publication!='HOLD' LIMIT 1").fetchone() or
                db.execute("SELECT 1 FROM worker_assignment WHERE typeof(worker)!='text' OR length(worker) NOT BETWEEN 1 AND 128 OR typeof(epoch)!='blob' OR length(epoch)!=8 LIMIT 1").fetchone() or
                db.execute("SELECT 1 FROM lease WHERE typeof(epoch)!='blob' OR length(epoch)!=8 OR state!='expired' LIMIT 1").fetchone()):
            raise ValueError('stored archive field bounds exceeded')
        out = bytearray(MAGIC + bytes([count]))
        rows = db.execute('SELECT c.job,c.epoch,c.sha256,c.size,c.publication,a.worker,a.epoch,l.epoch,l.state,k.canonical,k.signature,k.payload,v.source,v.artifact,v.decoded FROM completion c JOIN worker_assignment a ON c.job=a.job JOIN lease l ON c.job=l.job JOIN artifact_custody k ON c.job=k.job JOIN video_preview v ON c.job=v.job ORDER BY c.job')
        for job, epoch, sha, size, hold, worker, ae, le, state, canonical, sig, manifest, source, artifact, pixels in rows:
            if ae != epoch or le != epoch or state != 'expired' or (sha, size) != (digest(manifest), len(manifest)):
                raise ValueError('terminal archive binding mismatch')
            out.extend(_frame((job.encode('ascii'), worker.encode('ascii'), epoch, canonical, sig,
                               manifest, source, artifact, pixels.encode('ascii'), hold.encode('ascii'))))
    finally:
        db.close()
    data = bytes(out)
    pin = digest(data) if expected_digest is None else expected_digest
    restore_archive(data, expected_digest=pin, key_for_worker=key_for_worker, review=review,
                    expected_sources=expected_sources)
    return data
