"""Read-only review-window census against independently retained fixture records."""
import json
from pathlib import Path
import sqlite3

from review_freshness import tick, MAX_WINDOW
from review_round_journal import context, pin

MAX_ROUNDS = 128


def normalize(rows):
    if type(rows) is not tuple or len(rows) > MAX_ROUNDS:
        raise ValueError('census bounds')
    result, contexts, targets = [], set(), set()
    for row in rows:
        if type(row) is not tuple or len(row) != 4:
            raise ValueError('typed census row required')
        ctx, target, start, expiry = row
        context(ctx)
        pin(target)
        if not 0 < tick(expiry) - tick(start) <= MAX_WINDOW:
            raise ValueError('invalid census window')
        if ctx in contexts or target in targets:
            raise ValueError('duplicate census identity')
        contexts.add(ctx)
        targets.add(target)
        result.append(row)
    return tuple(sorted(result))


def verify_census(path, *, retained):
    """Compare exact windows in one snapshot; never authorize recovery.

    The retained tuple must be independently sourced and complete. This is not
    a receipt audit, clock proof, or atomic composition with another observer.
    """
    expected = normalize(retained)
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True,
                         isolation_level=None, timeout=2)
    try:
        db.execute('BEGIN')
        rows = tuple(db.execute('SELECT r.context,r.target,w.start,w.expiry '
            'FROM rounds r LEFT JOIN review_windows w ON r.context=w.context '
            'ORDER BY r.context LIMIT ?', (MAX_ROUNDS+1,)))
        if db.execute('SELECT 1 FROM review_windows w LEFT JOIN rounds r '
                      'ON w.context=r.context WHERE r.context IS NULL LIMIT 1').fetchone():
            raise ValueError('orphan census window')
        actual = normalize(rows)
        if actual != expected:
            raise ValueError('retained window census mismatch')
    finally:
        db.close()
    body = dict(schema='mc-review-window-census-v1', windows=[dict(context=c,
        target_sha256=t, start=s, expiry=e) for c,t,s,e in actual],
        retained_expiries=sorted(e for _,_,_,e in actual),
        recovery='NOT_AUTHORIZED', publication='HOLD')
    return json.dumps(body, sort_keys=True, separators=(',', ':')).encode('ascii')
