"""MC-010F.2: transactional synthetic artifact and original receipt custody."""
from dataclasses import dataclass

from restart_reference import pack, unpack
from worker_receipt import Receipt, identity, verify


@dataclass(frozen=True)
class Custody:
    receipt: Receipt
    signature: bytes
    payload: bytes


def ensure_schema(db):
    db.execute("CREATE TABLE IF NOT EXISTS artifact_custody (job TEXT PRIMARY KEY NOT NULL, canonical BLOB NOT NULL, signature BLOB NOT NULL, payload BLOB NOT NULL)")


def bind(db, receipt, signature, payload, replay):
    """Called inside completion transaction, after authentication by caller."""
    record = (receipt.canonical(), signature, payload)
    if not replay:
        count = db.execute("INSERT INTO artifact_custody VALUES (?,?,?,?)",
                           (receipt.job, *record)).rowcount
        if count != 1:
            raise RuntimeError("custody write mismatch")
    observed = db.execute("SELECT canonical,signature,payload FROM artifact_custody WHERE job=?",
                          (receipt.job,)).fetchone()
    if observed != record:
        raise RuntimeError("custody readback mismatch")


def audit(store, job, *, key_for_worker):
    """Verify a consistent local snapshot, without changing clock or lease.

    The key resolver is trusted and evaluated outside the transaction. This is
    not an independent tamper-proof audit log or production key lifecycle.
    """
    identity(job)
    with store._transaction():
        row = store.db.execute("SELECT epoch,sha256,size,publication FROM completion WHERE job=?", (job,)).fetchone()
        assignment = store.db.execute("SELECT epoch,worker FROM worker_assignment WHERE job=?", (job,)).fetchone()
        lease = store.db.execute("SELECT epoch,state FROM lease WHERE job=?", (job,)).fetchone()
        stored = store.db.execute("SELECT canonical,signature,payload FROM artifact_custody WHERE job=?", (job,)).fetchone()
        if (row is None or assignment is None or stored is None or
                row[3] != "HOLD" or assignment[0] != row[0] or lease != (row[0], "expired")):
            raise RuntimeError("incomplete custody snapshot")
        receipt = Receipt(assignment[1], job, unpack(row[0]), row[1], row[2])
        canonical, signature, payload = stored
        if canonical != receipt.canonical():
            raise RuntimeError("canonical receipt mismatch")
    if not verify(receipt, signature, assignment=(receipt.worker, job, receipt.epoch),
                  key=key_for_worker(receipt.worker), payload=payload):
        raise ValueError("custody authentication failed")
    return Custody(receipt, signature, payload)
