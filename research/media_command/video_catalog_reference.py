"""MC-011D: reconcile a pinned review catalog with authenticated video history."""
from dataclasses import dataclass
import hmac

from video_archive_reference import restore_archive
from video_preview_reference import canonical, check_digest, digest, RECIPE, MAX_JOBS

MAX_CATALOG = 32768
WIDTH, HEIGHT, FRAMES = 108, 192, 20
FRAME_BYTES = WIDTH * HEIGHT * 3 // 2
VERSION = 'mc-preview-batch-v1'


@dataclass(frozen=True)
class Reconciled:
    archive_sha256: str
    catalog_sha256: str
    source_count: int
    candidate_count: int
    thumbnails: tuple[tuple[str, bytes], ...]
    publication: str = 'HOLD'


def reconcile(archive, catalog, *, expected_archive_sha256, expected_catalog_sha256,
              expected_sources, key_for_worker, review, decode_frames):
    """Verify both external pins, exact membership, aliases and thumbnail bytes.

    Trusted decoder and review policy; no writes or publication. A batch catalog
    describes unique sources, not occurrence counts; those need separate evidence.
    """
    if type(catalog) is not bytes or not 1 <= len(catalog) <= MAX_CATALOG:
        raise ValueError('catalog bounds exceeded')
    if not hmac.compare_digest(digest(catalog), check_digest(expected_catalog_sha256)):
        raise ValueError('catalog pin mismatch')
    if type(expected_sources) is not tuple or not 1 <= len(expected_sources) <= MAX_JOBS:
        raise ValueError('independent source census required')
    records = restore_archive(archive, expected_digest=expected_archive_sha256,
                              expected_sources=expected_sources, key_for_worker=key_for_worker, review=review)
    sources = []
    groups = {}
    thumbs = []
    for item in sorted(records, key=lambda r: digest(r.source)):
        pin = digest(item.source)
        raw = decode_frames(item.artifact)
        if (type(raw) is not bytes or len(raw) != FRAME_BYTES * FRAMES or
                digest(raw) != item.decoded_sha256):
            raise ValueError('thumbnail decoder pixel binding mismatch')
        start = (FRAMES // 2) * FRAME_BYTES
        thumb = f'P5\n{WIDTH} {HEIGHT}\n255\n'.encode('ascii') + raw[start:start+WIDTH*HEIGHT]
        thumbs.append((pin, thumb))
        reviewed = dict(manifest_sha256=digest(item.manifest), artifact_sha256=digest(item.artifact),
                        decoded_sha256=item.decoded_sha256, frames=FRAMES, publication='HOLD')
        entry = dict(source_sha256=pin, source_bytes=len(item.source),
                     manifest_sha256=reviewed['manifest_sha256'], artifact_sha256=reviewed['artifact_sha256'],
                     artifact_bytes=len(item.artifact), decoded_sha256=item.decoded_sha256,
                     review_sha256=digest(canonical(reviewed)), thumbnail_sha256=digest(thumb))
        sources.append(entry)
        groups.setdefault(item.decoded_sha256, []).append(entry)
    candidates = []
    for visual, members in sorted(groups.items()):
        rep = members[0]
        candidates.append(dict(candidate_id=visual, representative=rep['source_sha256'],
                               source_aliases=[m['source_sha256'] for m in members],
                               artifact_sha256=rep['artifact_sha256'], thumbnail_sha256=rep['thumbnail_sha256'],
                               publication='HOLD', privacy='PENDING', rights='UNVERIFIED'))
    batch_id = digest(canonical(dict(schema=VERSION, recipe=RECIPE,
                                    sources=[s['source_sha256'] for s in sources])))
    expected = canonical(dict(schema=VERSION, batch_id=batch_id, recipe=RECIPE,
                              sources=sources, candidates=candidates, publication='HOLD'))
    if catalog != expected:
        raise ValueError('catalog history reconciliation mismatch')
    return Reconciled(expected_archive_sha256, expected_catalog_sha256, len(sources),
                      len(candidates), tuple(thumbs))
