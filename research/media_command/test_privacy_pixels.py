import json
import unittest
from unittest.mock import Mock

from narration_binding import canonical, digest
from privacy_pixels import Mask, verify_pixels, verify_redaction, WIDTH, HEIGHT, FRAMES, FRAME_BYTES, RAW_BYTES


def fixture(mask):
    # Independent per-plane byte construction. All source pixels differ from fill.
    before_frame = bytes([70])*(WIDTH*HEIGHT) + bytes([90])*(WIDTH*HEIGHT//4) + bytes([180])*(WIDTH*HEIGHT//4)
    planes = []
    for scale, original, fill in ((1,70,16),(2,90,128),(2,180,128)):
        w,h = WIDTH//scale, HEIGHT//scale
        planes.append(bytes(fill if mask.x//scale <= x < (mask.x+mask.width)//scale and
                            mask.y//scale <= y < (mask.y+mask.height)//scale else original
                            for y in range(h) for x in range(w)))
    return before_frame*FRAMES, b''.join(planes)*FRAMES


class PrivacyTests(unittest.TestCase):
    def setUp(self):
        self.mask = Mask(10,12,20,24)
        self.before,self.after = fixture(self.mask)
        self.original,self.redacted = b'original fixture',b'redacted fixture'
        self.evidence = canonical(dict(schema='mc-narrated-candidate-v1',candidate_id=digest(b'candidate'),
            artifact_sha256=digest(self.original),publication='HOLD',privacy='PENDING',rights='UNVERIFIED'))
        self.pin = digest(self.evidence)
        self.decoder = Mock(side_effect={self.original:self.before,self.redacted:self.after}.__getitem__)

    def check(self, **kw):
        args = dict(candidate_evidence=self.evidence,original=self.original,redacted=self.redacted,mask=self.mask,
                    expected_candidate_sha256=self.pin,expected_mask_sha256=digest(self.mask.body(self.pin)),
                    expected_redacted_sha256=digest(self.redacted),decode_frames=self.decoder)
        return verify_redaction(**(args|kw))

    def test_exact_evidence_and_hold(self):
        obj = json.loads(self.check())
        self.assertEqual(obj['redacted_pixels_sha256'],digest(self.after))
        self.assertEqual(obj['visual_check'],'FIXTURE_EXACT')
        self.assertEqual((obj['publication'],obj['privacy'],obj['rights']),('HOLD','PENDING','UNVERIFIED'))
        self.assertEqual(obj['audio_check'],'NOT_CHECKED')
        self.assertEqual(self.decoder.call_count,2)

    def test_pin_or_mask_mismatch_before_decode(self):
        for args in (dict(expected_candidate_sha256='0'*64),dict(expected_redacted_sha256='0'*64),
                     dict(expected_mask_sha256='0'*64),dict(original=b'wrong'),dict(mask=Mask(0,0,2,2))):
            with self.subTest(args=args),self.assertRaises(ValueError):
                self.check(**args)
        self.decoder.assert_not_called()

    def test_invalid_geometry(self):
        for m in (Mask(1,0,2,2),Mask(-2,0,2,2),Mask(0,0,0,2),Mask(106,0,4,2),Mask(0,190,2,4),Mask(True,0,2,2)):
            with self.subTest(m=m),self.assertRaises(ValueError):
                m.body(self.pin)

    def test_unmasked_and_final_frame_luma_leak(self):
        with self.assertRaisesRegex(ValueError,'masked pixel'):
            verify_pixels(self.before,self.before,self.mask)
        i=(FRAMES-1)*FRAME_BYTES+12*WIDTH+10
        bad=self.after[:i]+b'\x46'+self.after[i+1:]
        with self.assertRaisesRegex(ValueError,'masked pixel'):
            verify_pixels(self.before,bad,self.mask)

    def test_chroma_leaks_both_planes(self):
        for offset in (WIDTH*HEIGHT,WIDTH*HEIGHT*5//4):
            i=offset+6*(WIDTH//2)+5
            bad=self.after[:i]+b'\x5a'+self.after[i+1:]
            with self.subTest(offset=offset),self.assertRaisesRegex(ValueError,'masked pixel'):
                verify_pixels(self.before,bad,self.mask)

    def test_outside_change_refused(self):
        for i in (0,WIDTH*HEIGHT,FRAME_BYTES-1,RAW_BYTES-1):
            bad=self.after[:i]+bytes([self.after[i]^1])+self.after[i+1:]
            with self.subTest(i=i),self.assertRaisesRegex(ValueError,'outside pixel'):
                verify_pixels(self.before,bad,self.mask)

    def test_decoded_bounds(self):
        for raw in (self.after[:-1],self.after+b'x',bytearray(self.after)):
            with self.subTest(raw=type(raw)),self.assertRaisesRegex(ValueError,'frame bounds'):
                verify_pixels(self.before,raw,self.mask)

    def test_rehashed_approval_refused(self):
        obj=json.loads(self.evidence);obj['privacy']='PASS'
        bad=canonical(obj)
        with self.assertRaises(ValueError):
            self.check(candidate_evidence=bad,expected_candidate_sha256=digest(bad))
        self.decoder.assert_not_called()
