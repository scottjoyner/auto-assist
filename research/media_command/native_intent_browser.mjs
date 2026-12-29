// Read-only browser adapter for MC-FLEET-003R native render intents.
// Requires Web Crypto (secure browser context); no authority or execution.
const encoder = new TextEncoder();
const sha256 = async bytes => Array.from(new Uint8Array(
  await crypto.subtle.digest('SHA-256', bytes)), b => b.toString(16).padStart(2, '0')).join('');
const digestPattern = /^[0-9a-f]{64}$/;
const MiB = 1048576;
const canonical = object => JSON.stringify(Object.fromEntries(Object.keys(object).sort().map(k => [k, object[k]])));
const refuse = () => { throw new Error('native intent contract refused'); };

export async function inspectNativeIntent(input, expectedPin) {
  if (!(input instanceof Uint8Array) || input.length < 1 || input.length > 4096 ||
      typeof expectedPin !== 'string' || expectedPin.length !== 64 || !digestPattern.test(expectedPin)) refuse();
  const bytes = new Uint8Array(input); // snapshot before asynchronous hashing
  if (await sha256(bytes) !== expectedPin) refuse();
  const text = new TextDecoder('utf-8', {fatal: true, ignoreBOM: true}).decode(bytes);
  const m = JSON.parse(text);
  if (!m || typeof m !== 'object' || Array.isArray(m)) refuse();
  const dims = m.profile === 'portrait-1080p' ? [1080, 1920] :
    m.profile === 'landscape-1080p' ? [1920, 1080] : null;
  if (!dims || !Number.isInteger(m.frames) || m.frames < 1 || m.frames > 30 ||
      typeof m.source_sha256 !== 'string' || m.source_sha256.length !== 64 || !digestPattern.test(m.source_sha256)) refuse();
  const [width, height] = dims;
  const frameBytes = width * height * 3 / 2;
  const sourceBytes = frameBytes * m.frames;
  const scratch = 2 * sourceBytes + frameBytes + 16 * MiB;
  if (!Number.isInteger(m.work_bytes) || m.work_bytes < scratch || m.work_bytes > 208 * MiB) refuse();
  const expected = {schema:'mc-native-prerender-intent-v1', scope:'SYNTHETIC_FIXTURE_ONLY',
    recipe:'mc-native-lossless-h264-crf0-cpu1-v1', renderer_git_blob:'715af42926ba966bcf6dc0b559fbf2f579efb89c',
    source_sha256:m.source_sha256, source_bytes:sourceBytes, profile:m.profile, width, height,
    frames:m.frames, fps:30, pixel_format:'yuv420p', output_codec:'h264', audio:'NONE', threads:1,
    work_bytes:m.work_bytes, planned_scratch:scratch, max_output_bytes:16*MiB,
    publication:'HOLD', privacy:'PENDING', rights:'UNVERIFIED', human_approved:false};
  if (text !== canonical(expected)) refuse();
  const prefix = encoder.encode('MC-NATIVE-PRERENDER-INTENT-V1\0');
  const jobBytes = new Uint8Array(prefix.length + bytes.length);
  jobBytes.set(prefix); jobBytes.set(bytes, prefix.length);
  return Object.freeze({...expected, intent_sha256:expectedPin, job:await sha256(jobBytes),
    duration_numerator:m.frames, duration_denominator:30, inspection_only:true});
}
