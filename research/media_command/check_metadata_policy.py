"""Offline synthetic FFmpeg/ffprobe qualification; no external media or services."""
from pathlib import Path
import subprocess
import tempfile

from metadata_policy import inspect_report, verify_metadata
from narration_binding import canonical, digest, GATES


def run(tool, args):
    return subprocess.run([tool, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=15, check=True).stdout


def probe(data):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)/'fixture.mp4'
        path.write_bytes(data)
        return run('ffprobe', ['-v','error','-protocol_whitelist','file,pipe','-show_format',
                   '-show_streams','-show_chapters','-show_programs','-show_stream_groups','-of','json',str(path)])


def verify(data):
    # Isolate metadata policy against a prior-evidence shape; not a full custody rerun.
    evidence = canonical(dict(schema='mc-narrated-redaction-v1', derivative_candidate_id=digest(b'fixture pixels'),
        derivative_sha256=digest(data), metadata_check='NOT_CHECKED', editorial='FRESH_REVIEW_REQUIRED', **GATES))
    return verify_metadata(evidence,data,expected_redaction_sha256=digest(evidence),probe=probe)


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        clean=root/'clean.mp4'
        run('ffmpeg',['-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=108x192:rate=10',
            '-f','lavfi','-i','sine=frequency=440:sample_rate=22050','-t','2','-map','0:v:0','-map','1:a:0',
            '-c:v','libx264','-crf','0','-pix_fmt','yuv420p','-threads','1','-c:a','alac',
            '-map_metadata','-1','-map_chapters','-1',str(clean)])
        data=clean.read_bytes()
        result=verify(data)
        print(f'clean {len(data)} bytes SHA-256 {digest(data)}; metadata evidence SHA-256 {digest(result)}')
        chapter=root/'chapter.txt'
        chapter.write_text(';FFMETADATA1\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=1000\ntitle=synthetic marker\n')
        cases=(('location',['-metadata','location=+00.0000+000.0000/'],'metadata tag'),
               ('custom',['-movflags','use_metadata_tags','-metadata','fixture_private=marker'],'metadata tag'),
               ('creation_time',['-metadata','creation_time=2000-01-01T00:00:00Z'],'metadata tag'),
               ('handler',['-metadata:s:v:0','handler_name=synthetic marker'],'metadata tag'),
               ('extra_audio',['-map','0:a:0'],'stream census'))
        for name,flags,reason in cases:
            target=root/(name+'.mp4')
            run('ffmpeg',['-nostdin','-v','error','-i',str(clean),'-map','0:v:0','-map','0:a:0',
                         '-c','copy',*flags,str(target)])
            reject(target,name,reason)
        target=root/'chapter.mp4'
        run('ffmpeg',['-nostdin','-v','error','-i',str(clean),'-f','ffmetadata','-i',str(chapter),
                     '-map','0:v:0','-map','0:a:0','-map_chapters','1','-c','copy',str(target)])
        reject(target,'chapter','chapter')
        print('1/1 clean fixture accepted, 6/6 actual modified fixtures refused; HOLD')


def reject(path,name,reason):
    data=path.read_bytes()
    try:
        verify(data)
    except ValueError as exc:
        if reason not in str(exc):
            raise RuntimeError(f'unexpected refusal for {name}: {exc}') from exc
        print(f'{name}: {exc}; artifact SHA-256 {digest(data)}')
    else:
        raise RuntimeError(f'{name} unexpectedly accepted')


if __name__ == '__main__':
    main()
