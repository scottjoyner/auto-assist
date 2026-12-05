"""Durable host-local dispatch drain shared by both fenced brokers.

The same private directory and runtime ID must be used by every broker.
Direct HTTP clients and other hosts are NOT covered. This is not a service
restart authorization. A crash leaves the drain marker in place.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from uuid import uuid4
from .lfm3_admitted_runner import AdmissionUnavailable

@contextmanager
def runtime_gate(fd,prefix):
    lock=os.open(prefix+".gate",os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW|os.O_NONBLOCK,0o600,dir_fd=fd)
    try:
        s=os.fstat(lock)
        if not stat.S_ISREG(s.st_mode) or s.st_uid!=os.geteuid() or s.st_mode&0o077 or s.st_nlink!=1:
            raise AdmissionUnavailable("invalid runtime gate custody")
        fcntl.flock(lock,fcntl.LOCK_EX)
        yield
    finally:os.close(lock)

def pending(fd,prefix):
    return sorted(n for n in os.listdir(fd) if n==prefix+".inflight"
        or (n.startswith(prefix+".slot-") and n.endswith(".inflight")))

def check_drain(fd,prefix):
    # Presence, including a malformed marker or symlink, always blocks.
    if prefix+".maintenance" in os.listdir(fd):
        raise AdmissionUnavailable("runtime maintenance drain")

class Drain:
    def __init__(self,ledger,directory,authorize):
        self.ledger=ledger
        self.root=Path(directory)
        self.prefix=hashlib.sha256(ledger.runtime_id.encode()).hexdigest()
        self.name=self.prefix+".maintenance"
        self.authorize=authorize
        if not self.root.is_absolute():raise AdmissionUnavailable("invalid drain custody")

    @contextmanager
    def _gate(self):
        fd=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            s=os.fstat(fd)
            if s.st_uid!=os.geteuid() or s.st_mode&0o077:
                raise AdmissionUnavailable("invalid drain custody")
            with runtime_gate(fd,self.prefix):yield fd
        finally:os.close(fd)

    def _auth(self,operation,marker):
        if self.authorize(operation,self.ledger,marker.copy() if marker else None) is not True:
            raise AdmissionUnavailable("maintenance owner authorization unavailable")

    def _read(self,fd):
        n=os.open(self.name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
        with os.fdopen(n,"rb") as f:
            s=os.fstat(f.fileno())
            if not stat.S_ISREG(s.st_mode) or s.st_uid!=os.geteuid() or s.st_mode&0o077 or s.st_nlink!=1:
                raise AdmissionUnavailable("invalid maintenance marker custody")
            raw=f.read(4097)
        try:
            m=json.loads(raw)
            if (len(raw)>4096 or set(m)!={"runtime_id","generation","drain_id","created_at_ms"}
                or m["runtime_id"]!=self.ledger.runtime_id
                or type(m["generation"]) is not int or m["generation"]<1
                or not isinstance(m["drain_id"],str) or not re.fullmatch(r"[0-9a-f]{32}",m["drain_id"])
                or type(m["created_at_ms"]) is not int or m["created_at_ms"]<1):
                raise ValueError()
            return m
        except (ValueError,TypeError,KeyError) as e:
            raise AdmissionUnavailable("invalid maintenance marker") from e

    def _occupied(self):
        # Expired leases still count: time passing does not prove completion.
        conn=self.ledger._connection()
        try:
            conn.execute("BEGIN")
            grant=conn.execute("SELECT runtime_id,generation,capacity,owner_receipt_sha256 FROM resource_grant WHERE id=1").fetchone()
            if grant!=(self.ledger.runtime_id,self.ledger.generation,self.ledger.capacity,self.ledger.owner_receipt_sha256):
                raise AdmissionUnavailable("drain ledger identity changed")
            slots=conn.execute("SELECT slot,token_sha256,task_id,claim_id,lease_expires_at_ms FROM resource_slot ORDER BY slot").fetchall()
            if [r[0] for r in slots]!=list(range(self.ledger.capacity)):
                raise AdmissionUnavailable("drain slot layout changed")
            return sum(any(v is not None for v in r[1:4]) or r[4]!=0 for r in slots)
        finally:conn.close()

    def begin(self):
        with self._gate() as fd:
            self._auth("begin",None)
            marker={"runtime_id":self.ledger.runtime_id,"generation":self.ledger.generation,
                    "drain_id":uuid4().hex,"created_at_ms":int(time.time()*1000)}
            n=os.open(self.name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
            with os.fdopen(n,"w") as f:
                json.dump(marker,f);f.flush();os.fsync(f.fileno())
            os.fsync(fd)
            return marker

    def status(self,drain_id):
        with self._gate() as fd:
            m=self._read(fd)
            self._auth("status",m)
            if m["drain_id"]!=drain_id or m["generation"]!=self.ledger.generation:
                raise AdmissionUnavailable("drain identity mismatch")
            markers=pending(fd,self.prefix)
            occupied=self._occupied()
            return {"drain_id":drain_id,"status":"broker_drained" if not markers and not occupied else "draining_or_unresolved",
                    "inflight_markers":len(markers),"occupied_slots":occupied,
                    "all_client_dispatch_drain_verified":False,"mutation_authorized":False}

    def release_after_requalification(self,drain_id,verify):
        """Only a new owner-provisioned generation can reopen dispatch.

        The trusted verify callback must establish old-generation reconciliation,
        exclusive client mediation and replacement runtime acceptance. It must
        not call a broker or recursively take this gate. Never release on TTL.
        """
        with self._gate() as fd:
            m=self._read(fd)
            self._auth("release",m)
            if (m["drain_id"]!=drain_id or self.ledger.generation<=m["generation"]
                or pending(fd,self.prefix) or self._occupied()
                or verify(m.copy(),self.ledger) is not True):
                raise AdmissionUnavailable("maintenance reconciliation incomplete")
            self._auth("release",m)
            os.unlink(self.name,dir_fd=fd);os.fsync(fd)
