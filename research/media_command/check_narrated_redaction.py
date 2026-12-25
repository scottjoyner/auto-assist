"""Actual narrated redaction on a verified synthetic candidate."""
from pathlib import Path
import sqlite3
import sys
import tempfile

from check_video_preview_handoff import check_blob
from video_archive_reference import export_archive
from occurrence_witness import Witness, sign
from narrated_candidate import plan, verify_candidate
from narrated_redaction import verify_narrated_redaction
from privacy_pixels import Mask
import json
from video_preview_reference import PreviewStore, digest, preview_job
from worker_receipt import Receipt, tag


def check(producer_root, consumer_root):
    check_blob(producer_root/'auto_ingest/media_preview.py', '74abae28a26777c63ce78427a0f796aa9c522982')
    check_blob(consumer_root/'media_preview_consumer.py', '560678a2ad2412ac78ccb17a682f822a305b1a2b')
    check_blob(consumer_root/'media_preview_batch.py', '0cde59e467c5b2a24ba3ff50e5dbedbb6769f1ba')
    check_blob(consumer_root/'media_review_queue.py', '0db1681efa743cc6deb31e23ece55974194de61a')
    check_blob(consumer_root/'media_narration.py', 'efe937a48b66edd87659dead8990752ca0844c16')
    sys.path[:0] = [str(consumer_root), str(producer_root)]
    from auto_ingest.media_preview import run, frames, PREVIEW
    from media_preview_consumer import review
    from media_preview_batch import create, run_batch, read_rows, audit

    from media_review_queue import Candidate, build_queue
    from media_narration import Narration, synthesize, build, verify, decoded_video, verify_mux

    key = bytes(range(32))
    issuer_key = bytes(reversed(range(32)))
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
        occurrences = tuple((f'item-{i}', digest(s)) for i,s in enumerate(sources+(sources[0],)))
        by_pin = {row[0]: Candidate(row[1], row[2], row[3], row[0]) for row in rows}
        queue = build_queue(tuple(by_pin[pin] for _,pin in occurrences))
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
        witness = Witness('acquisition-a', 'synthetic-batch-001', archive_pin, digest(queue),
                          batch.catalog_sha256, occurrences)
        signature = sign(witness, issuer_key)
        witness_pin = digest(witness.canonical())
        policy = dict(expected_issuer='acquisition-a', expected_context='synthetic-batch-001',
                      expected_witness_sha256=witness_pin, key_for_issuer=lambda _:issuer_key,
                      key_for_worker=resolve, review=review, decode_frames=decode)
        candidate = json.loads(checked.catalog)['candidates'][0]
        preview = next(row[3] for row in rows if row[0] == candidate['representative'])
        narration = synthesize()
        body, expected_captions = plan(narration.segments)
        plan_pin = digest(body)
        artifact, captions, manifest = build(preview, narration, preview_pin=candidate['artifact_sha256'])
        if captions != expected_captions:
            raise RuntimeError('independent caption timing mismatch')
        def mux(preview, segments, artifact, captions, manifest, *, preview_pin):
            return verify(preview, Narration(segments), artifact, captions, manifest, preview_pin=preview_pin)
        derivative = dict(candidate_id=candidate['candidate_id'], preview=preview,
                          segments=narration.segments, artifact=artifact, captions=captions,
                          narration_manifest=manifest, expected_plan_sha256=plan_pin, verify_mux=mux)
        result = verify_candidate(archive, queue, checked.catalog, witness, signature, **(policy | derivative))
        evidence = json.loads(result.manifest)
        if (evidence['publication'], evidence['candidate_id'], evidence['pcm_sha256']) != ('HOLD', candidate['candidate_id'], digest(narration.pcm())):
            raise RuntimeError('narrated evidence mismatch')
        mask = Mask(8, 10, 16, 12)
        candidate_pin = digest(result.manifest)
        mask_pin = digest(mask.body(candidate_pin))
        original = root/'original-narrated.mp4'
        original.write_bytes(artifact)
        def redact(input_path, output_path, color):
            run('ffmpeg', ['-nostdin','-v','error','-xerror','-threads','1','-filter_threads','1',
                '-protocol_whitelist','file,pipe','-i',str(input_path),'-map','0:v:0','-map','0:a:0',
                '-vf',f'drawbox=x=8:y=10:w=16:h=12:color={color}:t=fill',
                '-c:v','libx264','-crf','0','-preset','ultrafast','-pix_fmt','yuv420p','-threads','1',
                '-c:a','copy','-map_metadata','-1','-map_chapters','-1','-movflags','+faststart',str(output_path)])
            return output_path.read_bytes()
        redacted = redact(original, root/'redacted.mp4', 'black')
        def decode_mux(data):
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory)/'mux.mp4'
                path.write_bytes(data)
                raw = decoded_video(path)
                # The visual oracle below compares all samples, so this callback
                # checks stream/timing/audio independently against the speech plan.
                pcm = verify_mux(path, raw, narration)
                return raw, pcm
        def check_derivative(data):
            return verify_narrated_redaction(result.manifest, artifact, data, captions, mask,
                       expected_candidate_sha256=candidate_pin, expected_mask_sha256=mask_pin,
                       expected_derivative_sha256=digest(data), decode_mux=decode_mux)
        redaction = check_derivative(redacted)
        r = json.loads(redaction)
        if (r['editorial'], r['publication'], r['audio_check']) != ('FRESH_REVIEW_REQUIRED','HOLD','FIXTURE_EXACT'):
            raise RuntimeError('unexpected redaction evidence')
        white = redact(original, root/'wrong-mask.mp4', 'white')
        try:
            check_derivative(white)
        except ValueError as exc:
            if 'masked pixel' not in str(exc):
                raise
        else:
            raise RuntimeError('wrong mask accepted')
        altered = Narration((b'\x01\x00'*2205, narration.segments[1]))
        wrong_audio, _, _ = build(preview, altered, preview_pin=candidate['artifact_sha256'])
        wrong_path = root/'wrong-audio.mp4'
        wrong_path.write_bytes(wrong_audio)
        wrong = redact(wrong_path, root/'wrong-audio-masked.mp4', 'black')
        try:
            check_derivative(wrong)
        except ValueError as exc:
            if 'audio sample' not in str(exc):
                raise
        else:
            raise RuntimeError('wrong audio accepted')
        print('1/1 actual narrated redaction; 1/1 wrong mask and 1/1 wrong audio rejected; fresh review required; HOLD')
        print(f'original_bytes={len(artifact)} derivative_bytes={len(redacted)} frames=20 samples=44100')
        print(f'original_sha256={digest(artifact)} derivative_sha256={digest(redacted)} evidence_sha256={digest(redaction)}')
        print(f'original_pixels={r["original_candidate_id"]} derivative_pixels={r["derivative_candidate_id"]} pcm_sha256={r["pcm_sha256"]}')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('usage: check_narrated_redaction.py PRODUCER_ROOT CONSUMER_ROOT')
    check(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())
