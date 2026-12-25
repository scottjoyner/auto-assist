"""Explicit offline integration check with pinned producer and consumer source."""
import hashlib
from pathlib import Path
import sys
import tempfile

from video_preview_reference import PreviewStore, preview_job
from video_archive_reference import export_archive, restore_archive
from worker_receipt import Receipt, tag


def digest(data):
    return hashlib.sha256(data).hexdigest()


def check_blob(path, expected):
    data = path.read_bytes()
    observed = hashlib.sha1(b'blob '+str(len(data)).encode()+b'\0'+data).hexdigest()
    if observed != expected:
        raise RuntimeError('unexpected adapter source blob: '+str(path))


def check(producer_root, consumer_root):
    check_blob(producer_root / 'auto_ingest/media_preview.py', '74abae28a26777c63ce78427a0f796aa9c522982')
    check_blob(consumer_root / 'media_preview_consumer.py', '560678a2ad2412ac78ccb17a682f822a305b1a2b')
    sys.path[:0] = [str(consumer_root), str(producer_root)]
    from auto_ingest.media_preview import build_preview, manifest_for, run
    from media_preview_consumer import review

    key = bytes(range(32))
    def resolve(_):
        return key

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        db = root / 'preview.sqlite'
        store = PreviewStore.create(db, 100)
        jobs = []
        try:
            for index, flip in enumerate((False, True)):
                source_path = root / f'source-{index}.mp4'
                args = ['-nostdin', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=320x240:rate=10']
                if flip:
                    args += ['-vf', 'hflip']
                run('ffmpeg', args + ['-frames:v', '20', '-c:v', 'libx264', '-crf', '0', '-pix_fmt', 'yuv420p', '-threads', '1', str(source_path)])
                source = source_path.read_bytes()
                pin = digest(source)
                manifest, artifact = build_preview(source)
                job = preview_job(pin)
                store.claim_worker(0, job, 120, 'worker-a')
                receipt = Receipt('worker-a', job, 0, digest(manifest), len(manifest))
                signature = tag(receipt, key)
                result = store.complete_preview(source, manifest, artifact, receipt, signature,
                          expected_source=pin, key_for_worker=resolve, review=review, sample_tick=lambda: 110)
                if result != 'COMMITTED':
                    raise RuntimeError('expected fresh completion')
                jobs.append((pin, source, manifest, artifact, receipt, signature))
            store.restart(0)
        finally:
            store.close()
        peer = PreviewStore(db)
        try:
            state = peer.state()
            decoded = set()
            for pin, source, manifest, artifact, receipt, signature in jobs:
                record = peer.audit_preview(pin, key_for_worker=resolve, review=review)
                if (record.source, record.manifest, record.artifact, record.receipt, record.signature) != (source, manifest, artifact, receipt, signature):
                    raise RuntimeError('historical video custody mismatch')
                decoded.add(record.decoded_sha256)
                result = peer.complete_preview(source, manifest, artifact, receipt, signature,
                            expected_source=pin, key_for_worker=resolve, review=review,
                            sample_tick=lambda: (_ for _ in ()).throw(RuntimeError('replay sampled clock')))
                if result != 'EXACT_REPLAY' or peer.state() != state:
                    raise RuntimeError('historical replay mismatch')
                print(f'job={receipt.job} source={len(source)} artifact={len(artifact)} manifest={len(manifest)} pixels={record.decoded_sha256} HOLD')
            if len(decoded) != 2:
                raise RuntimeError('expected distinct pixel digests')
        finally:
            peer.close()
        # Capture a verified archive, close/remove the fixture DB, then audit offline.
        archive = export_archive(db, key_for_worker=resolve, review=review)
        archive_pin = digest(archive)
        db.unlink()
        restored = restore_archive(archive, expected_digest=archive_pin, key_for_worker=resolve, review=review)
        expected = sorted((receipt.job, source, manifest, artifact, receipt, signature)
                          for _, source, manifest, artifact, receipt, signature in jobs)
        if [(r.receipt.job, r.source, r.manifest, r.artifact, r.receipt, r.signature) for r in restored] != expected:
            raise RuntimeError('offline video archive mismatch')
        print(f'2/2 offline video archive records verified; bytes={len(archive)} sha256={archive_pin} HOLD')
        # Fresh store: a correctly signed manifest for the wrong crop must not commit.
        pin, source, _, _, receipt, _ = jobs[0]
        wrong = root / 'wrong.mp4'
        run('ffmpeg', ['-nostdin', '-v', 'error', '-i', str(root/'source-0.mp4'), '-vf', 'crop=108:192:0:0',
            '-frames:v', '20', '-c:v', 'libx264', '-crf', '0', '-pix_fmt', 'yuv420p', '-threads', '1', str(wrong)])
        artifact = wrong.read_bytes()
        manifest = manifest_for(source, artifact)
        forged = Receipt('worker-a', receipt.job, 0, digest(manifest), len(manifest))
        rejected = PreviewStore.create(root/'rejected.sqlite', 100)
        try:
            rejected.claim_worker(0, receipt.job, 120, 'worker-a')
            try:
                rejected.complete_preview(source, manifest, artifact, forged, tag(forged, key),
                       expected_source=pin, key_for_worker=resolve, review=review, sample_tick=lambda: 110)
            except ValueError as exc:
                if 'frame oracle' not in str(exc):
                    raise
            else:
                raise RuntimeError('signed incorrect crop accepted')
            if any(rejected.db.execute('SELECT count(*) FROM '+table).fetchone()[0]
                   for table in ('completion', 'artifact_custody', 'video_preview')):
                raise RuntimeError('rejected preview left committed records')
        finally:
            rejected.close()
        print('2/2 actual MP4 jobs committed, reopened, audited and replayed; 1/1 signed wrong crop refused; HOLD')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('usage: check_video_preview_handoff.py PRODUCER_ROOT CONSUMER_ROOT')
    check(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
