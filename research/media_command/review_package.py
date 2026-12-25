"""MC-011D.1: one fail-closed verification boundary for queue and batch catalog."""
from collections import Counter
from dataclasses import dataclass
import hmac

from review_reconciliation import MAX_OCCURRENCES, MAX_QUEUE, reconcile as reconcile_queue
from video_catalog_reference import MAX_CATALOG, reconcile as reconcile_catalog
from video_preview_reference import canonical, check_digest, digest


@dataclass(frozen=True)
class VerifiedPackage:
    manifest: bytes
    thumbnails: tuple[tuple[str, bytes], ...]


def verify_package(history, queue, catalog, *, expected_history_sha256, expected_queue_sha256,
                   expected_catalog_sha256, expected_occurrences, key_for_worker, review, decode_frames):
    """Return HOLD evidence only after both independent views agree with custody.

    Caller supplies trusted pins and occurrence multiset; no external witness
    authentication or persistent occurrence IDs. Both existing validators run;
    history review is intentionally repeated, not cached across trust boundaries.
    """
    for data, pin, limit in ((queue, expected_queue_sha256, MAX_QUEUE),
                             (catalog, expected_catalog_sha256, MAX_CATALOG)):
        if type(data) is not bytes or not 1 <= len(data) <= limit:
            raise ValueError('package view bounds')
        if not hmac.compare_digest(digest(data), check_digest(pin)):
            raise ValueError('package view pin mismatch')
    if type(expected_occurrences) is not tuple or not 1 <= len(expected_occurrences) <= MAX_OCCURRENCES:
        raise ValueError('package occurrence census bounds')
    counts = Counter(check_digest(pin) for pin in expected_occurrences)
    reconcile_queue(history, queue, expected_history_sha256=expected_history_sha256,
                    expected_queue_sha256=expected_queue_sha256, expected_occurrences=expected_occurrences,
                    key_for_worker=key_for_worker, review=review)
    result = reconcile_catalog(history, catalog, expected_archive_sha256=expected_history_sha256,
                               expected_catalog_sha256=expected_catalog_sha256, expected_sources=tuple(sorted(counts)),
                               key_for_worker=key_for_worker, review=review, decode_frames=decode_frames)
    manifest = canonical(dict(schema='mc-review-package-v1', history_sha256=expected_history_sha256,
                              queue_sha256=expected_queue_sha256, catalog_sha256=expected_catalog_sha256,
                              occurrences=[dict(source_sha256=pin,count=count) for pin,count in sorted(counts.items())],
                              unique_sources=result.source_count, unique_candidates=result.candidate_count,
                              thumbnails=[dict(source_sha256=pin,sha256=digest(thumb)) for pin,thumb in result.thumbnails],
                              publication='HOLD', privacy='PENDING', rights='UNVERIFIED'))
    return VerifiedPackage(manifest,result.thumbnails)
