"""MC-012F.3D.3: persistent prearmed intent for cooperative local writers."""
from review_freshness import FreshJournal, MAX_TICK


class IntentJournal(FreshJournal):
    """Conservative restart HOLD: an unfinished intent is never auto-cleared.

    The intent commits before clock sampling and clears only after a successful
    operation commit. Every writer must use this interface on the same trusted
    SQLite file. Any operation error (including policy refusal) requires manual
    reconciliation outside this reference; historical reads remain available.
    This is not a second physical durability domain or tamper protection.
    """
    def __init__(self, path, sample_tick):
        super().__init__(path, sample_tick)
        try:
            with self.transaction():
                exists = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='review_intent'").fetchone()
                if not exists:
                    self.db.execute("CREATE TABLE review_intent (id INTEGER PRIMARY KEY CHECK(id=1), epoch INTEGER NOT NULL, operation TEXT CHECK(operation IN ('register','complete')))")
                    self.db.execute('INSERT INTO review_intent VALUES(1,0,NULL)')
                self.intent()
        except BaseException:
            self.close()
            raise

    def intent(self):
        row = self.db.execute('SELECT epoch,operation FROM review_intent WHERE id=1').fetchone()
        if (row is None or type(row[0]) is not int or not 0 <= row[0] <= MAX_TICK
                or row[1] not in (None,'register','complete')):
            raise RuntimeError('invalid persisted intent')
        return row

    def _arm(self, operation):
        with self.transaction():
            epoch, pending = self.intent()
            if pending is not None:
                raise RuntimeError('review intent HOLD: reconciliation required')
            if epoch == MAX_TICK:
                raise OverflowError('review intent epoch exhausted')
            self.db.execute('UPDATE review_intent SET epoch=?,operation=? WHERE id=1', (epoch+1,operation))
        return epoch+1

    def _finish(self, epoch, operation):
        with self.transaction():
            if self.intent() != (epoch,operation):
                raise RuntimeError('review intent ownership mismatch')
            self.db.execute('UPDATE review_intent SET operation=NULL WHERE id=1')

    def register(self, round_context, target, *, start, expiry):
        epoch = self._arm('register')
        super().register(round_context,target,start=start,expiry=expiry)
        self._finish(epoch,'register')

    def complete(self, data, *, expected_receipt_sha256):
        epoch = self._arm('complete')
        result = super().complete(data,expected_receipt_sha256=expected_receipt_sha256)
        self._finish(epoch,'complete')
        return result
