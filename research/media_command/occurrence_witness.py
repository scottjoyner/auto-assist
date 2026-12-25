"""MC-011E: scoped authenticated occurrence witness for offline review packages."""
from dataclasses import dataclass
import hmac

from review_package import verify_package
from review_reconciliation import MAX_OCCURRENCES
from video_preview_reference import canonical, check_digest, digest
from worker_receipt import identity

DOMAIN = b'MC-OCCURRENCE-WITNESS-V1\x00'


@dataclass(frozen=True)
class Witness:
    issuer: str
    context: str
    history_sha256: str
    queue_sha256: str
    catalog_sha256: str
    occurrences: tuple[tuple[str, str], ...]

    def canonical(self):
        identity(self.issuer)
        identity(self.context)
        for pin in (self.history_sha256, self.queue_sha256, self.catalog_sha256):
            check_digest(pin)
        if type(self.occurrences) is not tuple or not 1 <= len(self.occurrences) <= MAX_OCCURRENCES:
            raise ValueError('witness occurrence bounds')
        seen = set()
        for entry in self.occurrences:
            if type(entry) is not tuple or len(entry) != 2:
                raise ValueError('typed occurrence pair required')
            occurrence, source = entry
            identity(occurrence)
            check_digest(source)
            if occurrence in seen:
                raise ValueError('duplicate occurrence identity')
            seen.add(occurrence)
        return canonical(dict(schema='mc-occurrence-witness-v1', issuer=self.issuer,
                              context=self.context, history_sha256=self.history_sha256,
                              queue_sha256=self.queue_sha256, catalog_sha256=self.catalog_sha256,
                              occurrences=[dict(id=i, source_sha256=s) for i,s in sorted(self.occurrences)],
                              publication='HOLD'))


def sign(witness, key):
    """Synthetic symmetric authentication; issuer key must be separate from worker keys."""
    if type(witness) is not Witness or type(key) is not bytes or len(key) != 32:
        raise ValueError('invalid witness or fixture key')
    return hmac.digest(key, DOMAIN + witness.canonical(), 'sha256')


@dataclass(frozen=True)
class WitnessedPackage:
    manifest: bytes
    package_manifest: bytes
    thumbnails: tuple[tuple[str, bytes], ...]


def verify_witnessed_package(history, queue, catalog, witness, signature, *,
                             expected_issuer, expected_context, expected_witness_sha256,
                             key_for_issuer, key_for_worker, review, decode_frames):
    """Check trusted issuer/context and independently retained body pin before media work.

    The issuer asserts occurrence IDs; no identity enrollment or external ledger.
    The caller must retain the trusted current pin; HMAC alone cannot stop rollback.
    No approval or publication transition is possible.
    """
    if type(witness) is not Witness:
        raise ValueError('typed witness required')
    identity(expected_issuer)
    identity(expected_context)
    if (witness.issuer, witness.context) != (expected_issuer, expected_context):
        raise ValueError('witness scope mismatch')
    body = witness.canonical()
    pin = digest(body)
    if not hmac.compare_digest(pin, check_digest(expected_witness_sha256)):
        raise ValueError('witness pin mismatch')
    if type(signature) is not bytes or len(signature) != 32 or not hmac.compare_digest(
            signature, sign(witness, key_for_issuer(expected_issuer))):
        raise ValueError('witness authentication failed')
    result = verify_package(history, queue, catalog,
                            expected_history_sha256=witness.history_sha256,
                            expected_queue_sha256=witness.queue_sha256,
                            expected_catalog_sha256=witness.catalog_sha256,
                            expected_occurrences=tuple(s for _,s in witness.occurrences),
                            key_for_worker=key_for_worker, review=review, decode_frames=decode_frames)
    manifest = canonical(dict(schema='mc-witnessed-package-v1', issuer=witness.issuer,
                              context=witness.context, witness_sha256=pin,
                              signature_sha256=digest(signature), package_sha256=digest(result.manifest),
                              publication='HOLD', privacy='PENDING', rights='UNVERIFIED'))
    return WitnessedPackage(manifest, result.manifest, result.thumbnails)
