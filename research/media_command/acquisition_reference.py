"""MC-011A: independently decode an offline acquisition envelope."""
from dataclasses import dataclass
import hashlib
import hmac
import re
import struct

from handoff_reference import Source
from wav_fixture import Plan

MAGIC = b'MC-ACQUIRE-V1\x00'
HEADER = len(MAGIC) + 37


@dataclass(frozen=True)
class Acquisition:
    source_sha256: str
    plan: Plan | Source


def decode_acquisition(data, *, expected_sha256):
    """Verify the source pin and canonical media; return a typed plan only."""
    if type(data) is not bytes or not HEADER + 12 <= len(data) <= HEADER + 4140:
        raise ValueError('envelope size refused')
    if type(expected_sha256) is not str or not re.fullmatch('[0-9a-f]{64}', expected_sha256):
        raise ValueError('trusted source digest required')
    if not data.startswith(MAGIC):
        raise ValueError('unsupported acquisition version')
    kind = data[len(MAGIC):len(MAGIC)+1]
    n = struct.unpack_from('>I', data, len(MAGIC)+1)[0]
    source = data[HEADER:]
    sha = hashlib.sha256(source).digest()
    if n != len(source) or not hmac.compare_digest(data[HEADER-32:HEADER], sha) or not hmac.compare_digest(sha.hex(), expected_sha256):
        raise ValueError('acquisition length or digest mismatch')
    if kind == b'W':
        if not 46 <= n <= 4140:
            raise ValueError('WAV size refused')
        pcm = source[44:]
        header = (b'RIFF' + struct.pack('<I', 36+len(pcm)) + b'WAVEfmt ' +
                  struct.pack('<IHHIIHH', 16, 1, 1, 8000, 16000, 2, 16) +
                  b'data' + struct.pack('<I', len(pcm)))
        if source[:44] != header:
            raise ValueError('noncanonical WAV source')
        plan = Plan(pcm)
    elif kind == b'P':
        if n > 1040:
            raise ValueError('PGM size refused')
        match = re.match(rb'P5\n([1-9][0-9]{0,3}) ([1-9][0-9]{0,3})\n255\n', source)
        if match is None:
            raise ValueError('noncanonical PGM source')
        plan = Source(int(match[1]), int(match[2]), source[match.end():])
        if source != plan.pgm():
            raise ValueError('noncanonical PGM source')
    else:
        raise ValueError('unsupported acquisition format')
    return Acquisition(sha.hex(), plan)
