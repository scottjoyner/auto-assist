"""MC-012G: bounded fast-start MP4 layout and demux packet coverage fixture."""
import hashlib
import hmac
import json
import re
import struct

MAX_MEDIA = 2 * 1024 * 1024
MAX_PACKETS = 128
TYPES = (b'ftyp', b'moov', b'free', b'mdat')
FTYP = b'isom\x00\x00\x02\x00isomiso2avc1mp41'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('ascii')


def layout(data):
    """Only the exact generated fast-start profile, not a general ISO BMFF parser."""
    if type(data) is not bytes or not 1 <= len(data) <= MAX_MEDIA:
        raise ValueError('MP4 byte bounds')
    offset, boxes = 0, []
    for expected in TYPES:
        if len(data) - offset < 8:
            raise ValueError('truncated box header')
        size, kind = struct.unpack_from('>I4s', data, offset)
        if kind != expected or not 8 <= size <= len(data) - offset:
            raise ValueError('box type or size refused')
        if kind == b'ftyp' and data[offset+8:offset+size] != FTYP:
            raise ValueError('unexpected file type profile')
        if kind == b'free' and size != 8:
            raise ValueError('nonempty free box refused')
        if kind in (b'moov', b'mdat') and size == 8:
            raise ValueError('empty required box')
        boxes.append((kind.decode('ascii'), offset, size))
        offset += size
    if offset != len(data):
        raise ValueError('trailing box or data refused')
    return tuple(boxes)


def verify_layout(data, *, expected_sha256, packet_probe):
    """Verify retained artifact pin and exact demux ranges covering mdat payload.

    packet_probe is trusted policy: returns complete tuple of (stream, pos, size)
    for this immutable artifact. Not a nested box parser or packet-content audit.
    No metadata/rights clearance or publication transition is possible.
    """
    boxes = layout(data)
    if (type(expected_sha256) is not str or not re.fullmatch('[0-9a-f]{64}', expected_sha256) or
            not hmac.compare_digest(digest(data), expected_sha256)):
        raise ValueError('artifact pin mismatch')
    rows = packet_probe(data)
    if type(rows) is not tuple or not 2 <= len(rows) <= MAX_PACKETS:
        raise ValueError('packet census bounds')
    _, offset, size = boxes[-1]
    end = offset + size
    for row in rows:
        if (type(row) is not tuple or len(row) != 3 or any(type(v) is not int for v in row) or
                row[0] not in (0, 1) or not offset+8 <= row[1] < end or not 1 <= row[2] <= end-row[1]):
            raise ValueError('packet range refused')
    ordered = sorted(rows, key=lambda row: row[1])
    cursor = offset + 8
    for stream, pos, length in ordered:
        if pos != cursor:
            raise ValueError('packet overlap or uncovered media bytes')
        cursor += length
    if cursor != end or {r[0] for r in rows} != {0, 1}:
        raise ValueError('incomplete media coverage or stream census')
    return canonical(dict(schema='mc-mp4-layout-evidence-v1', artifact_sha256=expected_sha256,
                          boxes=[dict(type=k, offset=o, size=n) for k,o,n in boxes],
                          packet_count=len(rows), packet_census_sha256=digest(canonical(ordered)),
                          covered_media_bytes=size-8, layout_check='FIXTURE_EXACT',
                          nested_boxes='NOT_CHECKED', packet_content='NOT_CHECKED',
                          publication='HOLD', privacy='PENDING', rights='UNVERIFIED'))
