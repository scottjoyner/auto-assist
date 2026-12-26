"""Read-only, bounded evidence of an interrupted local review journal."""
import hashlib
import json
from pathlib import Path
import sqlite3

from review_freshness import tick, MAX_WINDOW
from review_round_journal import checked, context, pin, LIMIT

MAX_ROUNDS = 128


def witness(path):
    """One SQLite snapshot; no recovery authority or claim of operation outcome.

    Trusted schema/local storage required. The legacy intent stores only epoch
    and operation kind, so no receipt can be attributed to that intent here.
    Never opens the journal constructor, which could initialize missing state.
    """
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True,
                         isolation_level=None, timeout=2)
    try:
        db.execute('BEGIN')
        intents = db.execute('SELECT id,epoch,operation FROM review_intent LIMIT 2').fetchall()
        clocks = db.execute('SELECT id,high FROM review_clock LIMIT 2').fetchall()
        if len(intents) != 1 or intents[0][0] != 1 or len(clocks) != 1 or clocks[0][0] != 1:
            raise ValueError('invalid singleton state')
        _, epoch, operation = intents[0]
        tick(epoch)
        high = clocks[0][1]
        if type(high) is not int or high < -1:
            raise ValueError('invalid clock')
        if high != -1:
            tick(high)
        if operation not in (None, 'register', 'complete') or (epoch == 0 and operation is not None):
            raise ValueError('invalid intent')
        if db.execute('SELECT 1 FROM review_windows w LEFT JOIN rounds r ON w.context=r.context WHERE r.context IS NULL LIMIT 1').fetchone():
            raise ValueError('orphan window')
        rows = db.execute('SELECT r.context,r.target,r.receipt_pin,length(r.receipt),w.start,w.expiry FROM rounds r LEFT JOIN review_windows w ON r.context=w.context ORDER BY r.context LIMIT ?', (MAX_ROUNDS+1,)).fetchall()
        if len(rows) > MAX_ROUNDS:
            raise ValueError('round census bound')
        entries = []
        for ctx,target,receipt_pin,size,start,expiry in rows:
            context(ctx)
            pin(target)
            if start is None or expiry is None or not 0 < tick(expiry)-tick(start) <= MAX_WINDOW or high < start:
                raise ValueError('invalid or missing window')
            if receipt_pin is None and size is None:
                state = 'PENDING'
            else:
                if type(size) is not int or not 0 < size <= LIMIT:
                    raise ValueError('receipt bounds')
                data = db.execute('SELECT receipt FROM rounds WHERE context=?',(ctx,)).fetchone()[0]
                if checked(data,receipt_pin) != (ctx,target):
                    raise ValueError('receipt scope mismatch')
                state = 'COMMITTED'
            entries.append(dict(context=ctx,target_sha256=target,start=start,expiry=expiry,
                                receipt_sha256=receipt_pin,state=state))
        return json.dumps(dict(schema='mc-review-intent-witness-v1',epoch=epoch,operation=operation,
                               high=high,rounds=entries,operation_outcome='UNKNOWN',
                               recovery='NOT_AUTHORIZED',publication='HOLD'),
                          sort_keys=True,separators=(',', ':')).encode('ascii')
    finally:
        db.close()


def witness_pin(data):
    return hashlib.sha256(data).hexdigest()
