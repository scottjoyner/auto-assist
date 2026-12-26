"""MC-012F.3D.2: retain observed ticks on recoverable local write failures."""
from contextlib import contextmanager

from review_freshness import FreshJournal


class RecoveryJournal(FreshJournal):
    """Opt-in savepoint fence; all writers and clock inputs must be trusted.

    Preserve the clock update while undoing later operation writes when SQLite
    still permits a savepoint rollback and commit. Unexpected failures latch
    this instance closed to further writes. A complete transaction rollback,
    commit failure or process death may still lose the tick; reopening is not
    proof of safe recovery from those failures. Historical reads remain valid.
    """
    def __init__(self, path, sample_tick):
        self._held = False
        self._armed = False
        super().__init__(path, sample_tick)

    def _advance(self):
        now = super()._advance()
        self.db.execute('SAVEPOINT review_operation')
        self._armed = True
        return now

    @contextmanager
    def transaction(self):
        if self._held:
            raise RuntimeError('review journal held after failure')
        deferred = None
        self._armed = False
        try:
            with super().transaction():
                try:
                    yield
                except Exception as exc:
                    if not self._armed:
                        raise
                    # Undo operation mutations, not the preceding clock write.
                    # If SQLite already aborted the outer transaction, this
                    # fails and the parent must not attempt a partial commit.
                    try:
                        self.db.execute('ROLLBACK TO review_operation')
                        self.db.execute('RELEASE review_operation')
                    except Exception as recovery_error:
                        raise exc from recovery_error
                    deferred = exc
        except BaseException:
            self._held = True
            raise
        finally:
            self._armed = False
        if deferred is not None:
            self._held = True
            raise deferred
