"""MC-014L: join exact dispatch tasks to snapshot-bound authenticated responses.

Fixture evidence only; this is not source-rights discovery or a privacy scan.
"""
import json
import io
import zipfile
from narration_binding import canonical, digest, pin, match, bounded
from review_gate_evidence import _verify_attestations
import native_delivery_gate as gate
import media_delivery_review_dispatch as dispatch

MAX_SCOPE=32768


def scope(request, snapshot, master, parent_manifest, package, *,
          expected_request_sha256, expected_snapshot_sha256, expected_head,
          expected_candidate, **pins):
    """Revalidate the two independently pinned contracts and join their identity."""
    match(bounded(request,dispatch.MAX_REQUEST),expected_request_sha256)
    raw=gate.scope(snapshot,master,parent_manifest,package,
        expected_snapshot_sha256=expected_snapshot_sha256,expected_head=expected_head,
        expected_candidate=expected_candidate,**pins)
    state=json.loads(raw)
    task=dispatch.verify(request,master,parent_manifest,package,
                         expected_request_sha256=expected_request_sha256,**pins)
    for field in ('candidate_id','master_sha256','parent_manifest_sha256',
                  'delivery_manifest_sha256','package_sha256'):
        if task[field]!=state[field]:
            raise ValueError('dispatch and review scope mismatch')
    # Exact delivery-level inventory, not an inventory of original source rights.
    # ZIP has already passed both canonical package audits above.
    with zipfile.ZipFile(io.BytesIO(package)) as z:
        manifest=json.loads(z.read('manifest.json'))
        assets=[dict(role='lossless-master',sha256=state['master_sha256']),
                dict(role='delivery-video',sha256=pin(manifest['artifact_sha256'])),
                dict(role='delivery-captions',sha256=pin(manifest['caption_sha256'])),
                dict(role='delivery-manifest',sha256=state['delivery_manifest_sha256'])]
    return canonical(dict(schema='mc-native-dispatch-response-scope-v1',
        review_scope=state,review_scope_sha256=digest(raw),
        dispatch_sha256=expected_request_sha256,
        tasks=[dict(role=t['role'],task_sha256=t['task_sha256'],checks=t['checks'])
               for t in task['tasks']],assets=assets,
        inventory_scope='DELIVERY_ONLY',source_rights_census='NOT_CHECKED',
        metadata_scan='NOT_CHECKED',publication='HOLD',privacy='PENDING',
        rights='UNVERIFIED',human_approved=False))


def verify(request,snapshot,master,parent_manifest,package,submissions,*,
           expected_scope_sha256,expected_context,expected_issuers,
           expected_attestation_sha256,key_for_reviewer,**pins):
    """Recompute scope; accept role-scoped HMAC fixture statements only."""
    pin(expected_scope_sha256)
    raw=scope(request,snapshot,master,parent_manifest,package,**pins)
    match(bounded(raw,MAX_SCOPE),expected_scope_sha256)
    rows,disposition=_verify_attestations(submissions,expected_scope_sha256,
        expected_context,expected_issuers,expected_attestation_sha256,key_for_reviewer)
    model=json.loads(raw)
    for row,task in zip(rows,model['tasks'],strict=True):
        if row['role']!=task['role']:
            raise ValueError('response task role mismatch')
        row['task_sha256']=task['task_sha256']
    return canonical(dict(schema='mc-native-dispatch-response-evidence-v1',
        scope=model,scope_sha256=expected_scope_sha256,context=expected_context,
        checks=rows,fixture_disposition=disposition,publication='HOLD',
        privacy='PENDING',rights='UNVERIFIED',human_approved=False))
