import copy
import json
import unittest
from unittest.mock import Mock

from metadata_policy import inspect_report, verify_metadata, FORMAT_TAGS, VIDEO_TAGS, AUDIO_TAGS, MAX_PROBE
from narration_binding import canonical, digest, GATES


def report():
    return dict(format=dict(format_name='mov,mp4,m4a,3gp,3g2,mj2',nb_streams=2,tags=FORMAT_TAGS.copy()),
                streams=[dict(index=i,codec_type=t,codec_name=c,tags=tags.copy(),
                              disposition=dict(default=1,attached_pic=0))
                         for i,(t,c,tags) in enumerate((('video','h264',VIDEO_TAGS),('audio','alac',AUDIO_TAGS)))],
                chapters=[],programs=[],stream_groups=[])


class MetadataTests(unittest.TestCase):
    def setUp(self):
        self.artifact = b'synthetic mux'
        self.redaction = canonical(dict(schema='mc-narrated-redaction-v1',derivative_candidate_id=digest(b'pixels'),
            derivative_sha256=digest(self.artifact),metadata_check='NOT_CHECKED',editorial='FRESH_REVIEW_REQUIRED',**GATES))
        self.probe = Mock(return_value=canonical(report()))

    def check(self, **kw):
        args = dict(redaction=self.redaction,derivative=self.artifact,expected_redaction_sha256=digest(self.redaction),probe=self.probe)
        return json.loads(verify_metadata(**(args|kw)))

    def test_clean_and_exact_pin(self):
        result=self.check()
        self.assertEqual(result['artifact_sha256'],digest(self.artifact))
        self.assertEqual(result['metadata_check'],'FIXTURE_PROBE_ALLOWLIST')
        self.assertEqual({k:result[k] for k in GATES},GATES)
        self.probe.assert_called_once_with(self.artifact)

    def test_bad_pin_or_gate_before_probe(self):
        bad=canonical(json.loads(self.redaction)|{'publication':'OPEN'})
        for kw in (dict(derivative=b'other'),dict(expected_redaction_sha256='0'*64),
                   dict(redaction=bad,expected_redaction_sha256=digest(bad))):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.check(**kw)
        self.probe.assert_not_called()

    def test_location_and_custom_metadata(self):
        for key in ('location','com.apple.quicktime.location.ISO6709','comment','creation_time','title','artist','LOCATION'):
            for where in (0,1,2):
                r=report(); obj=[r['format'],*r['streams']][where]; obj['tags'][key]='synthetic marker'
                with self.subTest(key=key,where=where),self.assertRaisesRegex(ValueError,'metadata tag'):
                    inspect_report(canonical(r))

    def test_allowed_key_cannot_hide_arbitrary_value(self):
        for where,key in ((0,'encoder'),(1,'handler_name'),(2,'language')):
            r=report(); [r['format'],*r['streams']][where]['tags'][key]='private marker'
            with self.subTest(key=key),self.assertRaises(ValueError):
                inspect_report(canonical(r))

    def test_extra_stream_or_attachment(self):
        r=report(); r['streams'].append(dict(index=2,codec_type='attachment')); r['format']['nb_streams']=3
        with self.assertRaises(ValueError): inspect_report(canonical(r))
        for field in ('attached_pic','metadata','captions','timed_thumbnails'):
            r=report(); r['streams'][0]['disposition'][field]=1
            with self.subTest(field=field),self.assertRaises(ValueError): inspect_report(canonical(r))

    def test_chapters_groups_and_side_data(self):
        for section in ('chapters','programs','stream_groups'):
            r=report(); r[section]=[{}]
            with self.subTest(section=section),self.assertRaises(ValueError): inspect_report(canonical(r))
        for where in (0,1,2):
            r=report(); [r['format'],*r['streams']][where]['side_data_list']=[{'side_data_type':'Display Matrix'}]
            with self.subTest(where=where),self.assertRaises(ValueError): inspect_report(canonical(r))

    def test_missing_sections_invalid_json_duplicate_and_bounds(self):
        r=report(); del r['chapters']
        for raw in (canonical(r), b'{', b'{"format":{},"format":{}}', b'x'*(MAX_PROBE+1), bytearray(canonical(report()))):
            with self.subTest(kind=type(raw),size=len(raw)),self.assertRaises(ValueError): inspect_report(raw)

    def test_wrong_stream_codec_and_order(self):
        for change in (dict(codec_name='aac'),dict(codec_type='subtitle'),dict(index=True)):
            r=report(); r['streams'][0].update(change)
            with self.subTest(change=change),self.assertRaises(ValueError): inspect_report(canonical(r))
