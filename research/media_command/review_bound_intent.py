"""Bind cooperative review intents to exact requests; never release HOLD."""
import hashlib
import json

from review_freshness import FreshJournal, tick, MAX_TICK, MAX_WINDOW
from review_intent import IntentJournal
from review_round_journal import checked, context, pin


def registration_pin(ctx, target, start, expiry):
    context(ctx)
    pin(target)
    if not 0 < tick(expiry)-tick(start) <= MAX_WINDOW:
        raise ValueError('invalid review window')
    body = ['mc-register-v1', ctx, target, start, expiry]
    return hashlib.sha256(json.dumps(body,separators=(',', ':')).encode('ascii')).hexdigest()


class BoundIntentJournal(IntentJournal):
    """Opt-in local writer; legacy writers and storage tampering are out of scope.

    Atomically bind epoch, kind, context, target and request digest before
    sampling time. No recovery/clearance API for abandoned operations.
    """
    def __init__(self, path, sample_tick):
        super().__init__(path, sample_tick)
        try:
            with self.transaction():
                self.db.execute('CREATE TABLE IF NOT EXISTS review_intent_binding (epoch INTEGER PRIMARY KEY, kind TEXT NOT NULL, context TEXT NOT NULL, target TEXT NOT NULL, request_pin TEXT NOT NULL)')
                self.binding()
        except BaseException:
            self.close()
            raise

    def binding(self):
        """Caller must use a single transaction for a consistent snapshot."""
        epoch, kind = self.intent()
        rows = self.db.execute('SELECT epoch,kind,context,target,request_pin FROM review_intent_binding LIMIT 2').fetchall()
        if kind is None and not rows:
            return None
        if kind is None or len(rows) != 1 or rows[0][:2] != (epoch,kind):
            raise RuntimeError('intent binding mismatch')
        row = rows[0]
        context(row[2])
        pin(row[3])
        pin(row[4])
        return row

    def _arm_bound(self, kind, ctx, target, request_pin):
        with self.transaction():
            if self.binding() is not None:
                raise RuntimeError('review intent HOLD: reconciliation required')
            epoch, _ = self.intent()
            if epoch == MAX_TICK:
                raise OverflowError('review intent epoch exhausted')
            row = (epoch+1,kind,ctx,target,request_pin)
            self.db.execute('UPDATE review_intent SET epoch=?,operation=? WHERE id=1',row[:2])
            self.db.execute('INSERT INTO review_intent_binding VALUES(?,?,?,?,?)',row)
        return row

    def _finish_bound(self, row):
        with self.transaction():
            if self.binding() != row:
                raise RuntimeError('intent binding ownership mismatch')
            self.db.execute('DELETE FROM review_intent_binding WHERE epoch=?',(row[0],))
            self.db.execute('UPDATE review_intent SET operation=NULL WHERE id=1')

    def register(self, round_context, target, *, start, expiry):
        request_pin = registration_pin(round_context,target,start,expiry)
        row = self._arm_bound('register',round_context,target,request_pin)
        FreshJournal.register(self,round_context,target,start=start,expiry=expiry)
        self._finish_bound(row)

    def complete(self, data, *, expected_receipt_sha256):
        ctx,target = checked(data,expected_receipt_sha256)
        row = self._arm_bound('complete',ctx,target,expected_receipt_sha256)
        result = FreshJournal.complete(self,data,expected_receipt_sha256=expected_receipt_sha256)
        self._finish_bound(row)
        return result
