"""Actual synthetic FFmpeg nested-box controls; no external inputs."""
import json
from pathlib import Path
import subprocess
import tempfile

from mp4_layout import digest, verify_layout
from mp4_nested import verify_nested


def run(tool,args):
    return subprocess.run([tool,*args],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE,timeout=15,check=True).stdout


def observe(path):
    r=json.loads(run('ffprobe',['-v','error','-protocol_whitelist','file,pipe','-show_packets',
        '-show_entries','packet=stream_index,pos,size','-of','json',str(path)]))
    rows=tuple((p['stream_index'],int(p['pos']),int(p['size'])) for p in r['packets'])
    m=json.loads(run('ffprobe',['-v','error','-protocol_whitelist','file,pipe','-show_format','-show_streams','-of','json',str(path)]))
    tags=(m['format'].get('tags'),tuple((s['codec_name'],s.get('tags')) for s in m['streams']))
    return rows,tags


def main():
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        clean=root/'clean.mp4'
        run('ffmpeg',['-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=108x192:rate=10',
            '-f','lavfi','-i','sine=frequency=440:sample_rate=22050','-t','2','-map','0:v:0','-map','1:a:0',
            '-c:v','libx264','-crf','0','-pix_fmt','yuv420p','-threads','1','-c:a','alac',
            '-map_metadata','-1','-map_chapters','-1','-movflags','+faststart',str(clean)])
        data=clean.read_bytes()
        baseline=observe(clean)
        verify_layout(data,expected_sha256=digest(data),packet_probe=lambda _:baseline[0])
        evidence=verify_nested(data,expected_sha256=digest(data))
        print(f'clean_bytes={len(data)} artifact_sha256={digest(data)} evidence_sha256={digest(evidence)}')
        for kind in (b'pasp',b'btrt'):
            changed=data.replace(kind,b'free',1)
            if changed==data:
                raise RuntimeError('fixture box absent')
            path=root/(kind.decode()+'.mp4')
            path.write_bytes(changed)
            current=observe(path)
            if current!=baseline:
                raise RuntimeError('packet census or visible tags changed')
            verify_layout(changed,expected_sha256=digest(changed),packet_probe=lambda _:current[0])
            try:
                verify_nested(changed,expected_sha256=digest(changed))
            except ValueError as exc:
                if 'nested box' not in str(exc):
                    raise
                print(f'{kind.decode()} replacement: old layout accepted, nested profile refused; sha256={digest(changed)}')
            else:
                raise RuntimeError('nested substitution accepted')
        print('1/1 clean accepted; 2/2 nested substitutions rejected; HOLD')


if __name__=='__main__':
    main()
