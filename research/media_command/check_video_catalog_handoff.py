"""Offline cross-repository batch/catalog fixture, using pinned adapter source."""
from pathlib import Path
import sqlite3
import sys
import tempfile

from check_video_preview_handoff import check_blob
from video_archive_reference import export_archive
from video_catalog_reference import reconcile
from video_preview_reference import PreviewStore, digest, preview_job
from worker_receipt import Receipt, tag


def check(producer_root, consumer_root):
    check_blob(producer_root/'auto_ingest/media_preview.py', '74abae28a26777c63ce78427a0f796aa9c522982')
    check_blob(consumer_root/'media_preview_consumer.py', '560678a2ad2412ac78ccb17a682f822a305b1a2b')
    check_blob(consumer_root/'media_preview_batch.py', '0cde59e467c5b2a24ba3ff50e5dbedbb6769f1ba')
    sys.path[:0] = [str(consumer_root), str(producer_root)]
    from auto_ingest.media_preview import run, frames, PREVIEW
    from media_preview_consumer import review
    from media_preview_batch import create, run_batch, read_rows, audit

    key = bytes(range(32))
    def resolve(_):
        return key

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        a, b, alias = (root/name for name in ('a.mp4', 'b.mp4', 'alias.mp4'))
        for path, filters in ((a, []), (b, ['-vf', 'hflip'])):
            run('ffmpeg', ['-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=320x240:rate=10',
                           *filters, '-frames:v', '20', '-c:v', 'libx264', '-crf', '0', '-pix_fmt', 'yuv420p',
                           '-threads', '1', str(path)])
        run('ffmpeg', ['-nostdin', '-v', 'error', '-i', str(a), '-map', '0:v:0', '-c', 'copy',
                       '-metadata', 'title=synthetic remux alias', str(alias)])
        sources = tuple(p.read_bytes() for p in (a, b, alias))
        pins = tuple(sorted(digest(s) for s in sources))
        if len(set(pins)) != 3:
            raise RuntimeError('expected distinct source pins')
        batch_db = root/'batch.sqlite'
        create(batch_db)
        batch = run_batch(batch_db, sources+(sources[0],))
        if (batch.input_count, batch.unique_sources, batch.unique_candidates) != (4, 3, 2):
            raise RuntimeError('unexpected batch deduplication')
        checked = audit(batch_db, batch.batch_id, expected_catalog_sha256=batch.catalog_sha256)
        if checked.catalog != batch.catalog:
            raise RuntimeError('batch audit mismatch')
        db = sqlite3.connect(batch_db.resolve().as_uri()+'?mode=ro', uri=True)
        try:
            rows = read_rows(db, batch.batch_id)
        finally:
            db.close()
        history_db = root/'history.sqlite'
        store = PreviewStore.create(history_db, 100)
        try:
            for pin, source, manifest, artifact, _, _ in rows:
                if pin not in pins:
                    raise RuntimeError('unexpected source')
                r = Receipt('worker-a', preview_job(pin), 0, digest(manifest), len(manifest))
                store.claim_worker(0, r.job, 120, r.worker)
                if store.complete_preview(source, manifest, artifact, r, tag(r, key), expected_source=pin,
                                          key_for_worker=resolve, review=review, sample_tick=lambda: 110) != 'COMMITTED':
                    raise RuntimeError('preview completion failed')
        finally:
            store.close()
        archive = export_archive(history_db, expected_sources=pins, key_for_worker=resolve, review=review)
        archive_pin = digest(archive)
        history_db.unlink()
        batch_db.unlink()
        def decode(artifact):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory)/'preview.mp4'
                path.write_bytes(artifact)
                return frames(path, PREVIEW)
        result = reconcile(archive, checked.catalog, expected_archive_sha256=archive_pin,
                           expected_catalog_sha256=batch.catalog_sha256, expected_sources=pins,
                           key_for_worker=resolve, review=review, decode_frames=decode)
        if (result.source_count, result.candidate_count, result.publication) != (3, 2, 'HOLD'):
            raise RuntimeError('reconciliation count mismatch')
        if dict(result.thumbnails) != {row[0]: row[5] for row in rows}:
            raise RuntimeError('reconstructed thumbnails differ')
        print(f'4 occurrences; 3/3 unique sources; 2/2 decoded candidates; 3/3 exact thumbnails; HOLD')
        print(f'archive_bytes={len(archive)} archive_sha256={archive_pin} catalog_sha256={batch.catalog_sha256}')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('usage: check_video_catalog_handoff.py PRODUCER_ROOT CONSUMER_ROOT')
    check(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
