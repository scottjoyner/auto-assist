"""Actual offline FFmpeg/ffprobe controls for the narrow MP4 layout policy."""
import json
from pathlib import Path
import struct
import subprocess
import tempfile

from mp4_layout import digest, layout, verify_layout


def run(tool, args):
    return subprocess.run([tool,*args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=15, check=True).stdout


def observe(data):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)/'fixture.mp4'
        path.write_bytes(data)
        report = json.loads(run('ffprobe',['-v','error','-protocol_whitelist','file,pipe',
            '-show_packets','-show_entries','packet=stream_index,pos,size','-of','json',str(path)]))
        rows = tuple((p['stream_index'],int(p['pos']),int(p['size'])) for p in report['packets'])
        meta = json.loads(run('ffprobe',['-v','error','-protocol_whitelist','file,pipe',
            '-show_format','-show_streams','-show_chapters','-show_programs','-show_stream_groups','-of','json',str(path)]))
        visible = (meta['format'].get('tags',{}), tuple((s['codec_type'],s['codec_name'],s.get('tags',{}))
                   for s in meta['streams']),meta['chapters'],meta['programs'],meta['stream_groups'])
        return rows, visible


def box(kind,payload):
    return struct.pack('>I4s',len(payload)+8,kind)+payload


def main():
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp)/'clean.mp4'
        run('ffmpeg',['-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=108x192:rate=10',
            '-f','lavfi','-i','sine=frequency=440:sample_rate=22050','-t','2','-map','0:v:0','-map','1:a:0',
            '-c:v','libx264','-crf','0','-pix_fmt','yuv420p','-threads','1','-c:a','alac',
            '-map_metadata','-1','-map_chapters','-1','-movflags','+faststart',str(path)])
        clean = path.read_bytes()
    expected = observe(clean)
    evidence = verify_layout(clean,expected_sha256=digest(clean),packet_probe=lambda data:observe(data)[0])
    result = json.loads(evidence)
    print(f'clean_bytes={len(clean)} clean_sha256={digest(clean)}')
    print(f'packet_count={result["packet_count"]} covered_media_bytes={result["covered_media_bytes"]} evidence_sha256={digest(evidence)}')
    _,offset,size = layout(clean)[-1]
    marker = b'SYNTHETIC-CONTROL'
    variants = (('appended_free',clean+box(b'free',marker)),
                ('appended_uuid',clean+box(b'uuid',bytes(range(16))+marker)),
                ('unreferenced_mdat_tail',clean[:offset]+struct.pack('>I',size+len(marker))+clean[offset+4:]+marker))
    for name, data in variants:
        if observe(data) != expected:
            raise RuntimeError(f'{name}: ordinary probe changed; not a valid negative control')
        try:
            verify_layout(data,expected_sha256=digest(data),packet_probe=lambda media:observe(media)[0])
        except ValueError as exc:
            reason = 'incomplete media coverage' if name=='unreferenced_mdat_tail' else 'trailing box'
            if reason not in str(exc):
                raise
            print(f'{name}: same packet census and visible tag/stream summary; refused: {exc}; sha256={digest(data)}')
        else:
            raise RuntimeError(f'{name} accepted')
    print('1/1 clean accepted, 3/3 hidden-byte controls rejected; HOLD')


if __name__ == '__main__':
    main()
