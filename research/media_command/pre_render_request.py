"""MC-010B extension: pre-execution identity for a trusted literal render request."""
import hashlib
import hmac
import json
import re

from subprocess_reference import Request, execute

MAX_ARGS = 64
MAX_ARG_BYTES = 65536
DOMAIN = b'mc-render-request-v1\0'


def _snapshot(request):
    if type(request) is not Request:
        raise ValueError('typed render request required')
    copy = Request(request.argv, request.timeout_s, request.max_output_bytes)
    if len(copy.argv) > MAX_ARGS:
        raise ValueError('argument count budget exceeded')
    total = 0
    for arg in copy.argv:
        if len(arg) > MAX_ARG_BYTES:
            raise ValueError('argument byte budget exceeded')
        try:
            total += len(arg.encode('utf-8')) + 1
        except UnicodeEncodeError as exc:
            raise ValueError('UTF-8 arguments required') from exc
        if total > MAX_ARG_BYTES:
            raise ValueError('argument byte budget exceeded')
    return copy


def _digest(request):
    body = json.dumps(dict(argv=request.argv, timeout_hex=float(request.timeout_s).hex(),
                           max_output_bytes=request.max_output_bytes),
                      sort_keys=True, separators=(',', ':'), ensure_ascii=True).encode('ascii')
    return hashlib.sha256(DOMAIN + body).hexdigest()


def request_id(request):
    """Pin literal argv and runner budgets before launching any child."""
    return _digest(_snapshot(request))


def execute_admitted(request, *, expected_request_id):
    """Only run the request pinned by trusted caller policy; return typed receipt.

    This is request identity, not an authorization service or a content hash of
    external files, executables or their environment. No persistent lease yet.
    """
    snapshot = _snapshot(request)
    if (type(expected_request_id) is not str or
            re.fullmatch('[0-9a-f]{64}', expected_request_id) is None or
            not hmac.compare_digest(_digest(snapshot), expected_request_id)):
        raise ValueError('render request pin mismatch')
    return execute(snapshot)
