import json
import unittest
from unittest.mock import Mock

from narration_binding import canonical, digest
from narrated_redaction import verify_narrated_redaction
from privacy_pixels import Mask, WIDTH, HEIGHT, FRAMES


class RedactionTests(unittest.TestCase):
    def setUp(self):
        self.mask = Mask(8,10,16,12)
        self.original, self.derivative = b'original mux', b'redacted mux'
        self.captions = b'WEBVTT\n\nfixture'
        self.pcm = digest(b'pcm')
        planes = []
        before = []
        for scale, source, fill in ((1,70,16),(2,90,128),(2,180,128)):
            w,h = WIDTH//scale,HEIGHT//scale
            before.append(bytes([source])*(w*h))
            planes.append(bytes(fill if 8//scale <= x < 24//scale and 10//scale <= y < 22//scale else source
                                for y in range(h) for x in range(w)))
        self.before,self.after = b''.join(before)*FRAMES,b''.join(planes)*FRAMES
        self.candidate = canonical(dict(schema='mc-narrated-candidate-v1',candidate_id=digest(self.before),
            artifact_sha256=digest(self.original),captions_sha256=digest(self.captions),pcm_sha256=self.pcm,
            publication='HOLD',privacy='PENDING',rights='UNVERIFIED'))
        self.pin = digest(self.candidate)
        self.decoder = Mock(side_effect={self.original:(self.before,self.pcm),self.derivative:(self.after,self.pcm)}.__getitem__)

    def check(self, **kw):
        args = dict(candidate=self.candidate,original=self.original,derivative=self.derivative,captions=self.captions,
                    mask=self.mask,expected_candidate_sha256=self.pin,expected_mask_sha256=digest(self.mask.body(self.pin)),
                    expected_derivative_sha256=digest(self.derivative),decode_mux=self.decoder)
        return json.loads(verify_narrated_redaction(**(args|kw)))

    def test_exact_new_identity_and_hold(self):
        result = self.check()
        self.assertEqual(result['original_candidate_id'],digest(self.before))
        self.assertEqual(result['derivative_candidate_id'],digest(self.after))
        self.assertEqual(result['pcm_sha256'],self.pcm)
        self.assertEqual((result['editorial'],result['publication'],result['privacy'],result['rights']),
                         ('FRESH_REVIEW_REQUIRED','HOLD','PENDING','UNVERIFIED'))
        self.assertEqual(self.decoder.call_count,2)

    def test_wrong_pins_before_decode(self):
        for kw in (dict(expected_candidate_sha256='0'*64),dict(expected_mask_sha256='0'*64),
                   dict(expected_derivative_sha256='0'*64),dict(captions=b'wrong'),dict(original=b'wrong'),
                   dict(derivative=self.original,expected_derivative_sha256=digest(self.original))):
            with self.subTest(kw=kw),self.assertRaises(ValueError):
                self.check(**kw)
        self.decoder.assert_not_called()

    def test_original_pixels_bound_to_candidate(self):
        self.decoder.side_effect = lambda _: (self.after,self.pcm)
        with self.assertRaisesRegex(ValueError,'original pixel identity'):
            self.check()
        self.assertEqual(self.decoder.call_count,1)

    def test_audio_mismatch_either_mux(self):
        for wrong in (self.original,self.derivative):
            def decode(media):
                return (self.before if media==self.original else self.after,'0'*64 if media==wrong else self.pcm)
            with self.subTest(wrong=wrong),self.assertRaisesRegex(ValueError,'audio binding'):
                self.check(decode_mux=decode)

    def test_visual_leak_or_outside_change(self):
        for after in (self.before,bytes([self.after[0]^1])+self.after[1:]):
            with self.subTest(after=after[0]),self.assertRaises(ValueError):
                self.check(decode_mux=lambda media:(self.before if media==self.original else after,self.pcm))

    def test_invalid_decoder_result(self):
        for result in (None,(b'x',self.pcm),(self.before,True),[self.before,self.pcm]):
            with self.subTest(kind=type(result)),self.assertRaises(ValueError):
                self.check(decode_mux=lambda _:result)
