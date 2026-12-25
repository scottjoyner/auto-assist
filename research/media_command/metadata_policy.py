"""MC-012E: narrow ffprobe-visible metadata policy for synthetic narrated MP4."""
import json

from narration_binding import bounded, canonical, digest, gates, match, pin, record, MAX_MEDIA

MAX_PROBE = 65536
POLICY = 'mc-ffprobe-fixture-mp4-v1'
FORMAT_TAGS = dict(major_brand='isom', minor_version='512', compatible_brands='isomiso2avc1mp41', encoder='Lavf61.7.103')
VIDEO_TAGS = dict(language='und', handler_name='VideoHandler', vendor_id='[0][0][0][0]', encoder='Lavc61.19.101 libx264')
AUDIO_TAGS = dict(language='und', handler_name='SoundHandler', vendor_id='[0][0][0][0]')
DISPOSITIONS = frozenset('default dub original comment lyrics karaoke forced hearing_impaired visual_impaired clean_effects attached_pic timed_thumbnails non_diegetic captions descriptions metadata dependent still_image multilayer'.split())


def unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate probe key')
        result[key] = value
    return result


def tags(obj, permitted):
    observed = obj.get('tags', {})
    if type(observed) is not dict or any(k not in permitted or v != permitted[k] for k,v in observed.items()):
        raise ValueError('metadata tag refused')
    return observed


def inspect_report(raw):
    """Only the complete trusted ffprobe report; no filtered show_entries output."""
    bounded(raw, MAX_PROBE)
    try:
        report = json.loads(raw, object_pairs_hook=unique)
    except (UnicodeError, RecursionError) as exc:
        raise ValueError('invalid probe report') from exc
    if type(report) is not dict or set(report) != {'format','streams','chapters','programs','stream_groups'}:
        raise ValueError('incomplete or unexpected probe sections')
    if any(report[key] != [] for key in ('chapters','programs','stream_groups')):
        raise ValueError('unexpected chapter, program or stream group')
    fmt, streams = report['format'], report['streams']
    if (type(fmt) is not dict or fmt.get('format_name') != 'mov,mp4,m4a,3gp,3g2,mj2' or
            type(fmt.get('nb_streams')) is not int or fmt['nb_streams'] != 2 or
            type(streams) is not list or len(streams) != 2 or
            any(type(s) is not dict for s in streams)):
        raise ValueError('unexpected container or stream census')
    observed = [tags(fmt, FORMAT_TAGS)]
    for index, (stream, kind, codec, allowed) in enumerate(zip(streams, ('video','audio'), ('h264','alac'),
                                                               (VIDEO_TAGS,AUDIO_TAGS), strict=True)):
        if (type(stream.get('index')) is not int or stream['index'] != index or
                stream.get('codec_type') != kind or stream.get('codec_name') != codec):
            raise ValueError('unexpected stream identity')
        disposition = stream.get('disposition')
        if (type(disposition) is not dict or 'default' not in disposition or 'attached_pic' not in disposition or
                any(k not in DISPOSITIONS or type(v) is not int or v not in (0,1) or (k != 'default' and v)
                    for k,v in disposition.items())):
            raise ValueError('unexpected stream disposition')
        observed.append(tags(stream, allowed))
    if any(obj.get('side_data_list', []) != [] for obj in (fmt,*streams)):
        raise ValueError('unexpected container or stream side data')
    return canonical(dict(policy=POLICY, format_tags=observed[0], video_tags=observed[1], audio_tags=observed[2],
                          stream_types=['video:h264','audio:alac'], chapters=0, programs=0, stream_groups=0))


def verify_metadata(redaction, derivative, *, expected_redaction_sha256, probe):
    """Bind observation to a previously verified derivative; not a full MP4 parser.

    Caller supplies trusted complete probe adapter. Does not examine packet/frame
    payloads, unknown container boxes, pixel content or audio. Never clears gates.
    """
    match(bounded(redaction, 32768), expected_redaction_sha256)
    obj = record(redaction, 'mc-narrated-redaction-v1')
    gates(obj)
    if obj.get('metadata_check') != 'NOT_CHECKED' or obj.get('editorial') != 'FRESH_REVIEW_REQUIRED':
        raise ValueError('unexpected redaction scope')
    match(bounded(derivative, MAX_MEDIA), obj.get('derivative_sha256'))
    observation = inspect_report(probe(derivative))
    return canonical(dict(schema='mc-metadata-evidence-v1', policy=POLICY,
                          redaction_evidence_sha256=expected_redaction_sha256,
                          candidate_id=pin(obj.get('derivative_candidate_id')), artifact_sha256=digest(derivative),
                          observation_sha256=digest(observation), metadata_check='FIXTURE_PROBE_ALLOWLIST',
                          coverage_check='NOT_CHECKED', editorial='FRESH_REVIEW_REQUIRED',
                          publication='HOLD', privacy='PENDING', rights='UNVERIFIED'))
