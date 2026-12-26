"""Compare trusted review snapshots without granting recovery authority."""
import json

from review_freshness import tick, MAX_WINDOW
from review_intent_witness import witness_pin, MAX_ROUNDS
from review_round_journal import context, pin


def canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':')).encode('ascii')


def parse(raw, expected):
    if type(raw) is not bytes or not 0 < len(raw) <= 131072 or witness_pin(raw) != pin(expected):
        raise ValueError('snapshot pin or bounds')
    obj = json.loads(raw)
    if (type(obj) is not dict or canonical(obj) != raw or
            obj.get('schema') != 'mc-review-intent-witness-v1' or
            (obj.get('operation_outcome'), obj.get('recovery'), obj.get('publication')) !=
            ('UNKNOWN', 'NOT_AUTHORIZED', 'HOLD')):
        raise ValueError('snapshot envelope')
    tick(obj['epoch'])
    if obj['high'] != -1:
        tick(obj['high'])
    elif type(obj['high']) is not int:
        raise ValueError('snapshot clock')
    rows = obj['rounds']
    if type(rows) is not list or len(rows) > MAX_ROUNDS:
        raise ValueError('snapshot census')
    by_context = {}
    targets = set()
    for row in rows:
        ctx, target = context(row['context']), pin(row['target_sha256'])
        if ctx in by_context or target in targets or not 0 < tick(row['expiry'])-tick(row['start']) <= MAX_WINDOW or obj['high'] < row['start']:
            raise ValueError('snapshot row')
        if row['state'] == 'COMMITTED':
            pin(row['receipt_sha256'])
        elif row['state'] != 'PENDING' or row['receipt_sha256'] is not None:
            raise ValueError('snapshot receipt state')
        by_context[ctx] = row
        targets.add(target)
    return obj, by_context


def compare_completion(before, after, *, expected_before, expected_after,
                       round_context, target, receipt_sha256):
    """Compare exact pinned observations for one proposed completion.

    Caller retains independent pins and selects the expected context/receipt.
    A matching delta is not causal attribution, freshness or recovery proof.
    No journal access, state mutation, or authority to release HOLD.
    """
    ctx, target, receipt = context(round_context), pin(target), pin(receipt_sha256)
    a, old = parse(before, expected_before)
    b, new = parse(after, expected_after)
    if a['operation'] is not None or b['operation'] != 'complete' or b['epoch'] != a['epoch']+1:
        raise ValueError('unexpected intent transition')
    if b['high'] < a['high']:
        raise ValueError('snapshot clock rollback')
    row = old.get(ctx)
    if row is None or row['target_sha256'] != target or row['state'] != 'PENDING':
        raise ValueError('baseline round mismatch')
    if old.keys() != new.keys() or any(old[k] != new[k] for k in old if k != ctx):
        raise ValueError('unrelated state change')
    committed = row | dict(state='COMMITTED', receipt_sha256=receipt)
    if new[ctx] == row:
        observation = 'UNCHANGED'
    elif new[ctx] == committed:
        observation = 'MATCHING_RECEIPT_PRESENT'
    else:
        raise ValueError('unexpected round change')
    return canonical(dict(schema='mc-review-intent-delta-v1', before_sha256=expected_before,
        after_sha256=expected_after, epoch=b['epoch'], context=ctx, target_sha256=target,
        expected_receipt_sha256=receipt, observation=observation,
        operation_outcome='UNKNOWN', recovery='NOT_AUTHORIZED', publication='HOLD'))
