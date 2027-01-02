"""MC-PROD-002: two nonoverlapping edits of the pinned original synthetic MP4."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile

SOURCE_PIN = 'f8cf744374f80e312e6d2a8ec5d629fa7ec3392a3a0285c2f3acdf0c4f4f10df'
SOURCE_BYTES = 76585
EDITS = (('early', 0, 72), ('late', 72, 144))


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def read_source(path):
    with Path(path).open('rb') as stream:
        raw = stream.read(SOURCE_BYTES + 1)
    if len(raw) != SOURCE_BYTES or sha(raw) != SOURCE_PIN:
        raise ValueError('not the pinned original synthetic source')
    return raw


def plan(edits):
    if type(edits) is not tuple or len(edits) != 2:
        raise ValueError('two edits required')
    for edit in edits:
        if type(edit) is not tuple or len(edit) != 3:
            raise ValueError('invalid edit')
        name, start, end = edit
        if name not in ('early', 'late') or type(start) is not int or type(end) is not int or not 0 <= start < end <= 144 or end-start != 72:
            raise ValueError('invalid edit')
    if edits[0][0] == edits[1][0] or max(edits[0][1], edits[1][1]) < min(edits[0][2], edits[1][2]):
        raise ValueError('duplicate or overlapping edit')
    return edits


def run(args):
    return subprocess.run(args, check=True, timeout=60, capture_output=True).stdout


def artifact(path):
    return dict(bytes=path.stat().st_size, sha256=sha(path.read_bytes()))


def build(source, output, edits=EDITS):
    edits = plan(edits)
    raw = read_source(source)
    out = Path(output)
    out.mkdir(parents=True, exist_ok=False)
    results = []
    with tempfile.TemporaryDirectory(prefix='mc002-') as tmp:
        snapshot = Path(tmp)/'source.mp4'
        snapshot.write_bytes(raw)
        for name, start, end in edits:
            video = out/(name+'.mp4')
            caption = out/(name+'.srt')
            thumb = out/(name+'.jpg')
            run(['ffmpeg','-v','error','-xerror','-nostdin','-n','-i',str(snapshot),
                 '-vf',f'trim=start_frame={start}:end_frame={end},setpts=PTS-STARTPTS',
                 '-c:v','libx264','-threads','2','-preset','fast','-crf','20',
                 '-r','24','-fps_mode','cfr','-pix_fmt','yuv420p','-movflags','+faststart','-an',str(video)])
            streams = json.loads(run(['ffprobe','-v','error','-count_frames','-show_streams',
                                       '-show_format','-of','json',str(video)]))
            stream, = streams['streams']
            actual = tuple(stream[k] for k in ('codec_name','width','height','pix_fmt','avg_frame_rate','nb_read_frames'))
            if actual != ('h264',1080,1920,'yuv420p','24/1','72') or float(streams['format']['duration']) != 3:
                raise ValueError(f'profile mismatch: {actual}, {streams["format"]["duration"]}')
            decoded = run(['ffmpeg','-v','error','-xerror','-nostdin','-i',str(video),
                           '-map','0:v:0','-f','hash','-hash','sha256','-'])
            if not decoded.startswith(b'SHA256=') or len(decoded.strip()) != 71:
                raise ValueError('decode hash missing')
            run(['ffmpeg','-v','error','-nostdin','-n','-i',str(video),'-frames:v','1','-threads','1',str(thumb)])
            caption.write_text(f'1\n00:00:00,000 --> 00:00:03,000\nOriginal synthetic drive: {name} segment\n',encoding='utf-8')
            results.append(dict(name=name,source_start_frame=start,source_end_frame_exclusive=end,
                                frames=72,decoded_sha256=decoded.decode().strip()[7:],
                                artifacts={p.name:artifact(p) for p in (video,caption,thumb)}))
        if len({r['decoded_sha256'] for r in results}) != 2:
            raise ValueError('duplicate decoded video')
    if read_source(source) != raw:
        raise ValueError('source changed')
    receipt = dict(schema='mc-multi-edit-fixture-v1',source_sha256=SOURCE_PIN,
                   source_bytes=SOURCE_BYTES,source_unchanged=True,fixture_only=True,
                   exact_decoded_dedup='PASS',temporal_nonoverlap='PASS',
                   perceptual_dedup='NOT_CHECKED',publication='HOLD',production_authorized=False,
                   privacy='SYNTHETIC_ONLY',rights='ORIGINAL_FIXTURE',edits=results)
    (out/'receipt.json').write_text(json.dumps(receipt,indent=2,sort_keys=True)+'\n')
    return receipt


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('usage: multi_edit.py PINNED_SYNTHETIC_MP4 NEW_OUTPUT_DIRECTORY')
    print(json.dumps(build(sys.argv[1],sys.argv[2]),sort_keys=True))
