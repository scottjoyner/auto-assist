"""MC-012C: exact fixed-region visual redaction evidence, not privacy clearance."""
from dataclasses import dataclass

from narration_binding import bounded, canonical, digest, gates, match, pin, record, MAX_MEDIA

WIDTH, HEIGHT, FRAMES = 108, 192, 20
FRAME_BYTES = WIDTH * HEIGHT * 3 // 2
RAW_BYTES = FRAME_BYTES * FRAMES


@dataclass(frozen=True)
class Mask:
    x: int
    y: int
    width: int
    height: int

    def body(self, candidate_pin):
        """One chroma-aligned rectangle across all frames; limited-range black."""
        if any(type(n) is not int or n % 2 for n in (self.x, self.y, self.width, self.height)):
            raise ValueError('mask must use even integer coordinates')
        if (self.x < 0 or self.y < 0 or self.width <= 0 or self.height <= 0 or
                self.x + self.width > WIDTH or self.y + self.height > HEIGHT):
            raise ValueError('mask outside fixture bounds')
        return canonical(dict(schema='mc-fixed-visual-mask-v1', candidate_evidence_sha256=pin(candidate_pin),
                              x=self.x, y=self.y, width=self.width, height=self.height,
                              frames=FRAMES, pixel_format='yuv420p', fill=[16, 128, 128], publication='HOLD'))


def verify_pixels(original, redacted, mask):
    """Compare every decoded sample, including chroma; preserve all outside pixels."""
    if type(mask) is not Mask:
        raise ValueError('typed mask required')
    mask.body('0'*64)
    if any(type(raw) is not bytes or len(raw) != RAW_BYTES for raw in (original, redacted)):
        raise ValueError('decoded frame bounds')
    luma = WIDTH * HEIGHT
    for frame in range(FRAMES):
        base = frame * FRAME_BYTES
        for offset, scale, fill in ((0, 1, 16), (luma, 2, 128), (luma + luma//4, 2, 128)):
            stride = WIDTH//scale
            left, right = mask.x//scale, (mask.x+mask.width)//scale
            for row in range(HEIGHT//scale):
                start = base + offset + row*stride
                a = original[start:start+stride]
                b = redacted[start:start+stride]
                if mask.y//scale <= row < (mask.y+mask.height)//scale:
                    if b[left:right] != bytes([fill])*(right-left):
                        raise ValueError('masked pixel mismatch')
                    if a[:left] != b[:left] or a[right:] != b[right:]:
                        raise ValueError('outside pixel changed')
                elif a != b:
                    raise ValueError('outside pixel changed')


def verify_redaction(candidate_evidence, original, redacted, mask, *, expected_candidate_sha256,
                     expected_mask_sha256, expected_redacted_sha256, decode_frames):
    """Bind pinned source derivative and mask to exact independently decoded visual evidence.

    Caller must supply trusted verified candidate evidence and independently retained
    pins, plus a decoder enforcing the exact 20-frame YUV420P geometry. Audio,
    metadata, hidden streams, detection coverage and rights are NOT verified.
    No publication or privacy clearance, even if every masked pixel is correct.
    """
    match(bounded(candidate_evidence, 32768), expected_candidate_sha256)
    obj = record(candidate_evidence, 'mc-narrated-candidate-v1')
    gates(obj)
    candidate = pin(obj.get('candidate_id'))
    for media in (original, redacted):
        bounded(media, MAX_MEDIA)
    match(original, obj.get('artifact_sha256'))
    match(redacted, expected_redacted_sha256)
    if type(mask) is not Mask:
        raise ValueError('typed mask required')
    match(mask.body(expected_candidate_sha256), expected_mask_sha256)
    before, after = decode_frames(original), decode_frames(redacted)
    verify_pixels(before, after, mask)
    return canonical(dict(schema='mc-visual-redaction-evidence-v1', candidate_id=candidate,
                          candidate_evidence_sha256=expected_candidate_sha256,
                          original_sha256=digest(original), redacted_sha256=expected_redacted_sha256,
                          mask_sha256=expected_mask_sha256, original_pixels_sha256=digest(before),
                          redacted_pixels_sha256=digest(after), frames=FRAMES,
                          visual_check='FIXTURE_EXACT', audio_check='NOT_CHECKED',
                          metadata_check='NOT_CHECKED', coverage_check='NOT_CHECKED',
                          publication='HOLD', privacy='PENDING', rights='UNVERIFIED'))
