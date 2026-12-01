"""Review-only RQ 1.16.2 publication primitive.

Not wired to dispatch. Caller must establish canonical reservation, authority and
generation first. Persistent markers require explicit reconciliation/retention.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from importlib.metadata import version
from typing import Any

PUBLICATION_SCRIPT = """
if #KEYS ~= 4 or #ARGV < 5 or (#ARGV-3)%2 ~= 0 then return 'INVALID' end
for i=1,4 do
  for j=i+1,4 do if KEYS[i]==KEYS[j] then return 'INVALID' end end
end
if #ARGV[1] == 0 or #ARGV[2] ~= 64 or
    not string.match(ARGV[2],'^[a-f0-9]+$') then return 'INVALID' end
local types={'string','list','hash','set'}
for i=1,4 do
  local t=redis.call('TYPE',KEYS[i]).ok
  if t~='none' and t~=types[i] then return 'WRONG_TYPE' end
end
local prepared='PREPARED:'..ARGV[2]
local published='PUBLISHED:'..ARGV[2]
local prior=redis.call('GET',KEYS[1])
if prior then
  if prior==prepared then return 'HOLD_PREPARED' end
  if prior~=published then return 'CONFLICT' end
  if redis.call('EXISTS',KEYS[3])==0 then return 'HOLD_MISSING_JOB' end
  return 'REPLAY'
end
if redis.call('EXISTS',KEYS[3])~=0 then return 'HOLD_ORPHAN_JOB' end
-- Bound orphan-list inspection. A deeper queue requires operator reconciliation.
if redis.call('LLEN',KEYS[2])>10000 then return 'HOLD_QUEUE_DEPTH' end
if redis.call('LPOS',KEYS[2],ARGV[1]) then return 'HOLD_ORPHAN_ENTRY' end
local fields={}
for i=4,#ARGV,2 do
  if fields[ARGV[i]]~=nil then return 'INVALID' end
  fields[ARGV[i]]=ARGV[i+1]
end
if fields['status']~='queued' or fields['origin']~=ARGV[3] or
    not fields['data'] or #fields['data']==0 then return 'INVALID' end
-- Redis scripts do not roll back runtime errors. Record intent first.
redis.call('SET',KEYS[1],prepared)
redis.call('HSET',KEYS[3],unpack(ARGV,4,#ARGV))
redis.call('SADD',KEYS[4],KEYS[2])
redis.call('RPUSH',KEYS[2],ARGV[1])
redis.call('SET',KEYS[1],published)
return 'PUBLISHED'
"""


@dataclass(frozen=True)
class PublicationResult:
    job_id: str
    digest: str
    disposition: str

    @property
    def publication_recorded(self) -> bool:
        """Marker evidence only; not proof of delivery or execution."""
        return self.disposition in {"PUBLISHED", "REPLAY"}


def publication_job_id(task_id: str, generation: int) -> str:
    if (
        not isinstance(task_id, str)
        or not task_id.strip()
        or task_id != task_id.strip()
        or len(task_id.encode("utf-8")) > 512
        or type(generation) is not int
        or not 1 <= generation <= 2**63 - 1
    ):
        raise ValueError("Invalid canonical task identity")
    identity = json.dumps([task_id, generation], separators=(",", ":")).encode()
    return "assistx-rq-v1-" + hashlib.sha256(identity).hexdigest()


def marker_key(job_id: str) -> str:
    return "assistx:rq-publication:v1:" + job_id


# Pinned RQ 1.16.2 serialization schema for this narrow publication path.
# Worker preparation changes only these runtime fields. Unknown fields fail closed.
IMMUTABLE_FIELDS = frozenset(
    {
        "data",
        "origin",
        "description",
        "timeout",
        "result_ttl",
        "success_callback_name",
        "failure_callback_name",
        "stopped_callback_name",
    }
)
MUTABLE_FIELDS = frozenset(
    {
        "created_at",
        "enqueued_at",
        "started_at",
        "ended_at",
        "last_heartbeat",
        "worker_name",
        "status",
    }
)


def _digest_fields(fields: dict[Any, Any]) -> str:
    """Hash the exact Redis wire bytes without deserializing job data."""
    normalized = {}
    for key, value in fields.items():
        if isinstance(key, bytes):
            key = key.decode("ascii")
        if not isinstance(key, str) or key in normalized:
            raise ValueError("Invalid RQ field key")
        if isinstance(value, bytes):
            raw = value
        elif isinstance(value, str):
            raw = value.encode("utf-8")
        elif type(value) is int:
            raw = str(value).encode("ascii")
        else:
            raise ValueError("Unsupported RQ field type")
        if len(raw) > 262144:
            raise ValueError("RQ field too large")
        normalized[key] = raw
    if set(normalized) != IMMUTABLE_FIELDS | MUTABLE_FIELDS:
        raise ValueError("Unsupported RQ serialization schema")
    if normalized["status"] not in (b"queued", b"started"):
        raise ValueError("Invalid RQ execution state")
    if not normalized["data"] or not normalized["origin"]:
        raise ValueError("Missing execution identity")
    if any(normalized[k] for k in IMMUTABLE_FIELDS if k.endswith("_callback_name")):
        raise ValueError("Callbacks not supported")
    h = hashlib.sha256(b"assistx-rq-wire-v2\0")
    for key in sorted(IMMUTABLE_FIELDS):
        k, v = key.encode("ascii"), normalized[key]
        h.update(len(k).to_bytes(8, "big") + k + len(v).to_bytes(8, "big") + v)
    return h.hexdigest()


def publish_reserved_job(
    queue: Any,
    *,
    task_id: str,
    generation: int,
    function: str,
    args: tuple[Any, ...],
    timeout: int = 30,
    result_ttl: int = 600,
) -> PublicationResult:
    """Publish a trusted callable after external reservation; never execute it.

    This deliberately narrow path supports no dependencies, retry policies or
    callbacks. Caller supplies the trusted function, not an end-user string.
    PUBLISHED/REPLAY only attest the publication marker, not worker delivery.
    Transport errors and PREPARED markers require reconciliation.
    """
    job_id = publication_job_id(task_id, generation)
    if version("rq") != "1.16.2":
        raise ValueError("Unsupported RQ version")
    if not queue._is_async or not isinstance(function, str) or not function:
        raise ValueError("Unsupported publication mode")
    if type(timeout) is not int or not 1 <= timeout <= 86400:
        raise ValueError("Invalid timeout")
    if type(result_ttl) is not int or not 1 <= result_ttl <= 86400:
        raise ValueError("Invalid result retention")
    from rq.utils import utcnow

    job = queue.create_job(
        function,
        args=args,
        job_id=job_id,
        timeout=timeout,
        result_ttl=result_ttl,
    )
    job.enqueued_at = utcnow()
    fields = job.to_dict()
    digest = _digest_fields(fields)
    if len(fields) > 64 or len(fields.get("data", b"")) > 262144:
        raise ValueError("RQ job serialization exceeds publication bound")
    argv: list[Any] = [job_id, digest, queue.name]
    for key, value in fields.items():
        argv.extend((key, value))
    try:
        raw = queue.connection.eval(
            PUBLICATION_SCRIPT,
            4,
            marker_key(job_id),
            queue.key,
            job.key,
            queue.redis_queues_keys,
            *argv,
        )
        disposition = raw.decode("ascii") if isinstance(raw, bytes) else raw
    except Exception:  # noqa: BLE001 -- transport ambiguity must fail closed
        # A connection or script error does not establish rollback.
        disposition = "HOLD_UNCERTAIN"
    allowed = {
        "PUBLISHED",
        "REPLAY",
        "HOLD_PREPARED",
        "HOLD_MISSING_JOB",
        "HOLD_ORPHAN_JOB",
        "HOLD_ORPHAN_ENTRY",
        "HOLD_QUEUE_DEPTH",
        "HOLD_UNCERTAIN",
        "CONFLICT",
        "INVALID",
        "WRONG_TYPE",
    }
    if not isinstance(disposition, str) or disposition not in allowed:
        disposition = "HOLD_UNCERTAIN"
    return PublicationResult(job_id, digest, disposition)
