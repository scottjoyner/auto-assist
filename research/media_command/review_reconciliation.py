"""MC-011C.1: reconcile a pinned review queue with authenticated video history."""
from collections import Counter
import hmac

from video_archive_reference import restore_archive
from video_preview_reference import canonical, check_digest, digest

MAX_OCCURRENCES = 8  # Video Automation review queue v1
MAX_QUEUE = 32768


def reconcile(history, queue, *, expected_history_sha256, expected_queue_sha256,
              expected_occurrences, key_for_worker, review):
    """Verify both pins and independent source occurrence census, then exact lineage.

    All witnesses come from trusted caller policy, not either archive. One
    authenticated preview per distinct source; same pixels may have many sources.
    No publication, thumbnail qualification, or durable occurrence IDs here.
    """
    if type(queue) is not bytes or not 1 <= len(queue) <= MAX_QUEUE:
        raise ValueError('queue byte bounds')
    if not hmac.compare_digest(digest(queue), check_digest(expected_queue_sha256)):
        raise ValueError('queue pin mismatch')
    if type(expected_occurrences) is not tuple or not 1 <= len(expected_occurrences) <= MAX_OCCURRENCES:
        raise ValueError('occurrence census bounds')
    counts = Counter(check_digest(pin) for pin in expected_occurrences)
    records = restore_archive(history, expected_digest=expected_history_sha256,
                              expected_sources=tuple(sorted(counts)),
                              key_for_worker=key_for_worker, review=review)
    groups = {}
    for item in records:
        source = digest(item.source)
        groups.setdefault(item.decoded_sha256, []).append({
            'source_sha256': source, 'manifest_sha256': digest(item.manifest),
            'artifact_sha256': digest(item.artifact), 'occurrences': counts[source]})
    entries = []
    for pixels, group in sorted(groups.items()):
        lineage = sorted(group, key=lambda item: item['source_sha256'])
        entries.append({'decoded_sha256': pixels, 'representative': lineage[0],
                        'lineage': lineage, 'technical': 'FIXTURE_PASS',
                        'privacy': 'PENDING', 'rights': 'UNVERIFIED', 'publication': 'HOLD'})
    expected = canonical({'schema': 'mc-review-queue-v1', 'inputs': len(expected_occurrences),
                          'unique_decoded': len(entries), 'duplicates': len(expected_occurrences)-len(entries),
                          'publication': 'HOLD', 'entries': entries})
    if queue != expected:
        raise ValueError('queue lineage or occurrence mismatch')
    return expected
