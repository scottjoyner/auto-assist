"""MC-PROD-004: local, original synthetic media only; advisory selection."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from scene_rank import LIMIT, inspect, rank


def read_pinned(path, pin):
    with Path(path).open('rb') as stream:
        raw = stream.read(LIMIT + 1)
    if not raw or len(raw) > LIMIT or hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError('source pin or size')
    return raw


def run(args):
    return subprocess.run(args, check=True, timeout=30, capture_output=True).stdout


def artifact(path):
    return dict(bytes=path.stat().st_size, sha256=hashlib.sha256(path.read_bytes()).hexdigest())


def render(snapshot, stage, name):
    video, thumb, captions = (stage/(name+ext) for ext in ('.mp4','.jpg','.srt'))
    run(['ffmpeg','-v','error','-xerror','-nostdin','-n','-threads','1','-i',str(snapshot),
         '-map','0:v:0','-vf','scale=1080:1920:force_original_aspect_ratio=decrease,pad=1080:1920:(ow-iw)/2:(oh-ih)/2,fps=24',
         '-r','24','-fps_mode','cfr','-c:v','libx264','-threads','2','-preset','fast','-crf','20',
         '-pix_fmt','yuv420p','-movflags','+faststart','-an',str(video)])
    probe = json.loads(run(['ffprobe','-v','error','-count_frames','-show_streams','-show_format','-of','json',str(video)]))
    stream, = probe['streams']
    if tuple(stream[k] for k in ('codec_name','width','height','pix_fmt','avg_frame_rate','nb_read_frames')) != ('h264',1080,1920,'yuv420p','24/1','72') or float(probe['format']['duration']) != 3:
        raise ValueError('output profile')
    decoded = run(['ffmpeg','-v','error','-xerror','-nostdin','-i',str(video),'-map','0:v:0','-f','hash','-hash','sha256','-']).strip().decode('ascii')
    if not re.fullmatch(r'SHA256=[0-9a-f]{64}',decoded):
        raise ValueError('decode hash')
    run(['ffmpeg','-v','error','-nostdin','-n','-i',str(video),'-frames:v','1','-threads','1',str(thumb)])
    captions.write_text(f'1\n00:00:00,000 --> 00:00:03,000\nOriginal synthetic scene: {name}\n',encoding='utf-8')
    return dict(name=name,frames=72,decoded_sha256=decoded[7:],artifacts={p.name:artifact(p) for p in (video,thumb,captions)})


def build(candidates, output):
    """Caller supplies trusted synthetic fixture paths and independently known pins."""
    if type(candidates) is not tuple or not 1 <= len(candidates) <= 16:
        raise ValueError('candidate census')
    names = set()
    for name,path,pin in candidates:
        if not isinstance(name,str) or not re.fullmatch(r'[a-z][a-z0-9-]{0,31}',name) or name in names:
            raise ValueError('candidate identity')
        names.add(name)
    out = Path(output)
    out.mkdir(parents=True,exist_ok=False)
    with tempfile.TemporaryDirectory(prefix='.stage-',dir=out) as tmp:
        stage = Path(tmp)
        items, snapshots = [], {}
        inputs = stage/'inputs'
        inputs.mkdir()
        for i,(name,path,pin) in enumerate(candidates):
            snapshot = inputs/f'source-{i}.mp4'
            snapshot.write_bytes(read_pinned(path,pin))
            snapshots[name] = snapshot
            items.append(inspect(name,snapshot,pin))
        selection = rank(items)
        chosen = [r for r in selection['decisions'] if r['decision']=='SELECTED']
        if not chosen:
            raise ValueError('no qualifying candidates')
        results = [render(snapshots[r['name']],stage,r['name']) for r in chosen]
        if len({r['decoded_sha256'] for r in results}) != len(results):
            raise ValueError('duplicate rendered content')
        for name,path,pin in candidates:
            read_pinned(path,pin)
        receipt = dict(schema='mc-ranked-batch-fixture-v1',fixture_only=True,selection=selection,
                       candidate_count=len(candidates),render_count=len(results),
                       skipped_render_count=len(candidates)-len(results),source_pins_rechecked=True,
                       results=results,publication='HOLD',production_authorized=False)
        (stage/'receipt.json').write_text(json.dumps(receipt,sort_keys=True,indent=2)+'\n',encoding='utf-8')
        # Receipt last: consumers must never treat unreceipted files as a completed batch.
        for result in results:
            for name in result['artifacts']:
                (stage/name).rename(out/name)
        (stage/'receipt.json').rename(out/'receipt.json')
    return receipt
