"""Read-only observation of a single held, request-bound review intent."""
import json
from pathlib import Path
import sqlite3

from review_bound_intent import registration_pin
from review_freshness import tick, MAX_WINDOW
from review_round_journal import checked, context, pin, LIMIT


def observe(path, *, expected_epoch, expected_kind, expected_context,
            expected_target, expected_request):
    """Compare independently retained identity against one local snapshot.

    Trusted schema/storage required. Scoped observation, not a full census,
    causal attribution, fresh-clock proof, writer exclusion or release authority.
    """
    expected = (tick(expected_epoch), expected_kind, context(expected_context),
                pin(expected_target), pin(expected_request))
    if expected[0] == 0 or expected_kind not in ('register', 'complete'):
        raise ValueError('invalid expected intent')
    db = sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro', uri=True,
                         isolation_level=None, timeout=2)
    try:
        db.execute('BEGIN')
        intents = db.execute('SELECT id,epoch,operation FROM review_intent LIMIT 2').fetchall()
        bindings = db.execute('SELECT epoch,kind,context,target,request_pin FROM review_intent_binding LIMIT 2').fetchall()
        clocks = db.execute('SELECT id,high FROM review_clock LIMIT 2').fetchall()
        if intents != [(1,expected[0],expected_kind)] or bindings != [expected]:
            raise ValueError('held intent identity mismatch')
        if len(clocks) != 1 or clocks[0][0] != 1:
            raise ValueError('clock singleton mismatch')
        high = clocks[0][1]
        if type(high) is not int or high < -1:
            raise ValueError('invalid persisted clock')
        if high != -1:
            tick(high)
        rows = db.execute('SELECT context,target,receipt_pin,length(receipt) FROM rounds WHERE context=? OR target=? LIMIT 2',
                          (expected_context,expected_target)).fetchall()
        windows = db.execute('SELECT start,expiry FROM review_windows WHERE context=? LIMIT 2',
                             (expected_context,)).fetchall()
        if not rows and not windows:
            observation = 'ROUND_ABSENT'
        else:
            if len(rows) != 1 or rows[0][:2] != expected[2:4] or len(windows) != 1:
                raise ValueError('round or window scope mismatch')
            start, expiry = windows[0]
            if not 0 < tick(expiry)-tick(start) <= MAX_WINDOW or high < start:
                raise ValueError('invalid persisted window')
            stored, size = rows[0][2:]
            if stored is None and size is None:
                receipt_state = 'PENDING'
            else:
                if type(size) is not int or not 0 < size <= LIMIT:
                    raise ValueError('receipt bounds')
                data = db.execute('SELECT receipt FROM rounds WHERE context=?', (expected_context,)).fetchone()[0]
                if checked(data,stored) != expected[2:4]:
                    raise ValueError('receipt scope mismatch')
                receipt_state = 'COMMITTED'
            if expected_kind == 'register':
                observation = ('MATCHING_WINDOW_PRESENT' if registration_pin(expected_context,expected_target,start,expiry) == expected_request
                               else 'DIFFERENT_WINDOW_PRESENT')
            elif receipt_state == 'PENDING':
                observation = 'RECEIPT_ABSENT'
            else:
                observation = 'MATCHING_RECEIPT_PRESENT' if stored == expected_request else 'DIFFERENT_RECEIPT_PRESENT'
        return json.dumps(dict(schema='mc-bound-intent-observation-v1', epoch=expected_epoch,
                               kind=expected_kind, context=expected_context, target_sha256=expected_target,
                               request_sha256=expected_request, high=high, observation=observation,
                               operation_outcome='UNKNOWN', recovery='NOT_AUTHORIZED', publication='HOLD'),
                          sort_keys=True,separators=(',', ':')).encode('ascii')
    finally:
        db.close()
