"""Explicit offline unified queue, catalog and thumbnail qualification."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile

from review_package import verify_package
from video_archive_reference import export_archive
from video_preview_reference import PreviewStore, canonical, digest, preview_job
from worker_receipt import Receipt, tag


def check(producer, consumer):
    for path, pin in ((producer/'auto_ingest/media_preview.py', '74abae28a26777c63ce78427a0f796aa9c522982'),
                      (consumer/'media_preview_consumer.py', '560678a2ad2412ac78ccb17a682f822a305b1a2b'),
                      (consumer/'media_preview_batch.py', '0cde59e467c5b2a24ba3ff50e5dbedbb6769f1ba'),
                      (consumer/'media_review_queue.py', '0db1681efa743cc6deb31e23ece55974194de61a')):
        data = path.read_bytes()
        if hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest() != pin:
            raise ValueError('unexpected adapter blob')
    sys.path[:0] = [str(consumer), str(producer)]
    from auto_ingest.media_preview import run, frames, PREVIEW
    from media_preview_consumer import review
    from media_preview_batch import create, run_batch, audit, connect, read_rows

    from media_review_queue import Candidate, build_queue

    def decode_frames(artifact):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)/'artifact.mp4'
            p.write_bytes(artifact)
            raw = frames(p, PREVIEW)
        return raw

    key = bytes(range(32))
    policy = dict(key_for_worker=lambda _: key, review=review)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name, filters in (('a', []), ('b', ['-vf','hflip'])):
            run('ffmpeg', ['-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=320x240:rate=10',
                           *filters,'-frames:v','20','-c:v','libx264','-crf','0','-pix_fmt','yuv420p',
                           '-threads','1',str(root/(name+'.mp4'))])
        run('ffmpeg', ['-nostdin','-v','error','-i',str(root/'a.mp4'),'-c','copy',
                       '-metadata','comment=alternate container',str(root/'alias.mp4')])
        sources = tuple((root/(name+'.mp4')).read_bytes() for name in ('a','b','alias'))
        pins = tuple(sorted(map(digest, sources)))
        if len(set(pins)) != 3:
            raise RuntimeError('expected distinct source bytes')
        batch = root/'batch.sqlite'
        create(batch)
        result = run_batch(batch, sources+(sources[0],))
        if (result.state,result.input_count,result.unique_sources,result.unique_candidates) != ('COMMITTED',4,3,2):
            raise RuntimeError('unexpected batch census')
        if audit(batch,result.batch_id,expected_catalog_sha256=result.catalog_sha256).catalog != result.catalog:
            raise RuntimeError('batch audit mismatch')
        db = connect(batch,'ro')
        try:
            rows = read_rows(db,result.batch_id)
        finally:
            db.close()
        history_path = root/'history.sqlite'
        store = PreviewStore.create(history_path,100)
        try:
            for pin, source, manifest, artifact, _, _ in rows:
                r = Receipt('worker-a',preview_job(pin),0,digest(manifest),len(manifest))
                store.claim_worker(0,r.job,120,r.worker)
                if store.complete_preview(source,manifest,artifact,r,tag(r,key),expected_source=pin,
                        sample_tick=lambda:110, **policy) != 'COMMITTED':
                    raise RuntimeError('expected fresh completion')
        finally:
            store.close()
        history = export_archive(history_path,expected_sources=pins,**policy)
        expected_thumbs = tuple((r[0],r[-1]) for r in rows)
        history_path.unlink()
        batch.unlink()
        by_pin = {r[0]: Candidate(r[1],r[2],r[3],r[0]) for r in rows}
        occurrences = tuple(map(digest,sources+(sources[0],)))
        queue = build_queue(tuple(by_pin[pin] for pin in occurrences))
        params = dict(expected_history_sha256=digest(history),expected_catalog_sha256=result.catalog_sha256,
                      expected_queue_sha256=digest(queue),expected_occurrences=occurrences,
                      decode_frames=decode_frames,**policy)
        recovered = verify_package(history,queue,result.catalog,**params)
        m = json.loads(recovered.manifest)
        if recovered.thumbnails != expected_thumbs or (m['unique_sources'],m['unique_candidates'],m['publication']) != (3,2,'HOLD'):
            raise RuntimeError('package recovery mismatch')
        if sum(row['count'] for row in m['occurrences']) != 4:
            raise RuntimeError('occurrence census mismatch')
        altered = json.loads(queue)
        altered['entries'][0]['lineage'][0]['occurrences'] += 1
        bad = canonical(altered)
        try:
            verify_package(history,bad,result.catalog,**(params | {'expected_queue_sha256':digest(bad)}))
        except ValueError as exc:
            if 'lineage' not in str(exc):
                raise
        else:
            raise RuntimeError('rehashed occurrence substitution accepted')
        print(f'4 input occurrences, 3 source rows, 2 candidates; history {len(history)} bytes SHA-256 {digest(history)}')
        print(f'queue SHA-256 {digest(queue)}; catalog SHA-256 {result.catalog_sha256}')
        print(f'package {len(recovered.manifest)} bytes SHA-256 {digest(recovered.manifest)}; 3/3 exact PGM thumbnails')
        print('Both temporary databases deleted before recovery; rehashed occurrence substitution rejected; HOLD')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('usage: check_review_package.py PRODUCER_ROOT CONSUMER_ROOT')
    check(Path(sys.argv[1]).resolve(),Path(sys.argv[2]).resolve())
