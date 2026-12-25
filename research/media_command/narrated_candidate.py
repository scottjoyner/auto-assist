"""MC-012A: bind scripted narration evidence to a witnessed video candidate."""
from dataclasses import dataclass
import hmac
import json

from occurrence_witness import verify_witnessed_package
from narration_binding import bind_narration
from video_preview_reference import canonical, check_digest, digest, MAX_MEDIA

RATE = 22050
SCRIPT = ('Hello.', 'Goodbye.')
MAX_MANIFEST = 4096


def plan(segments):
    """Independent fixed-script timing oracle; does not infer speech from PCM."""
    if (type(segments) is not tuple or len(segments) != 2 or
            any(type(s) is not bytes or not 2 <= len(s) <= RATE*2 or len(s)%2 or not any(s) for s in segments)):
        raise ValueError('invalid narration segments')
    cues = [dict(start_ms=i*1000, end_ms=i*1000+(len(s)//2*1000+RATE-1)//RATE,
                 text=text, segment_sha256=digest(s)) for i,(s,text) in enumerate(zip(segments,SCRIPT,strict=True))]
    pcm = b''.join(s.ljust(RATE*2,b'\0') for s in segments)
    body = canonical(dict(schema='mc-narration-plan-v1', sample_rate=RATE, samples=RATE*2,
                          pcm_sha256=digest(pcm), cues=cues))
    def stamp(ms):
        return f'00:00:{ms//1000:02d}.{ms%1000:03d}'
    captions = ('WEBVTT\n\n'+''.join(f"{i}\n{stamp(c['start_ms'])} --> {stamp(c['end_ms'])}\n{c['text']}\n\n"
                                  for i,c in enumerate(cues,1))).encode('ascii')
    return body, captions


@dataclass(frozen=True)
class NarratedEvidence:
    manifest: bytes


def verify_candidate(history, queue, catalog, witness, signature, *, candidate_id,
                     preview, segments, artifact, captions, narration_manifest,
                     expected_plan_sha256, verify_mux, **witness_policy):
    """Bind exact representative preview, trusted plan and decoded mux to custody.

    verify_mux is trusted coordinator policy, not a worker assertion. It must
    independently verify the video pixels, audio samples, stream timing and cues.
    No rendering, speech inference, publication or rights/privacy clearance.
    """
    check_digest(candidate_id)
    for media in (preview, artifact):
        if type(media) is not bytes or not 1 <= len(media) <= MAX_MEDIA:
            raise ValueError('narrated media bounds')
    for data in (captions, narration_manifest):
        if type(data) is not bytes or not 1 <= len(data) <= MAX_MANIFEST:
            raise ValueError('narrated evidence bounds')
    body, expected_captions = plan(segments)
    if not hmac.compare_digest(digest(body), check_digest(expected_plan_sha256)):
        raise ValueError('narration plan pin mismatch')
    if captions != expected_captions:
        raise ValueError('caption timeline mismatch')
    p = json.loads(body)
    expected = canonical(dict(schema='mc-scripted-narration-v1', preview_sha256=digest(preview),
                              artifact_sha256=digest(artifact), captions_sha256=digest(captions),
                              pcm_sha256=p['pcm_sha256'], sample_rate=RATE, samples=RATE*2,
                              cues=p['cues'], caption_origin='SCRIPTED_SYNTHETIC_NOT_ASR',
                              publication='HOLD', privacy='PENDING', rights='UNVERIFIED'))
    if narration_manifest != expected:
        raise ValueError('narration manifest mismatch')
    package = verify_witnessed_package(history, queue, catalog, witness, signature, **witness_policy)
    def verify_bound(preview, artifact, captions, manifest, *, preview_pin):
        return verify_mux(preview, segments, artifact, captions, manifest, preview_pin=preview_pin)
    binding = bind_narration(package.manifest, package.package_manifest, catalog, preview, artifact,
                             captions, narration_manifest, expected_witnessed_sha256=digest(package.manifest),
                             expected_candidate=candidate_id, expected_narration_sha256=digest(expected),
                             expected_pcm_sha256=p['pcm_sha256'], verify_narration=verify_bound)
    return NarratedEvidence(canonical(dict(schema='mc-narrated-candidate-v1',
        witnessed_package_sha256=digest(package.manifest), candidate_id=candidate_id,
        binding_sha256=digest(binding), plan_sha256=expected_plan_sha256,
        narration_manifest_sha256=digest(narration_manifest), artifact_sha256=digest(artifact),
        captions_sha256=digest(captions), pcm_sha256=p['pcm_sha256'],
        caption_origin='SCRIPTED_SYNTHETIC_NOT_ASR', publication='HOLD', privacy='PENDING', rights='UNVERIFIED')))
