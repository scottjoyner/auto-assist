import json
import struct
import unittest

from mp4_layout import FTYP, digest
from mp4_nested import UDTA, DREF, MAX_MOVIE, children, verify_nested


def box(kind, payload=b''):
    return struct.pack('>I4s', len(payload)+8, kind)+payload


def track(video):
    handler = b'\0'*8 + (b'vide' if video else b'soun') + b'\0'*12 + (b'VideoHandler\0' if video else b'SoundHandler\0')
    entry = b'\0'*7+b'\1'+b'\0'*(70 if video else 20)
    entry += b''.join(box(k) for k in ((b'avcC',b'pasp',b'btrt') if video else (b'alac',b'btrt')))
    stsd = box(b'stsd',b'\0'*7+b'\1'+box(b'avc1' if video else b'alac',entry))
    table = stsd + b''.join(box(k) for k in ((b'stts',b'stss',b'stsc',b'stsz',b'stco') if video else (b'stts',b'stsc',b'stsz',b'stco')))
    info = box(b'vmhd' if video else b'smhd')+box(b'dinf',box(b'dref',DREF))+box(b'stbl',table)
    media = box(b'mdhd')+box(b'hdlr',handler)+box(b'minf',info)
    return box(b'trak',box(b'tkhd')+box(b'edts',box(b'elst'))+box(b'mdia',media))


def fixture(movie=None):
    if movie is None:
        movie = box(b'mvhd')+track(True)+track(False)+box(b'udta',UDTA)
    return box(b'ftyp',FTYP)+box(b'moov',movie)+box(b'free')+box(b'mdat',b'x')


class NestedTests(unittest.TestCase):
    def check(self,data):
        return json.loads(verify_nested(data,expected_sha256=digest(data)))

    def test_exact_structure_not_clearance(self):
        r = self.check(fixture())
        self.assertEqual((r['track_count'],r['leaf_payloads'],r['publication'],r['privacy'],r['rights']),
                         (2,'PARTIAL','HOLD','PENDING','UNVERIFIED'))

    def test_unknown_nested_boxes(self):
        for kind in (b'pasp',b'btrt',b'elst',b'stco',b'dinf'):
            with self.subTest(kind=kind),self.assertRaises(ValueError):
                self.check(fixture().replace(kind,b'free',1))

    def test_exact_metadata_and_data_reference(self):
        for old,new in ((UDTA,UDTA[:-1]+b'x'),(DREF,DREF[:-1]+b'\0'),(b'VideoHandler',b'PrivateLabel')):
            with self.subTest(old=old[:12]),self.assertRaises(ValueError):
                self.check(fixture().replace(old,new,1))

    def test_missing_extra_swapped_tracks(self):
        for tracks in (track(True),track(False)+track(True),track(True)*3):
            with self.subTest(length=len(tracks)),self.assertRaises(ValueError):
                self.check(fixture(box(b'mvhd')+tracks+box(b'udta',UDTA)))

    def test_bad_sizes_and_trailing(self):
        for raw in (b'x',struct.pack('>I4s',0,b'elst'),struct.pack('>I4s',1,b'elst'),
                    struct.pack('>I4s',9,b'elst'),box(b'elst')+b'x'):
            with self.subTest(raw=raw),self.assertRaises(ValueError):
                children(raw,(b'elst',))

    def test_movie_budget_and_pin(self):
        with self.assertRaisesRegex(ValueError,'budget'):
            self.check(fixture(b'x'*MAX_MOVIE))
        with self.assertRaisesRegex(ValueError,'pin'):
            verify_nested(fixture(),expected_sha256='0'*64)

    def test_sample_entry_reference_and_count(self):
        for kind in (b'avc1',b'alac'):
            with self.subTest(kind=kind),self.assertRaises(ValueError):
                self.check(fixture().replace(kind+b'\0'*7+b'\1',kind+b'\0'*7+b'\2',1))
