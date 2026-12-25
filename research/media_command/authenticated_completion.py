"""MC-010E.1: trusted coordinator fixture with durable worker assignments."""
from clock_reference import MAX_TICK, tick
from completion_reference import CompletionStore, Evidence
from restart_reference import pack
from worker_receipt import Receipt, identity, verify
from custody_reference import ensure_schema, bind, audit


class AuthenticatedStore(CompletionStore):
    """Synthetic keys only; trusted local API, not a database security boundary."""

    def __init__(self, path):
        super().__init__(path)
        try:
            with self._transaction():
                self.db.execute("CREATE TABLE IF NOT EXISTS worker_assignment (job TEXT PRIMARY KEY NOT NULL, epoch BLOB NOT NULL, worker TEXT NOT NULL)")
                ensure_schema(self.db)
        except BaseException:
            self.close()
            raise

    def claim(self, expected, job, expiry):
        raise RuntimeError("worker assignment required")

    def claim_worker(self, expected, job, expiry, worker):
        identity(job)
        identity(worker)
        with self._transaction():
            epoch, clock = self._require_epoch(expected)
            if not clock < tick(expiry) < MAX_TICK:
                raise ValueError("invalid lease expiry")
            assignment = (job, pack(epoch), worker)
            lease = (job, pack(epoch), pack(expiry), "active")
            n = self.db.execute("INSERT INTO lease VALUES (?, ?, ?, ?)", lease).rowcount
            m = self.db.execute("INSERT INTO worker_assignment VALUES (?, ?, ?)", assignment).rowcount
            if ((n, m) != (1, 1) or
                    self.db.execute("SELECT job,epoch,expiry,state FROM lease WHERE job=?", (job,)).fetchone() != lease or
                    self.db.execute("SELECT job,epoch,worker FROM worker_assignment WHERE job=?", (job,)).fetchone() != assignment or
                    self.state() != (epoch, clock)):
                raise RuntimeError("assignment readback mismatch")

    def complete(self, evidence, verify, sample_tick):
        raise RuntimeError("authenticated receipt required")

    def complete_worker(self, receipt, signature, *, key_for_worker, payload, sample_tick):
        """Authenticate immutable bytes even on replay; recheck assignment under lock.

        key_for_worker is trusted coordinator policy, not supplied by a worker.
        Revoked or unavailable keys must be rejected by that policy. No key storage,
        reassignment, transport, external effects or real artifact custody here.
        """
        if type(receipt) is not Receipt:
            raise ValueError("typed worker receipt required")
        receipt.canonical()
        expected = (pack(receipt.epoch), receipt.worker)

        def authorize():
            row = self.db.execute("SELECT epoch,worker FROM worker_assignment WHERE job=?", (receipt.job,)).fetchone()
            if row != expected:
                raise ValueError("unauthorized worker assignment")

        # Do not perform expensive hashing or trusted key resolution under a write lock.
        authorize()
        key = key_for_worker(receipt.worker)
        if not verify(receipt, signature, assignment=(receipt.worker, receipt.job, receipt.epoch),
                      key=key, payload=payload):
            raise ValueError("worker receipt verification failed")
        evidence = Evidence(receipt.job, receipt.epoch, receipt.digest, receipt.size)
        return self._complete(evidence, lambda _: True, sample_tick, authorize,
                              lambda replay: bind(self.db, receipt, signature, payload, replay))

    def audit_worker(self, job, *, key_for_worker):
        return audit(self, job, key_for_worker=key_for_worker)
