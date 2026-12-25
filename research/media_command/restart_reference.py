"""MC-010C: local SQLite graph-shaped restart transaction reference."""
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from clock_reference import MAX_TICK, restart_plan, tick


def pack(n: int) -> bytes:
    return tick(n).to_bytes(8, "big")


def unpack(raw: bytes) -> int:
    if type(raw) is not bytes or len(raw) != 8:
        raise ValueError("invalid stored tick")
    return int.from_bytes(raw, "big")


@dataclass(frozen=True)
class RestartReceipt:
    epoch: int
    clock: int
    expired: int


class StaleEpoch(RuntimeError):
    pass


class RestartStore:
    """Trusted local fixture; epochs fence database writes, not worker effects."""

    def __init__(self, path: Path):
        self.db = sqlite3.connect(path.resolve().as_uri() + "?mode=rw",
                                  uri=True, isolation_level=None, timeout=0.1)
        try:
            self.db.execute("PRAGMA synchronous=FULL")
            self._state()
        except BaseException:
            self.db.close()
            raise

    @classmethod
    def create(cls, path: Path, clock: int = 0):
        encoded = pack(clock)
        if clock == MAX_TICK:
            raise OverflowError("clock exhausted")
        with path.open("xb"):
            pass
        db = sqlite3.connect(path, isolation_level=None)
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE coordinator (id INTEGER PRIMARY KEY CHECK(id=1), epoch BLOB NOT NULL, clock BLOB NOT NULL)")
            db.execute("CREATE TABLE lease (job TEXT PRIMARY KEY NOT NULL, epoch BLOB NOT NULL, expiry BLOB NOT NULL, state TEXT NOT NULL CHECK(state IN ('active','expired')))")
            db.execute("INSERT INTO coordinator VALUES (1, ?, ?)", (pack(0), encoded))
            db.commit()
        finally:
            db.close()
        return cls(path)

    def close(self):
        self.db.close()

    @contextmanager
    def _transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def _state(self) -> tuple[int, int]:
        row = self.db.execute("SELECT epoch, clock FROM coordinator WHERE id=1").fetchone()
        if row is None:
            raise RuntimeError("missing coordinator")
        return unpack(row[0]), unpack(row[1])

    def state(self) -> tuple[int, int]:
        return self._state()

    def _require_epoch(self, expected: int) -> tuple[int, int]:
        epoch, clock = self._state()
        if tick(expected) != epoch:
            raise StaleEpoch("coordinator epoch changed")
        return epoch, clock

    def claim(self, expected: int, job: str, expiry: int):
        """Seed an active lease; no reclaims or external worker dispatch."""
        if type(job) is not str or not job:
            raise ValueError("job identity required")
        with self._transaction():
            epoch, clock = self._require_epoch(expected)
            if not clock < tick(expiry) < MAX_TICK:
                raise ValueError("invalid lease expiry")
            self.db.execute("INSERT INTO lease VALUES (?, ?, ?, 'active')",
                            (job, pack(epoch), pack(expiry)))

    def persist(self, expected: int, target: int) -> int:
        """Clock callback for MC-010A; rejects stale epoch and regression."""
        with self._transaction():
            epoch, clock = self._require_epoch(expected)
            if not clock <= tick(target) < MAX_TICK:
                raise ValueError("clock regression or exhaustion")
            self.db.execute("UPDATE coordinator SET clock=? WHERE id=1", (pack(target),))
            if self._state() != (epoch, target):
                raise RuntimeError("clock readback mismatch")
        return target

    def restart(self, expected: int) -> RestartReceipt:
        """Read a consistent active-edge census and commit one new epoch."""
        with self._transaction():
            epoch, clock = self._require_epoch(expected)
            if epoch == MAX_TICK:
                raise OverflowError("epoch exhausted")
            rows = self.db.execute("SELECT epoch, expiry FROM lease WHERE state='active'").fetchall()
            if any(unpack(e) != epoch for e, _ in rows):
                raise RuntimeError("inconsistent active lease epoch")
            plan = restart_plan(clock, tuple(unpack(x) for _, x in rows))
            new_epoch = epoch + 1
            changed = self.db.execute("UPDATE lease SET state='expired' WHERE state='active'").rowcount
            self.db.execute("UPDATE coordinator SET epoch=?, clock=? WHERE id=1",
                            (pack(new_epoch), pack(plan.advance_to)))
            if (changed != len(rows) or self._state() != (new_epoch, plan.advance_to) or
                    self.db.execute("SELECT 1 FROM lease WHERE state='active' LIMIT 1").fetchone()):
                raise RuntimeError("restart readback mismatch")
        return RestartReceipt(new_epoch, plan.advance_to, changed)
