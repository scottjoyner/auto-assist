// Read-only binding of a pinned native result to the exact intent, manifest and bytes.
import {inspectNativeIntent} from './native_intent_browser.mjs';
const encoder = new TextEncoder();
const canonical = object => encoder.encode(JSON.stringify(Object.fromEntries(Object.keys(object).sort().map(k => [k, object[k]]))));
const sha = async bytes => Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)), b => b.toString(16).padStart(2, '0')).join('');
const refuse = () => { throw new Error('native result contract refused'); };
const pin = value => typeof value === 'string' && value.length === 64 && /^[0-9a-f]{64}$/.test(value);
const copy = (bytes, max) => {
  if (!(bytes instanceof Uint8Array) || bytes.byteLength < 1 || bytes.byteLength > max) refuse();
  return new Uint8Array(bytes);
};
const equal = (a,b) => a.length === b.length && a.every((v,i) => v === b[i]);

export async function inspectNativeResult(intent, artifact, manifest, result, intentPin, resultPin) {
  if (!pin(intentPin) || !pin(resultPin)) refuse();
  // Capture all inputs before the first await, including the artifact.
  const i = copy(intent,4096), a = copy(artifact,16*1048576);
  const m = copy(manifest,32768), r = copy(result,4096);
  if (await sha(r) !== resultPin) refuse();
  const plan = await inspectNativeIntent(i,intentPin);
  const artifactSha = await sha(a);
  const body = {schema:'mc-native-lossless-v1',profile:plan.profile,width:plan.width,height:plan.height,
    fps:plan.fps,frames:plan.frames,duration_numerator:plan.frames,duration_denominator:plan.fps,
    pixel_format:plan.pixel_format,codec:plan.output_codec,audio:plan.audio,source_sha256:plan.source_sha256,
    source_bytes:plan.source_bytes,artifact_sha256:artifactSha,artifact_bytes:a.length,
    review_status:'PENDING',human_approved:false,publication:'HOLD',privacy:'PENDING',rights:'UNVERIFIED'};
  const candidate = await sha(canonical(body));
  if (!equal(m,canonical({...body,candidate_id:candidate}))) refuse();
  const expected = {schema:'mc-native-prerender-result-v1',intent_sha256:intentPin,job:plan.job,
    source_sha256:plan.source_sha256,artifact_sha256:artifactSha,artifact_bytes:a.length,
    manifest_sha256:await sha(m),candidate_id:candidate,publication:'HOLD'};
  if (!equal(r,canonical(expected))) refuse();
  // No media bytes, render authority, decoder claim or source-rights approval escape.
  return Object.freeze({...expected,result_sha256:resultPin,inspection_only:true,
    physical_audit:'NOT_CHECKED',worker_authentication:'NOT_CHECKED',privacy:'PENDING',rights:'UNVERIFIED',human_approved:false});
}
