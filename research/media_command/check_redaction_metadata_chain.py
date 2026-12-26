"""Real synthetic MP4 redaction -> metadata chain, with no custody or review claims."""
import json
from pathlib import Path
import struct
import subprocess
import tempfile

from metadata_policy import verify_metadata
from narrated_redaction import verify_narrated_redaction
from narration_binding import canonical, digest, GATES, MAX_MEDIA, bounded
from privacy_pixels import Mask, WIDTH, HEIGHT, FRAMES, RAW_BYTES


def run(tool, *args):
    return subprocess.run([tool, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, check=True, timeout=15).stdout


def encode(root, name, video, pcm):
    raw, audio, out = (root / (name + ext) for ext in ('.yuv', '.pcm', '.mp4'))
    raw.write_bytes(video)
    audio.write_bytes(pcm)
    run('ffmpeg', '-nostdin', '-v', 'error', '-f', 'rawvideo', '-pixel_format', 'yuv420p',
        '-video_size', f'{WIDTH}x{HEIGHT}', '-framerate', '10', '-i', str(raw),
        '-f', 's16le', '-ar', '22050', '-ac', '1', '-i', str(audio), '-map', '0:v:0', '-map', '1:a:0',
        '-c:v', 'libx264', '-crf', '0', '-pix_fmt', 'yuv420p', '-threads', '1', '-c:a', 'alac',
        '-map_metadata', '-1', '-map_chapters', '-1', str(out))
    return out


def probe(path):
    return run('ffprobe', '-v', 'error', '-protocol_whitelist', 'file,pipe', '-show_format',
               '-show_streams', '-show_chapters', '-show_programs', '-show_stream_groups', '-of', 'json', str(path))


def decode(path):
    streams = json.loads(probe(path))['streams']
    if len(streams) != 2:
        raise ValueError('fixture stream census')
    v, a = streams
    if (v['codec_name'], v['width'], v['height'], v['pix_fmt'], v['avg_frame_rate'], v['nb_frames']) != (
            'h264', WIDTH, HEIGHT, 'yuv420p', '10/1', str(FRAMES)):
        raise ValueError('fixture video shape')
    if (a['codec_name'], a['sample_rate'], a['channels']) != ('alac', '22050', 1):
        raise ValueError('fixture audio shape')
    common = ('-nostdin', '-v', 'error', '-xerror', '-threads', '1', '-protocol_whitelist', 'file,pipe', '-i', str(path))
    video = run('ffmpeg', *common, '-map', '0:v:0', '-f', 'rawvideo', '-pix_fmt', 'yuv420p', '-threads', '1', 'pipe:1')
    pcm = run('ffmpeg', *common, '-map', '0:a:0', '-f', 's16le', 'pipe:1')
    if len(video) != RAW_BYTES or len(pcm) != 88200:
        raise ValueError('fixture decoded length')
    return video, digest(pcm)


def redact(root, source, name, color):
    out = root / (name + '.mp4')
    run('ffmpeg', '-nostdin', '-v', 'error', '-xerror', '-threads', '1', '-filter_threads', '1',
        '-protocol_whitelist', 'file,pipe', '-i', str(source), '-map', '0:v:0', '-map', '0:a:0',
        '-vf', f'drawbox=x=8:y=10:w=16:h=12:color={color}:t=fill', '-c:v', 'libx264', '-crf', '0',
        '-pix_fmt', 'yuv420p', '-threads', '1', '-c:a', 'copy', '-map_metadata', '-1', '-map_chapters', '-1', str(out))
    return out


def refuse(name, reason, action):
    try:
        action()
    except ValueError as exc:
        if reason not in str(exc):
            raise RuntimeError(f'{name}: unexpected refusal {exc}') from exc
        print(f'{name}: refused ({exc})')
    else:
        raise RuntimeError(f'{name}: unexpectedly accepted')


def main():
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        video = run('ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                    f'testsrc2=size={WIDTH}x{HEIGHT}:rate=10', '-frames:v', str(FRAMES),
                    '-pix_fmt', 'yuv420p', '-threads', '1', '-f', 'rawvideo', 'pipe:1')
        pcm = b''.join(struct.pack('<h', (i % 100 - 50) * 100) for i in range(44100))
        captions = b'WEBVTT\n\n00:00:00.000 --> 00:00:02.000\nSynthetic tone.\n'
        original = encode(root, 'original', video, pcm)
        if decode(original) != (video, digest(pcm)):
            raise RuntimeError('lossless source encoding mismatch')
        source = bounded(original.read_bytes(), MAX_MEDIA)
        parent = canonical(dict(schema='mc-narrated-candidate-v1', candidate_id=digest(video),
            artifact_sha256=digest(source), captions_sha256=digest(captions), pcm_sha256=digest(pcm), **GATES))
        parent_pin = digest(parent)
        mask = Mask(8, 10, 16, 12)
        paths = {source: original}

        def check(path, caption_bytes=captions):
            data = bounded(path.read_bytes(), MAX_MEDIA)
            paths[data] = path
            return verify_narrated_redaction(parent, source, data, caption_bytes, mask,
                expected_candidate_sha256=parent_pin, expected_mask_sha256=digest(mask.body(parent_pin)),
                expected_derivative_sha256=digest(data), decode_mux=lambda raw: decode(paths[raw]))

        def metadata(evidence, path):
            data = path.read_bytes()
            return verify_metadata(evidence, data, expected_redaction_sha256=digest(evidence),
                probe=lambda raw: probe(paths[raw]))

        clean = redact(root, original, 'clean', 'black')
        evidence = check(clean)
        observation = metadata(evidence, clean)
        red, meta = json.loads(evidence), json.loads(observation)
        if (meta['redaction_evidence_sha256'], meta['artifact_sha256'], meta['candidate_id']) != (
                digest(evidence), red['derivative_sha256'], red['derivative_candidate_id']):
            raise RuntimeError('cross-stage evidence binding mismatch')
        if any(obj[k] != value for obj in (red, meta) for k, value in GATES.items()):
            raise RuntimeError('fixture gate escalation')
        print(f'clean: source={digest(source)} derivative={digest(clean.read_bytes())} bytes={clean.stat().st_size}')
        print(f'redaction={digest(evidence)} metadata={digest(observation)} pcm={digest(pcm)}')
        print(f'frames={FRAMES} decoded_video_bytes={len(video)} pcm_samples={len(pcm)//2}')

        white = redact(root, original, 'white', 'white')
        refuse('wrong-mask', 'masked pixel', lambda: check(white))
        changed_audio = encode(root, 'alternate', video, b'\0' * len(pcm))
        silent = redact(root, changed_audio, 'silent', 'black')
        refuse('wrong-audio', 'audio binding', lambda: check(silent))
        tagged = root / 'tagged.mp4'
        run('ffmpeg', '-nostdin', '-v', 'error', '-i', str(clean), '-map', '0:v:0', '-map', '0:a:0',
            '-c', 'copy', '-metadata', 'location=+00.0000+000.0000/', str(tagged))
        tagged_evidence = check(tagged)
        if decode(tagged) != decode(clean) or digest(tagged_evidence) == digest(evidence):
            raise RuntimeError('metadata-only mutation control invalid')
        print(f'tagged: exact decoded media preserved; artifact={digest(tagged.read_bytes())} redaction={digest(tagged_evidence)}')
        refuse('fresh-redaction-tagged-metadata', 'metadata tag', lambda: metadata(tagged_evidence, tagged))
        refuse('stale-redaction-pin', 'digest mismatch', lambda: metadata(evidence, tagged))
        refuse('changed-captions', 'digest mismatch', lambda: check(clean, captions + b'changed'))
        print('1/1 clean chain accepted; 5/5 negative controls refused; HOLD/PENDING/UNVERIFIED')


if __name__ == '__main__':
    main()
