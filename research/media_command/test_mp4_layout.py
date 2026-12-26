import json
import struct
import unittest
from unittest.mock import Mock

from mp4_layout import FTYP, MAX_MEDIA, MAX_PACKETS, digest, layout, verify_layout


def box(kind, payload=b''):
    return struct.pack('>I4s', len(payload)+8, kind) + payload


class LayoutTests(unittest.TestCase):
    def setUp(self):
        self.prefix = box(b'ftyp', FTYP) + box(b'moov', b'fixture') + box(b'free')
        self.media = self.prefix + box(b'mdat', b'abcdefghij')
        start = len(self.prefix)+8
        self.rows = ((0,start,6),(1,start+6,4))
        self.probe = Mock(return_value=self.rows)

    def check(self, data=None, **kw):
        data = self.media if data is None else data
        return json.loads(verify_layout(data, **(dict(expected_sha256=digest(data), packet_probe=self.probe)|kw)))

    def test_exact_coverage_and_order_invariance(self):
        result = self.check()
        self.assertEqual((result['packet_count'],result['covered_media_bytes']), (2,10))
        self.assertEqual(result['artifact_sha256'],digest(self.media))
        self.assertEqual((result['publication'],result['privacy'],result['rights']),('HOLD','PENDING','UNVERIFIED'))
        self.assertEqual(result,self.check(packet_probe=lambda _: self.rows[::-1]))
        self.probe.assert_called_once_with(self.media)

    def test_bad_pin_before_probe(self):
        for pin in ('0'*64, 'X'*64, None):
            with self.subTest(pin=pin), self.assertRaises(ValueError):
                self.check(expected_sha256=pin)
        self.probe.assert_not_called()

    def test_extra_boxes_and_trailing_bytes(self):
        for extra in (b'x', box(b'free',b'fixture'),box(b'uuid',b'x'*16),box(b'moov',b'x')):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.check(self.media+extra)
        self.probe.assert_not_called()

    def test_nonempty_free_and_brand_refused(self):
        for data in (box(b'ftyp',FTYP)+box(b'moov',b'x')+box(b'free',b'\0')+box(b'mdat',b'x'),
                     box(b'ftyp',FTYP+b'x')+self.media[len(box(b'ftyp',FTYP)):]):
            with self.subTest(size=len(data)),self.assertRaises(ValueError):
                self.check(data)
        self.probe.assert_not_called()

    def test_malformed_or_unbounded_boxes(self):
        for data in (b'', self.media[:-1], self.media[:5], b'x'*(MAX_MEDIA+1),
                     struct.pack('>I',0)+self.media[4:],struct.pack('>I',1)+self.media[4:],
                     struct.pack('>I',7)+self.media[4:], self.prefix+box(b'mdat')):
            with self.subTest(size=len(data)),self.assertRaises(ValueError):
                layout(data)

    def test_gaps_overlaps_and_unused_tail(self):
        a,b = self.rows
        for rows in ((a,(1,b[1]+1,b[2]-1)),(a,(1,b[1]-1,b[2]+1)),(a,(1,b[1],b[2]-1)),(a,a)):
            with self.subTest(rows=rows),self.assertRaises(ValueError):
                self.check(packet_probe=lambda _:rows)
        with self.assertRaisesRegex(ValueError,'incomplete media coverage'):
            self.check(self.prefix+box(b'mdat',b'abcdefghijTAIL'))

    def test_packet_type_range_and_census_bounds(self):
        a,b = self.rows
        for rows in ((), [a,b], (a,b)*(MAX_PACKETS//2+1), (a,(2,b[1],b[2])),
                     (a,(True,b[1],b[2])), (a,(1,b[1],0)),(a,(1,b[1],999)),(a,(0,b[1],b[2])),
                     (a,(1,str(b[1]),b[2])), (a,(1,0,b[2]))):
            with self.subTest(rows=str(rows)[:100]),self.assertRaises(ValueError):
                self.check(packet_probe=lambda _:rows)
