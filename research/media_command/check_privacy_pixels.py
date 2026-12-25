"""Offline FFmpeg check of synthetic fixed-region video redaction only."""
import json
from pathlib import Path
import subprocess
import tempfile

from narration_binding import canonical, digest
from privacy_pixels import Mask, verify_redaction, WIDTH, HEIGHT, FRAMES, RAW_BYTES


def run(tool, args, *, data=None):
    p = subprocess.run(['/usr/bin/'+tool,*args], input=data, capture_output=True,
                       timeout=15, env={'LC_ALL':'C','PATH':'/usr/bin:/bin'})
    if p.returncode or p.stderr:
        raise RuntimeError('media tool failed: '+p.stderr.decode('utf-8',errors='replace')[:512])
    return p.stdout


def check():
    mask = Mask(10,12,20,24)
    with tempfile.TemporaryDirectory() as tmp:
        root=Path(tmp)
        a,b=root/'original.mp4',root/'redacted.mp4'
        common=['-nostdin','-v','error','-threads','1','-filter_threads','1']
        encode=['-frames:v',str(FRAMES),'-c:v','libx264','-crf','0','-pix_fmt','yuv420p','-threads','1']
        run('ffmpeg',common+['-f','lavfi','-i',f'testsrc2=size={WIDTH}x{HEIGHT}:rate=10']+encode+[str(a)])
        # Independent redaction implementation: FFmpeg drawbox, not the verifier.
        run('ffmpeg',common+['-i',str(a),'-vf',f'drawbox=x={mask.x}:y={mask.y}:w={mask.width}:h={mask.height}:color=black:t=fill']+encode+[str(b)])
        original,redacted=a.read_bytes(),b.read_bytes()
        def decode(data):
            p=root/'decode.mp4'
            p.write_bytes(data)
            streams=json.loads(run('ffprobe',['-v','error','-protocol_whitelist','file,pipe','-show_entries',
                'stream=codec_type,codec_name,width,height,pix_fmt,avg_frame_rate,nb_frames','-of','json',str(p)]))['streams']
            if streams != [dict(codec_type='video',codec_name='h264',width=WIDTH,height=HEIGHT,pix_fmt='yuv420p',avg_frame_rate='10/1',nb_frames=str(FRAMES))]:
                raise ValueError('unexpected fixture stream contract')
            raw=run('ffmpeg',common+['-protocol_whitelist','file,pipe','-i',str(p),'-map','0:v:0','-an','-sn','-dn',
                '-frames:v',str(FRAMES+1),'-pix_fmt','yuv420p','-f','rawvideo','pipe:1'])
            if len(raw)!=RAW_BYTES:
                raise ValueError('unexpected decoded length')
            return raw
        # Deliberately minimal candidate-shaped test fixture, not real MC-012A evidence.
        evidence=canonical(dict(schema='mc-narrated-candidate-v1',candidate_id=digest(b'visual-only-integration-fixture'),
            artifact_sha256=digest(original),publication='HOLD',privacy='PENDING',rights='UNVERIFIED'))
        pin=digest(evidence)
        policy=dict(expected_candidate_sha256=pin,expected_mask_sha256=digest(mask.body(pin)),decode_frames=decode)
        result=verify_redaction(evidence,original,redacted,mask,expected_redacted_sha256=digest(redacted),**policy)
        try:
            verify_redaction(evidence,original,original,mask,expected_redacted_sha256=digest(original),**policy)
        except ValueError as exc:
            if 'masked pixel' not in str(exc):
                raise
        else:
            raise RuntimeError('unredacted video accepted')
        print(f'original {len(original)} bytes SHA-256 {digest(original)}')
        print(f'redacted {len(redacted)} bytes SHA-256 {digest(redacted)}')
        print(f'{FRAMES} frames; {RAW_BYTES} decoded samples per video; evidence SHA-256 {digest(result)}')
        print('1/1 independently drawn mask verified; 1/1 rehashed unredacted video refused; visual-only fixture; HOLD')


if __name__=='__main__':
    check()
