"""Explicit offline cross-application check using pinned adapter source."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile

from review_reconciliation import reconcile
from video_archive_reference import export_archive
from video_preview_reference import PreviewStore, canonical, digest, preview_job
from worker_receipt import Receipt, tag


def check(producer, consumer):
    for path, pin in ((producer/'auto_ingest/media_preview.py', '74abae28a26777c63ce78427a0f796aa9c522982'),
                      (consumer/'media_preview_consumer.py', '560678a2ad2412ac78ccb17a682f822a305b1a2b'),
                      (consumer/'media_review_queue.py', '0db1681efa743cc6deb31e23ece55974194de61a')):
        data = path.read_bytes()
        if hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest() != pin:
            raise ValueError('unexpected adapter blob')
    sys.path[:0] = [str(consumer), str(producer)]
    from auto_ingest.media_preview import build_preview, run
    from media_preview_consumer import review
    from media_review_queue import Candidate, build_queue

    key = bytes(range(32))
    policy = dict(key_for_worker=lambda _: key, review=review)
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for name, filters in (('a', []), ('b', ['-vf', 'hflip'])):
            run('ffmpeg', ['-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=320x240:rate=10',
                           *filters,'-frames:v','20','-c:v','libx264','-crf','0','-pix_fmt','yuv420p',
                           '-threads','1',str(root/(name+'.mp4'))])
        run('ffmpeg', ['-nostdin','-v','error','-i',str(root/'a.mp4'),'-c','copy',
                       '-metadata','comment=alternate container',str(root/'alias.mp4')])
        sources = tuple((root/(name+'.mp4')).read_bytes() for name in ('a','b','alias'))
        pins = tuple(map(digest, sources))
        if len(set(pins)) != 3:
            raise RuntimeError('expected three distinct sources')
        candidates = []
        path = root/'history.sqlite'
        store = PreviewStore.create(path, 100)
        try:
            for source, pin in zip(sources, pins, strict=True):
                manifest, artifact = build_preview(source)
                candidates.append(Candidate(source, manifest, artifact, pin))
                r = Receipt('worker-a', preview_job(pin), 0, digest(manifest), len(manifest))
                store.claim_worker(0, r.job, 120, r.worker)
                if store.complete_preview(source, manifest, artifact, r, tag(r, key),
                        expected_source=pin, sample_tick=lambda: 110, **policy) != 'COMMITTED':
                    raise RuntimeError('expected fresh completion')
        finally:
            store.close()
        history = export_archive(path, expected_sources=pins, **policy)
        path.unlink()
        queue = build_queue(tuple(candidates)+(candidates[0],))
        q = json.loads(queue)
        if (q['inputs'], q['unique_decoded'], q['duplicates'], q['publication']) != (4,2,2,'HOLD'):
            raise RuntimeError('unexpected real queue census')
        params = dict(expected_history_sha256=digest(history), expected_queue_sha256=digest(queue),
                      expected_occurrences=pins+(pins[0],), **policy)
        if reconcile(history, queue, **params) != queue:
            raise RuntimeError('queue mismatch')
        q['entries'][0]['publication'] = 'OPEN'
        bad = canonical(q)
        try:
            reconcile(history, bad, **(params | {'expected_queue_sha256': digest(bad)}))
        except ValueError as exc:
            if 'lineage' not in str(exc):
                raise
        else:
            raise RuntimeError('rehashed OPEN queue accepted')
        print(f'4 occurrences, 3 distinct sources, 2 decoded candidates; archive {len(history)} bytes SHA-256 {digest(history)}')
        print(f'queue {len(queue)} bytes SHA-256 {digest(queue)}; exact reconciliation and rehashed OPEN rejection; HOLD')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('usage: check_review_reconciliation.py PRODUCER_ROOT CONSUMER_ROOT')
    check(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
