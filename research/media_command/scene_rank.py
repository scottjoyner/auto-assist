"""Fixture-only scene ranking; no commercial admission or publication."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

SIDE, SAMPLES, LIMIT = 16, 3, 2_000_000
FRAME = SIDE * SIDE * 3


def inspect(name, path, pin):
    if not isinstance(name, str) or not re.fullmatch(r'[a-z][a-z0-9-]{0,31}', name):
        raise ValueError('invalid name')
    if not isinstance(pin, str) or not re.fullmatch(r'[0-9a-f]{64}', pin):
        raise ValueError('invalid pin')
    with Path(path).open('rb') as stream:
        raw = stream.read(LIMIT + 1)
    if not raw or len(raw) > LIMIT or hashlib.sha256(raw).hexdigest() != pin:
        raise ValueError('source pin or size')
    with tempfile.TemporaryDirectory(prefix='mc-scene-') as tmp:
        snapshot = Path(tmp)/'clip.mp4'
        snapshot.write_bytes(raw)
        result = subprocess.run(['ffmpeg','-v','error','-xerror','-nostdin','-threads','1',
            '-i',str(snapshot),'-map','0:v:0','-vf','fps=1,scale=16:16:flags=area',
            '-frames:v','4','-an','-threads','1','-pix_fmt','rgb24','-f','rawvideo','-'],
            capture_output=True,check=True,timeout=20)
    if len(result.stdout) != FRAME*SAMPLES:
        raise ValueError('sample census')
    return name, pin, result.stdout


def metrics(raw):
    frames = [raw[i:i+FRAME] for i in range(0,len(raw),FRAME)]
    luminance = [[(77*f[i]+150*f[i+1]+29*f[i+2])//256
                  for i in range(0,FRAME,3)] for f in frames]
    exposure = sum(sum(24 <= p <= 231 for p in f) for f in luminance)
    detail = sum(abs(f[y*SIDE+x]-f[y*SIDE+x+1]) for f in luminance
                 for y in range(SIDE) for x in range(SIDE-1))
    return exposure, detail


def rank(items):
    if not 1 <= len(items) <= 16:
        raise ValueError('candidate census')
    seen = set()
    rows = []
    for name, pin, raw in items:
        if name in seen or type(raw) is not bytes or len(raw) != FRAME*SAMPLES:
            raise ValueError('candidate identity or samples')
        seen.add(name)
        exposure, detail = metrics(raw)
        rows.append((name,pin,raw,exposure,detail))
    selected, decisions = [], []
    for name,pin,raw,exposure,detail in sorted(rows,key=lambda r:(-r[3],-r[4],r[0])):
        reason, nearest, distance = 'SELECTED', None, None
        if exposure < 576 or detail < 1440:
            reason = 'LOW_QUALITY'
        else:
            comparisons = [(sum(abs(a-b) for a,b in zip(raw,s)),n) for n,s in selected]
            if comparisons:
                distance, nearest = min(comparisons)
                if distance <= 12*len(raw):
                    reason = 'NEAR_DUPLICATE'
            if reason == 'SELECTED':
                selected.append((name,raw))
        decisions.append(dict(name=name,source_sha256=pin,exposure_pixels=exposure,
            horizontal_detail=detail,decision=reason,nearest=nearest,distance_sum=distance))
    return dict(schema='mc-scene-fixture-v1',fixture_only=True,samples=SAMPLES,
                duplicate_mean_rgb_threshold=12,publication='HOLD',production_authorized=False,
                decisions=decisions)
