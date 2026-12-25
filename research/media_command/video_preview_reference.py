"""MC-011B: authenticated terminal custody for synthetic portrait previews.

Separate fixture store; the worker receipt signs a compact manifest, not MP4
bytes. The reviewed pixel oracle is trusted coordinator policy, not worker input.
"""
from dataclasses import dataclass
import hashlib
import hmac
import json
import re

from authenticated_completion import AuthenticatedStore
from completion_reference import Evidence
from custody_reference import bind
from restart_reference import pack, unpack
from worker_receipt import Receipt, verify

MAX_MEDIA = 2 * 1024 * 1024
MAX_MANIFEST = 4096
MAX_JOBS = 8
RECIPE = 'portrait-center-yuv420p-lossless-v1'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def check_digest(value):
    if type(value) is not str or not re.fullmatch('[0-9a-f]{64}', value):
        raise ValueError('invalid digest')
    return value


def preview_job(source_sha256):
    return digest(b'MC-VIDEO-PREVIEW-V1\x00' + bytes.fromhex(check_digest(source_sha256)))


def canonical(record):
    return json.dumps(record, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def check_manifest(source, manifest, artifact, expected_source):
    for media in (source, artifact):
        if type(media) is not bytes or not 1 <= len(media) <= MAX_MEDIA:
            raise ValueError('video byte bounds exceeded')
    if type(manifest) is not bytes or not 1 <= len(manifest) <= MAX_MANIFEST:
        raise ValueError('manifest bounds exceeded')
    if not hmac.compare_digest(digest(source), check_digest(expected_source)):
        raise ValueError('source pin mismatch')
    plan = {'schema': 1, 'recipe': RECIPE, 'source': {'sha256': digest(source), 'bytes': len(source)},
            'output': {'sha256': digest(artifact), 'bytes': len(artifact)}, 'width': 108,
            'height': 192, 'fps': 10, 'frames': 20, 'publication': 'HOLD',
            'privacy': 'PENDING', 'rights': 'UNVERIFIED'}
    if manifest != canonical({'plan': plan, 'handoff_id': digest(canonical(plan))}):
        raise ValueError('canonical preview manifest mismatch')


def reviewed_digest(source, manifest, artifact, review):
    result = review(source, manifest, artifact)
    if type(result) is not dict or type(result.get('frames')) is not int:
        raise ValueError('invalid review result')
    decoded = check_digest(result.get('decoded_sha256'))
    expected = {'manifest_sha256': digest(manifest), 'artifact_sha256': digest(artifact),
                'decoded_sha256': decoded, 'frames': 20, 'publication': 'HOLD'}
    if result != expected:
        raise ValueError('review binding mismatch')
    return decoded


@dataclass(frozen=True)
class Preview:
    receipt: Receipt
    signature: bytes
    manifest: bytes
    source: bytes
    artifact: bytes
    decoded_sha256: str


class PreviewStore(AuthenticatedStore):
    """Trusted local API; not compatible with the WAV/PGM provenance archive."""

    def __init__(self, path):
        super().__init__(path)
        try:
            with self._transaction():
                self.db.execute('CREATE TABLE IF NOT EXISTS video_preview (job TEXT PRIMARY KEY NOT NULL, source BLOB NOT NULL CHECK(length(source) BETWEEN 1 AND 2097152), artifact BLOB NOT NULL CHECK(length(artifact) BETWEEN 1 AND 2097152), decoded TEXT NOT NULL CHECK(length(decoded)=64))')
        except BaseException:
            self.close()
            raise

    def complete_worker(self, *args, **kwargs):
        raise RuntimeError('typed preview admission required')

    def complete_preview(self, source, manifest, artifact, receipt, signature, *,
                         expected_source, key_for_worker, review, sample_tick):
        check_manifest(source, manifest, artifact, expected_source)
        job = preview_job(expected_source)
        if type(receipt) is not Receipt or receipt.job != job:
            raise ValueError('preview job binding mismatch')
        receipt.canonical()
        assignment = (pack(receipt.epoch), receipt.worker)

        def authorize():
            if self.db.execute('SELECT epoch,worker FROM worker_assignment WHERE job=?', (job,)).fetchone() != assignment:
                raise ValueError('unauthorized preview worker')

        authorize()
        if not verify(receipt, signature, assignment=(receipt.worker, job, receipt.epoch),
                      key=key_for_worker(receipt.worker), payload=manifest):
            raise ValueError('preview receipt authentication failed')
        # Also verify historical replays. No write lock during the pixel oracle.
        decoded = reviewed_digest(source, manifest, artifact, review)
        record = (source, artifact, decoded)

        def preserve(replay):
            bind(self.db, receipt, signature, manifest, replay)
            if not replay:
                if self.db.execute('SELECT count(*) FROM video_preview').fetchone()[0] >= MAX_JOBS:
                    raise ValueError('preview job budget exceeded')
                if self.db.execute('INSERT INTO video_preview VALUES (?,?,?,?)', (job, *record)).rowcount != 1:
                    raise RuntimeError('preview insertion failed')
                bind(self.db, receipt, signature, manifest, True)
            if self.db.execute('SELECT source,artifact,decoded FROM video_preview WHERE job=?', (job,)).fetchone() != record:
                raise RuntimeError('preview custody readback mismatch')
            authorize()

        return self._complete(Evidence(job, receipt.epoch, receipt.digest, receipt.size),
                              lambda _: True, sample_tick, authorize, preserve)

    def audit_preview(self, expected_source, *, key_for_worker, review):
        """Authenticate a consistent terminal snapshot, then recheck pixels."""
        job = preview_job(expected_source)
        with self._transaction():
            row = self.db.execute('SELECT epoch,sha256,size,publication FROM completion WHERE job=?', (job,)).fetchone()
            assignment = self.db.execute('SELECT epoch,worker FROM worker_assignment WHERE job=?', (job,)).fetchone()
            lease = self.db.execute('SELECT epoch,state FROM lease WHERE job=?', (job,)).fetchone()
            lengths = self.db.execute('SELECT length(canonical),length(signature),length(payload) FROM artifact_custody WHERE job=?', (job,)).fetchone()
            media = self.db.execute('SELECT length(source),length(artifact),length(decoded) FROM video_preview WHERE job=?', (job,)).fetchone()
            if (row is None or assignment is None or lengths is None or media is None or
                    row[3] != 'HOLD' or assignment[0] != row[0] or lease != (row[0], 'expired')):
                raise RuntimeError('incomplete preview custody')
            if (not 1 <= lengths[0] <= 512 or lengths[1] != 32 or not 1 <= lengths[2] <= MAX_MANIFEST or
                    not 1 <= media[0] <= MAX_MEDIA or not 1 <= media[1] <= MAX_MEDIA or media[2] != 64):
                raise ValueError('stored preview bounds exceeded')
            canonical_receipt, signature, manifest = self.db.execute('SELECT canonical,signature,payload FROM artifact_custody WHERE job=?', (job,)).fetchone()
            source, artifact, decoded = self.db.execute('SELECT source,artifact,decoded FROM video_preview WHERE job=?', (job,)).fetchone()
            receipt = Receipt(assignment[1], job, unpack(row[0]), row[1], row[2])
            if canonical_receipt != receipt.canonical():
                raise ValueError('canonical preview receipt mismatch')
        check_manifest(source, manifest, artifact, expected_source)
        if not verify(receipt, signature, assignment=(receipt.worker, job, receipt.epoch),
                      key=key_for_worker(receipt.worker), payload=manifest):
            raise ValueError('preview receipt authentication failed')
        if decoded != reviewed_digest(source, manifest, artifact, review):
            raise ValueError('stored pixel digest mismatch')
        return Preview(receipt, signature, manifest, source, artifact, decoded)
