"""MC-010D: trusted local post-verification completion transaction."""
from dataclasses import dataclass
import re

from clock_reference import MAX_TICK, tick
from restart_reference import RestartStore, pack, unpack


@dataclass(frozen=True)
class Evidence:
    job: str
    epoch: int
    sha256: str
    size: int

    def __post_init__(self):
        if type(self.job) is not str or not 1 <= len(self.job) <= 256:
            raise ValueError("invalid job")
        tick(self.epoch)
        if type(self.sha256) is not str or not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("invalid digest")
        if type(self.size) is not int or not 0 < self.size <= (1 << 63) - 1:
            raise ValueError("invalid size")


class CompletionStore(RestartStore):
    """Only trusted coordinator calls; no external effect or issuer authentication."""

    def __init__(self, path):
        super().__init__(path)
        try:
            with self._transaction():
                self.db.execute("CREATE TABLE IF NOT EXISTS completion (job TEXT PRIMARY KEY, epoch BLOB NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL, publication TEXT NOT NULL CHECK(publication='HOLD'))")
        except BaseException:
            self.close()
            raise

    def _prior(self, evidence):
        row = self.db.execute("SELECT epoch,sha256,size,publication FROM completion WHERE job=?", (evidence.job,)).fetchone()
        if row is None:
            return None
        if row != (pack(evidence.epoch), evidence.sha256, evidence.size, "HOLD"):
            raise ValueError("conflicting completion")
        return "EXACT_REPLAY"

    def _active(self, evidence, clock):
        row = self.db.execute("SELECT epoch,expiry,state FROM lease WHERE job=?", (evidence.job,)).fetchone()
        if row is None or row[0] != pack(evidence.epoch) or row[2] != "active" or unpack(row[1]) <= clock:
            raise RuntimeError("inactive or expired lease")
        return row

    def complete(self, evidence, verify, sample_tick):
        return self._complete(evidence, verify, sample_tick, lambda: None)

    def _complete(self, evidence, verify, sample_tick, authorize, custody=lambda replay: None):
        if type(evidence) is not Evidence:
            raise ValueError("typed evidence required")
        # Historical replays are read-only, even after a restart.
        with self._transaction():
            authorize()
            prior = self._prior(evidence)
            if prior:
                custody(True)
                return prior
            _, clock = self._require_epoch(evidence.epoch)
            self._active(evidence, clock)
        # Expensive trusted verification does not hold the write lock.
        if verify(evidence) is not True:
            raise ValueError("evidence not verified")
        with self._transaction():
            authorize()
            prior = self._prior(evidence)
            if prior:
                custody(True)
                return prior
            _, clock = self._require_epoch(evidence.epoch)
            fresh = tick(sample_tick())
            if not clock <= fresh < MAX_TICK:
                raise ValueError("clock regression or exhaustion")
            lease = self._active(evidence, fresh)
            inserted = self.db.execute("INSERT INTO completion VALUES (?,?,?,?, 'HOLD')", (evidence.job, pack(evidence.epoch), evidence.sha256, evidence.size)).rowcount
            # Existing schema calls inactive leases expired. The completion row
            # distinguishes terminal success; retain the lease to reject reuse.
            retired = self.db.execute("UPDATE lease SET state='expired' WHERE job=?", (evidence.job,)).rowcount
            advanced = self.db.execute("UPDATE coordinator SET clock=? WHERE id=1", (pack(fresh),)).rowcount
            custody(False)
            receipt = self.db.execute("SELECT epoch,sha256,size,publication FROM completion WHERE job=?", (evidence.job,)).fetchone()
            terminal = self.db.execute("SELECT epoch,expiry,state FROM lease WHERE job=?", (evidence.job,)).fetchone()
            if ((inserted, retired, advanced) != (1, 1, 1) or
                    receipt != (pack(evidence.epoch), evidence.sha256, evidence.size, "HOLD") or
                    terminal != (lease[0], lease[1], "expired") or
                    self.state() != (evidence.epoch, fresh)):
                raise RuntimeError("completion readback mismatch")
        return "COMMITTED"
