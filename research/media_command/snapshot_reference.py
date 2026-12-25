"""MC-010H: bounded terminal-history archive, not a coordinator restore."""
from dataclasses import dataclass
import hashlib
import hmac
import re
import struct

from provenance_reference import _scan, describe, reconstruct
from worker_receipt import Receipt, verify

MAGIC = b'MC-PROVENANCE-AUDIT-V1\x00'
RECEIPT_MAGIC = b'MC-WORKER-RECEIPT\x00\x01'
MAX_RECORDS = 32
MAX_BYTES = 512 * 1024
LIMITS = ((64, 64), (1, 32), (1, 4096), (1, 512), (32, 32),
          (1, 4140), (8, 8), (4, 4))


@dataclass(frozen=True)
class ArchivedJob:
    recipe: str
    source: bytes
    receipt: Receipt
    signature: bytes
    artifact: bytes
    publication: str = 'HOLD'


def _check_digest(data, expected_digest):
    if type(expected_digest) is not str or not re.fullmatch('[0-9a-f]{64}', expected_digest):
        raise ValueError('trusted expected digest required')
    if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), expected_digest):
        raise ValueError('snapshot digest mismatch')


def export_snapshot(path, *, expected_digest, key_for_worker):
    """Export exactly the externally pinned, consistently audited terminal history."""
    out = bytearray(MAGIC)

    def collect(fields):
        for field, (low, high) in zip(fields, LIMITS, strict=True):
            if type(field) is not bytes or not low <= len(field) <= high:
                raise ValueError('snapshot field bounds exceeded')
            if len(out) + 8 + len(field) > MAX_BYTES:
                raise ValueError('snapshot byte limit exceeded')
            out.extend(struct.pack('>Q', len(field)))
            out.extend(field)

    scanned = _scan(path, key_for_worker, collect=collect, max_records=MAX_RECORDS)
    data = bytes(out)
    _check_digest(data, expected_digest)
    if scanned.digest != expected_digest:
        raise RuntimeError('audit serialization mismatch')
    return data


def restore_snapshot(data, *, expected_digest, key_for_worker):
    """Verify before returning immutable records; no writes, leases or dispatch."""
    if type(data) is not bytes or not len(MAGIC) <= len(data) <= MAX_BYTES:
        raise ValueError('snapshot byte bounds exceeded')
    _check_digest(data, expected_digest)
    if not data.startswith(MAGIC):
        raise ValueError('unsupported snapshot format')
    offset = len(MAGIC)
    previous = b''
    records = []
    while offset < len(data):
        if len(records) == MAX_RECORDS:
            raise ValueError('snapshot record limit exceeded')
        fields = []
        for low, high in LIMITS:
            if len(data) - offset < 8:
                raise ValueError('truncated snapshot field')
            n = struct.unpack_from('>Q', data, offset)[0]
            offset += 8
            if not low <= n <= high or n > len(data) - offset:
                raise ValueError('invalid snapshot field length')
            fields.append(data[offset:offset+n])
            offset += n
        job, recipe, source, canonical, sig, artifact, epoch, publication = fields
        if job <= previous or publication != b'HOLD':
            raise ValueError('snapshot order or publication mismatch')
        previous = job
        if not canonical.startswith(RECEIPT_MAGIC) or len(canonical) <= len(RECEIPT_MAGIC):
            raise ValueError('invalid canonical receipt')
        start = len(RECEIPT_MAGIC) + 1
        worker_size = canonical[start-1]
        if not 1 <= worker_size <= 128 or start + worker_size > len(canonical):
            raise ValueError('invalid canonical worker')
        worker = canonical[start:start+worker_size].decode('ascii')
        job_text, recipe_text = job.decode('ascii'), recipe.decode('ascii')
        receipt = Receipt(worker, job_text, int.from_bytes(epoch, 'big'),
                          hashlib.sha256(artifact).hexdigest(), len(artifact))
        _, _, expected_job, expected = describe(reconstruct(recipe_text, source))
        if (job_text != expected_job or artifact != expected or canonical != receipt.canonical() or
                not verify(receipt, sig, assignment=(worker, job_text, receipt.epoch),
                           key=key_for_worker(worker), payload=artifact)):
            raise ValueError('snapshot provenance verification failed')
        records.append(ArchivedJob(recipe_text, source, receipt, sig, artifact))
    return tuple(records)
