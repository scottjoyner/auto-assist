from dataclasses import replace
import json
from unittest import TestCase
from unittest.mock import Mock

from occurrence_witness import Witness, sign, verify_witnessed_package
from review_reconciliation import MAX_OCCURRENCES
from video_preview_reference import canonical, digest
from test_video_catalog_reference import CatalogTests, KEY, review, decode

ISSUER_KEY = bytes(reversed(range(32)))


class WitnessTests(TestCase):
    def setUp(self):
        # Reuse the actual authenticated SQLite/archive fixture, not a mocked verifier.
        fixture = CatalogTests('test_aliases_and_thumbnails')
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.history, self.catalog = fixture.archive, fixture.catalog
        c = json.loads(self.catalog)
        by_source = {s['source_sha256']:s for s in c['sources']}
        self.occurrences = tuple((f'item-{i}', pin) for i,pin in enumerate(fixture.pins + fixture.pins[:1]))
        entries = []
        for candidate in c['candidates']:
            lineage = []
            for pin in candidate['source_aliases']:
                s = by_source[pin]
                lineage.append(dict(source_sha256=pin, manifest_sha256=s['manifest_sha256'],
                                    artifact_sha256=s['artifact_sha256'], occurrences=sum(p==pin for _,p in self.occurrences)))
            entries.append(dict(decoded_sha256=candidate['candidate_id'], representative=lineage[0],
                                lineage=lineage, technical='FIXTURE_PASS', privacy='PENDING',
                                rights='UNVERIFIED', publication='HOLD'))
        self.queue = canonical(dict(schema='mc-review-queue-v1', inputs=4, unique_decoded=2,
                                    duplicates=2, publication='HOLD', entries=entries))
        self.witness = Witness('acquisition-a', 'batch-001', digest(self.history), digest(self.queue),
                               digest(self.catalog), self.occurrences)
        self.pin = digest(self.witness.canonical())
        self.sig = sign(self.witness, ISSUER_KEY)

    def check(self, witness=None, signature=None, **kw):
        policy = dict(expected_issuer='acquisition-a', expected_context='batch-001',
                      expected_witness_sha256=self.pin, key_for_issuer=lambda _: ISSUER_KEY,
                      key_for_worker=lambda _: KEY, review=review, decode_frames=decode)
        return verify_witnessed_package(self.history, self.queue, self.catalog,
                                        self.witness if witness is None else witness,
                                        self.sig if signature is None else signature, **(policy | kw))

    def test_signed_package_and_order_invariance(self):
        a = self.check()
        self.assertEqual(a, self.check(witness=replace(self.witness, occurrences=self.occurrences[::-1])))
        m = json.loads(a.manifest)
        self.assertEqual((m['publication'], m['rights'], m['witness_sha256']), ('HOLD', 'UNVERIFIED', self.pin))
        self.assertEqual(m['package_sha256'], digest(a.package_manifest))
        self.assertEqual(len(a.thumbnails), 3)
        self.assertEqual(sum(x['count'] for x in json.loads(a.package_manifest)['occurrences']), 4)

    def test_scope_key_pin_and_signature_fail_before_oracles(self):
        no = Mock(side_effect=AssertionError('media oracle ran'))
        for kw in (dict(expected_context='batch-002'), dict(expected_issuer='other'),
                   dict(expected_witness_sha256='0'*64), dict(key_for_issuer=lambda _: KEY),
                   dict(signature=b'x'*32), dict(signature=bytearray(self.sig))):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.check(review=no, decode_frames=no, **kw)
        no.assert_not_called()

    def test_duplicate_or_invalid_occurrence_identity(self):
        for entries in (self.occurrences + self.occurrences[:1], (), self.occurrences*(MAX_OCCURRENCES+1),
                        (('bad id', self.occurrences[0][1]),), (('ok', 'X'*64),),
                        ([self.occurrences[0][0], self.occurrences[0][1]],)):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                sign(replace(self.witness, occurrences=entries), ISSUER_KEY)

    def test_valid_alternate_witness_cannot_replace_pinned_one(self):
        changed = replace(self.witness, occurrences=(('new-id', self.occurrences[0][1]),)+self.occurrences[1:])
        with self.assertRaisesRegex(ValueError, 'pin mismatch'):
            self.check(witness=changed, signature=sign(changed, ISSUER_KEY))

    def test_signed_wrong_source_multiplicity_rejected(self):
        wrong = replace(self.witness, occurrences=self.occurrences[:-1])
        with self.assertRaisesRegex(ValueError, 'lineage'):
            self.check(witness=wrong, signature=sign(wrong, ISSUER_KEY),
                       expected_witness_sha256=digest(wrong.canonical()), decode_frames=lambda _: self.fail('thumbnail ran'))

    def test_signed_wrong_view_pin_rejected_before_media(self):
        wrong = replace(self.witness, catalog_sha256='0'*64)
        no = Mock(side_effect=AssertionError('media oracle ran'))
        with self.assertRaisesRegex(ValueError, 'view pin'):
            self.check(witness=wrong, signature=sign(wrong, ISSUER_KEY),
                       expected_witness_sha256=digest(wrong.canonical()), review=no, decode_frames=no)
        no.assert_not_called()

    def test_key_resolver_receives_expected_issuer_only(self):
        resolver = Mock(return_value=ISSUER_KEY)
        self.check(key_for_issuer=resolver)
        resolver.assert_called_once_with('acquisition-a')
