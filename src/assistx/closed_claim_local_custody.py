"""Read-only host-local custody reconciliation for an already closed claim.

The caller must independently establish the complete resource inventory and
exclusive admission gateway. This module does not assert physical quiescence
from an empty slot alone, recover a held lease, or mutate the slot ledger.
"""
from contextlib import closing, ExitStack
from dataclasses import dataclass
import fcntl
import hashlib
import os
from pathlib import Path
import stat

from .fleet_resource_slot_ledger import FencedSlotLedger


class CustodyCensusHold(RuntimeError):
    pass


@dataclass(frozen=True)
class LocalCustody:
    runtime_id: str
    generation: int
    owner_receipt_sha256: str
    capacity: int
    # Each row is (slot, fence epoch, occupied). No lease token or other task
    # identity leaves the owner process.
    slots: tuple[tuple[int,int,bool],...]


def _private_regular(fd):
    st=os.fstat(fd)
    if (not stat.S_ISREG(st.st_mode) or st.st_uid!=os.geteuid()
            or st.st_mode&0o077 or st.st_nlink!=1):
        raise ValueError()
    return st


def observe_local_custody(ledger, marker_directory, *, task_id, claim_id,
                          verify_closed_grant, verify_runtime_quiescence):
    """Conservatively observe all slots of one pinned runtime.

    Hold the ledger write lock and every existing per-slot flock while
    inspecting markers. Missing lock files are allowed only for slots that
    have never been leased (epoch zero). No existing file is created, removed
    or modified. All occupied or ambiguous markers for this runtime HOLD,
    including unrelated busy locks, rather than claiming physical release.
    verify_runtime_quiescence must independently verify no old-claim effects
    remain on the exact native runtime; it must not call this ledger again
    while the transaction is held. Callbacks are trusted owner dependencies.
    """
    try:
        if (not isinstance(ledger,FencedSlotLedger)
                or not callable(verify_closed_grant) or not callable(verify_runtime_quiescence)):
            raise ValueError()
        ledger._identity(task_id,claim_id)
        if verify_closed_grant(task_id,claim_id) is not True:
            raise ValueError()
        root=Path(marker_directory)
        if not root.is_absolute() or root.resolve(strict=True)!=root:
            raise ValueError()
        prefix=hashlib.sha256(ledger.runtime_id.encode()).hexdigest()
        with ExitStack() as stack:
            directory=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
            stack.callback(os.close,directory)
            ds=os.fstat(directory)
            if ds.st_uid!=os.geteuid() or ds.st_mode&0o077:
                raise ValueError()
            conn=stack.enter_context(closing(ledger._connection()))
            conn.execute("BEGIN IMMEDIATE")
            try:
                # _grant_and_slots updates a clock watermark; roll it back
                # unconditionally. Never commit any observation transaction.
                _,slots=ledger._grant_and_slots(conn,ledger._now(None))
                expected={f"{prefix}.slot-{i}.lock" for i in range(ledger.capacity)}
                def names():
                    return {n for n in os.listdir(directory) if n.startswith(prefix+".")}
                found=names()
                if not found<=expected:
                    raise ValueError()
                opened={}
                for index,epoch,token,task,claim,_expiry in slots:
                    if token is not None:
                        # Strong conservative mode: do not certify a busy runtime.
                        raise ValueError()
                    name=f"{prefix}.slot-{index}.lock"
                    if name not in found:
                        if epoch!=0:raise ValueError()
                        continue
                    fd=os.open(name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC,dir_fd=directory)
                    stack.callback(os.close,fd)
                    st=_private_regular(fd)
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                    opened[name]=(st.st_dev,st.st_ino)
                def same_files():
                    if names()!=found:return False
                    for name,identity in opened.items():
                        st=os.stat(name,dir_fd=directory,follow_symlinks=False)
                        if (st.st_dev,st.st_ino)!=identity:return False
                    current=root.stat()
                    return (current.st_dev,current.st_ino)==(ds.st_dev,ds.st_ino)
                if not same_files():raise ValueError()
                result=LocalCustody(ledger.runtime_id,ledger.generation,ledger.owner_receipt_sha256,
                    ledger.capacity,tuple((r[0],r[1],False) for r in slots))
                if (verify_runtime_quiescence(result,task_id,claim_id) is not True
                        or verify_closed_grant(task_id,claim_id) is not True
                        or not same_files()):
                    raise ValueError()
                return result
            finally:
                conn.execute("ROLLBACK")
    except Exception:
        raise CustodyCensusHold("local physical custody unconfirmed") from None
