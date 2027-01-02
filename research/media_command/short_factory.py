"""Local synthetic short production fixture; never publishes or admits media."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

W, H, FPS, SECONDS = 360, 640, 24, 6


def run(args, **kwargs):
    return subprocess.run(args, check=True, timeout=60, capture_output=True, **kwargs)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def frame(index):
    rows = []
    for y in range(H):
        if y < 300:
            c = (35+y//3, 85+y//3, 130+y//4)
        else:
            c = (48, 80, 52)
        row = bytearray(bytes(c)*W)
        for x in range(W):
            ridge = 245 - abs((x+40)%180-90)//2
            if ridge <= y < 300:
                row[x*3:x*3+3] = bytes((66, 91, 100))
            if y >= 300:
                d = y-300
                center = W//2 + (340-y)//12
                half = 5+d*48//100
                delta = abs(x-center)
                if delta <= half:
                    col = (52, 56, 60)
                    if half-delta < 2+d//100:
                        col = (226, 221, 195)
                    elif delta < 1+d//170 and (d+index*3)%70 < 35:
                        col = (245, 194, 65)
                    row[x*3:x*3+3] = bytes(col)
        rows.append(row)
    return b''.join(rows)


def build(out):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=False)
    source = out/'source.rgb'
    with source.open('wb') as f:
        for i in range(FPS*SECONDS):
            f.write(frame(i))
    pin = digest(source)
    video = out/'short.mp4'
    captions = out/'short.srt'
    captions.write_text('1\n00:00:00,000 --> 00:00:03,000\nSynthetic scenic drive\n\n2\n00:00:03,000 --> 00:00:06,000\nOriginal procedural test footage\n', encoding='utf-8')
    run(['ffmpeg','-v','error','-nostdin','-n','-f','rawvideo','-pixel_format','rgb24',
         '-video_size',f'{W}x{H}','-framerate',str(FPS),'-i',str(source),
         '-vf','scale=1080:1920:flags=bicubic,format=yuv420p','-c:v','libx264','-threads','2',
         '-preset','fast','-crf','20','-movflags','+faststart','-an',str(video)])
    thumb = out/'thumbnail.jpg'
    run(['ffmpeg','-v','error','-nostdin','-n','-ss','2','-i',str(video),'-frames:v','1','-threads','1',str(thumb)])
    probe = json.loads(run(['ffprobe','-v','error','-count_frames','-show_streams','-show_format','-of','json',str(video)]).stdout)
    stream, = probe['streams']
    expected = ('h264',1080,1920,'yuv420p',str(FPS*SECONDS))
    actual = tuple(stream[k] for k in ('codec_name','width','height','pix_fmt','nb_read_frames'))
    if actual != expected or stream['avg_frame_rate'] != '24/1' or float(probe['format']['duration']) != SECONDS:
        raise ValueError('video profile mismatch')
    run(['ffmpeg','-v','error','-xerror','-nostdin','-i',str(video),'-f','null','-'])
    if digest(source) != pin:
        raise ValueError('source changed')
    receipt = dict(schema='mc-short-fixture-v1',source_sha256=pin, fixture_only=True,
                   duration_seconds=SECONDS, frames=FPS*SECONDS, width=1080,height=1920,
                   codec='h264', decode='PASS', source_unchanged=True, audio='NONE',
                   captions='SIDECAR', privacy='SYNTHETIC_ONLY', rights='ORIGINAL_FIXTURE',
                   publication='HOLD', production_authorized=False,
                   artifacts={p.name:dict(sha256=digest(p),bytes=p.stat().st_size)
                              for p in (video,captions,thumb)})
    (out/'receipt.json').write_text(json.dumps(receipt,indent=2,sort_keys=True)+'\n')
    return receipt


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('usage: short_factory.py NEW_OUTPUT_DIRECTORY')
    print(json.dumps(build(sys.argv[1]),sort_keys=True))
