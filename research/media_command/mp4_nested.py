"""MC-012H: strict movie-box profile for the generated H264/ALAC fixture."""
import hmac
import struct

from mp4_layout import canonical, digest, layout

MAX_MOVIE = 32768
# Exact FFmpeg 7.1.5 fixture user-data payload and self-contained data reference.
UDTA = bytes.fromhex('000000596d657461000000000000002168646c7200000000000000006d6469726170706c0000000000000000000000002c696c737400000024a9746f6f0000001c6461746100000001000000004c61766636312e372e313033')
DREF = bytes.fromhex('00000000000000010000000c75726c2000000001')


def children(data, expected):
    """Consume exactly the expected ordinary boxes; reject unknown/extra siblings."""
    offset, result = 0, []
    for kind in expected:
        if len(data)-offset < 8:
            raise ValueError('nested header missing')
        size, actual = struct.unpack_from('>I4s', data, offset)
        if actual != kind or not 8 <= size <= len(data)-offset:
            raise ValueError('nested box order or size refused')
        result.append(data[offset+8:offset+size])
        offset += size
    if offset != len(data):
        raise ValueError('unexpected nested trailing box or bytes')
    return result


def track(data, video):
    _, edits, media = children(data, (b'tkhd', b'edts', b'mdia'))
    children(edits, (b'elst',))
    _, handler, info = children(media, (b'mdhd', b'hdlr', b'minf'))
    expected = b'\0'*8 + (b'vide' if video else b'soun') + b'\0'*12 + (b'VideoHandler\0' if video else b'SoundHandler\0')
    if handler != expected:
        raise ValueError('handler payload refused')
    _, dinf, table = children(info, (b'vmhd' if video else b'smhd', b'dinf', b'stbl'))
    if children(dinf, (b'dref',))[0] != DREF:
        raise ValueError('external or noncanonical data reference refused')
    stsd, *_ = children(table, (b'stsd', b'stts', b'stss', b'stsc', b'stsz', b'stco') if video else
                               (b'stsd', b'stts', b'stsc', b'stsz', b'stco'))
    if stsd[:8] != b'\0'*7+b'\1':
        raise ValueError('sample description census refused')
    entry = children(stsd[8:], (b'avc1' if video else b'alac',))[0]
    header = 78 if video else 28
    if len(entry) < header or entry[:8] != b'\0'*7+b'\1':
        raise ValueError('sample entry header refused')
    children(entry[header:], (b'avcC', b'pasp', b'btrt') if video else (b'alac', b'btrt'))


def verify_nested(data, *, expected_sha256):
    """Check known nested structure and exact selected metadata, not leaf semantics."""
    boxes = layout(data)
    if type(expected_sha256) is not str or not hmac.compare_digest(digest(data), expected_sha256):
        raise ValueError('artifact pin mismatch')
    _, offset, size = boxes[1]
    if size > MAX_MOVIE:
        raise ValueError('movie box budget exceeded')
    movie = data[offset+8:offset+size]
    _, video, audio, udta = children(movie, (b'mvhd', b'trak', b'trak', b'udta'))
    if udta != UDTA:
        raise ValueError('user data payload refused')
    track(video, True)
    track(audio, False)
    return canonical(dict(schema='mc-mp4-nested-evidence-v1', artifact_sha256=expected_sha256,
                          movie_sha256=digest(movie), movie_bytes=len(movie), track_count=2,
                          nested_profile='FIXTURE_EXACT', leaf_payloads='PARTIAL', packet_content='NOT_CHECKED',
                          publication='HOLD', privacy='PENDING', rights='UNVERIFIED'))
