"""Non-executing review recovery proposal; never authorizes journal writes."""
import hashlib
import json

from review_freshness import tick, MAX_TICK
from review_round_journal import context, pin

MAX_CENSUS = 128


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode('ascii')


def propose(raw, *, expected_observation_sha256, external_floor, retained_expiries):
    """Compute a conservative proposed floor from independently retained inputs.

    Caller must establish the external floor and completeness of the expiry
    census independently. Neither is authenticated here. No proof of writer
    exclusion, current state, lost clock sample, or authority to release HOLD.
    """
    if type(raw) is not bytes or not 0 < len(raw) <= 4096:
        raise ValueError('observation bounds')
    if hashlib.sha256(raw).hexdigest() != pin(expected_observation_sha256):
        raise ValueError('observation pin mismatch')
    obj = json.loads(raw)
    fields = {'schema','epoch','kind','context','target_sha256','request_sha256',
              'high','observation','operation_outcome','recovery','publication'}
    if (type(obj) is not dict or set(obj) != fields or canonical(obj) != raw or
            obj['schema'] != 'mc-bound-intent-observation-v1' or
            (obj['operation_outcome'],obj['recovery'],obj['publication']) !=
            ('UNKNOWN','NOT_AUTHORIZED','HOLD')):
        raise ValueError('observation envelope')
    if tick(obj['epoch']) == 0:
        raise ValueError('invalid epoch')
    context(obj['context'])
    pin(obj['target_sha256'])
    pin(obj['request_sha256'])
    allowed = {'register': ('ROUND_ABSENT','MATCHING_WINDOW_PRESENT','DIFFERENT_WINDOW_PRESENT'),
               'complete': ('ROUND_ABSENT','RECEIPT_ABSENT','MATCHING_RECEIPT_PRESENT','DIFFERENT_RECEIPT_PRESENT')}
    if type(obj['kind']) is not str or obj['observation'] not in allowed.get(obj['kind'], ()):
        raise ValueError('observation kind mismatch')
    high = obj['high']
    if type(high) is not int or high < -1 or high > MAX_TICK:
        raise ValueError('invalid high water')
    floor = tick(external_floor)
    if floor < high:
        raise ValueError('external floor regresses')
    if type(retained_expiries) is not tuple or len(retained_expiries) > MAX_CENSUS:
        raise ValueError('expiry census bounds')
    expiries = tuple(sorted(tick(x) for x in retained_expiries))
    proposed = max((floor, *expiries))
    if proposed == MAX_TICK:
        raise OverflowError('clock exhausted')
    return canonical(dict(schema='mc-review-recovery-proposal-v1',
        observation_sha256=expected_observation_sha256, epoch=obj['epoch'],
        external_floor=floor, retained_expiries=list(expiries), proposed_floor=proposed,
        disposition='INVESTIGATE_CONFLICT' if obj['observation'].startswith('DIFFERENT_') else 'REVIEW_REQUIRED',
        operation_outcome='UNKNOWN', recovery='NOT_AUTHORIZED', publication='HOLD'))
