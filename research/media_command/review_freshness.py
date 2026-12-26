"""Opt-in local review expiry fence; trusted logical milliseconds, not wall time."""
from review_round_journal import Journal, checked, context, pin

MAX_TICK = (1 << 63) - 1  # SQLite signed INTEGER
MAX_WINDOW = 86_400_000


def tick(value):
    if type(value) is not int or not 0 <= value <= MAX_TICK:
        raise ValueError('invalid review tick')
    return value


class FreshJournal(Journal):
    """Trusted clock callback and local DB; use this interface for all writes.

    Window is [start, expiry). Clock samples occur under the write lock. Even
    policy refusals persist a valid high-water sample before returning error.
    Historical readback does not renew authorization. No clock-source trust,
    DB rollback protection, legacy writer fencing or cross-host guarantees.
    """
    def __init__(self, path, sample_tick):
        super().__init__(path)
        self.sample_tick = sample_tick
        try:
            with self.transaction():
                self.db.execute('CREATE TABLE IF NOT EXISTS review_clock (id INTEGER PRIMARY KEY CHECK(id=1), high INTEGER NOT NULL)')
                self.db.execute('INSERT OR IGNORE INTO review_clock VALUES(1,-1)')
                self.db.execute('CREATE TABLE IF NOT EXISTS review_windows (context TEXT PRIMARY KEY, start INTEGER NOT NULL, expiry INTEGER NOT NULL)')
        except BaseException:
            self.close()
            raise

    def _advance(self):
        now = tick(self.sample_tick())
        row = self.db.execute('SELECT high FROM review_clock WHERE id=1').fetchone()
        if row is None or type(row[0]) is not int or not -1 <= row[0] <= MAX_TICK:
            raise ValueError('invalid persisted review clock')
        if now < row[0]:
            raise ValueError('review clock rollback')
        self.db.execute('UPDATE review_clock SET high=? WHERE id=1', (now,))
        return now

    def register(self, round_context, target, *, start, expiry):
        context(round_context)
        pin(target)
        start, expiry = tick(start), tick(expiry)
        if not 0 < expiry-start <= MAX_WINDOW:
            raise ValueError('invalid review window')
        refusal = None
        with self.transaction():
            now = self._advance()
            if not start <= now < expiry:
                refusal = 'registration outside review window'
            elif self.db.execute('SELECT 1 FROM rounds WHERE context=? OR target=?', (round_context,target)).fetchone():
                refusal = 'round or target already registered'
            else:
                self.db.execute('INSERT INTO rounds(context,target) VALUES(?,?)', (round_context,target))
                self.db.execute('INSERT INTO review_windows VALUES(?,?,?)', (round_context,start,expiry))
        if refusal:
            raise ValueError(refusal)

    def complete(self, data, *, expected_receipt_sha256):
        round_context, target = checked(data, expected_receipt_sha256)
        refusal, status = None, None
        with self.transaction():
            now = self._advance()
            row = self.db.execute('SELECT r.target,r.receipt_pin,r.receipt,w.start,w.expiry FROM rounds r LEFT JOIN review_windows w ON r.context=w.context WHERE r.context=?', (round_context,)).fetchone()
            if row is None or row[0] != target or row[3] is None or row[4] is None:
                refusal = 'unregistered round or window mismatch'
            elif not 0 < tick(row[4])-tick(row[3]) <= MAX_WINDOW or not row[3] <= now < row[4]:
                refusal = 'completion outside review window'
            elif row[1] is not None:
                if checked(row[2], row[1]) != (round_context,target):
                    refusal = 'stored receipt scope mismatch'
                elif (row[1],row[2]) != (expected_receipt_sha256,data):
                    refusal = 'round already completed'
                else:
                    status = 'ALREADY_COMMITTED'
            else:
                self.db.execute('UPDATE rounds SET receipt_pin=?,receipt=? WHERE context=?', (expected_receipt_sha256,data,round_context))
                status = 'COMMITTED'
        if refusal:
            raise ValueError(refusal)
        return status
