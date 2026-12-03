"""Bounded exact evidence adapter for owner-pinned SQLite snapshots.

Only standalone, immutable snapshot bytes are supported, not a live WAL
database or arbitrary SQL. Owner must establish source completeness and
authenticate the snapshot independently. No paths or SQL from clients.
"""
from dataclasses import dataclass
import hashlib
import json
import re
import sqlite3
import time

from .heavy_agent_exact_filter import ExactFilter, select
from .lfm3_exact_tools import ExactToolHold

MAX_DB=16*1024*1024

@dataclass(frozen=True)
class SnapshotPin:
    database_sha256:str
    rows_sha256:str
    expected_rows:int

    def __post_init__(self):
        if (any(not isinstance(v,str) or not re.fullmatch(r"[0-9a-f]{64}",v)
                for v in (self.database_sha256,self.rows_sha256))
            or type(self.expected_rows) is not int or not 1<=self.expected_rows<=20000):
            raise ExactToolHold("invalid database snapshot pin")

class SQLiteEvidence:
    def __init__(self,pins,read_snapshot):
        self.pins=dict(pins)
        if (not 1<=len(self.pins)<=128 or any(not isinstance(k,str) or
            not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}",k) or not isinstance(v,SnapshotPin)
            for k,v in self.pins.items()) or not callable(read_snapshot)):
            raise ExactToolHold("invalid reviewed database inventory")
        self.read_snapshot=read_snapshot

    def __call__(self,source_id):
        pin=self.pins.get(source_id)
        if pin is None:raise ExactToolHold("unknown database snapshot")
        try:
            raw=self.read_snapshot(source_id)
            if (not isinstance(raw,bytes) or not 100<=len(raw)<=MAX_DB
                or raw[:16]!=b"SQLite format 3\x00" or raw[18:20]!=b"\x01\x01"
                or hashlib.sha256(raw).hexdigest()!=pin.database_sha256):
                raise ExactToolHold("database snapshot identity mismatch")
            conn=sqlite3.connect(":memory:")
            try:
                conn.deserialize(raw)
                conn.execute("PRAGMA trusted_schema=OFF")
                conn.execute("PRAGMA query_only=ON")
                deadline=time.monotonic()+2
                steps=0
                def progress():
                    nonlocal steps
                    steps+=1000
                    return int(steps>2_000_000 or time.monotonic()>=deadline)
                conn.set_progress_handler(progress,1000)
                # A view, virtual table or generated column is not the fixed
                # plain table contract. No arbitrary SQL is accepted.
                tables=conn.execute("PRAGMA main.table_list").fetchall()
                matching=[r for r in tables if r[0]=="main" and r[1]=="evidence_records"]
                if len(matching)!=1 or matching[0][2]!="table":
                    raise ExactToolHold("unsupported evidence table")
                cols=conn.execute("PRAGMA main.table_xinfo(evidence_records)").fetchall()
                if [(r[1],r[2].upper(),r[6]) for r in cols]!=[
                    ("id","INTEGER",0),("batch","TEXT",0),("units","INTEGER",0)]:
                    raise ExactToolHold("unsupported evidence columns")
                def auth(action,a,b,db,source):
                    if action==sqlite3.SQLITE_SELECT and source is None:return sqlite3.SQLITE_OK
                    if (action==sqlite3.SQLITE_READ and a=="evidence_records" and
                        b in ("id","batch","units") and db=="main" and source is None):
                        return sqlite3.SQLITE_OK
                    return sqlite3.SQLITE_DENY
                conn.set_authorizer(auth)
                rows=conn.execute("SELECT id,batch,units FROM main.evidence_records ORDER BY id LIMIT ?",
                                  (pin.expected_rows+1,)).fetchall()
                if len(rows)!=pin.expected_rows or time.monotonic()>=deadline:
                    raise ExactToolHold("database row coverage mismatch")
                payload=json.dumps([dict(zip(("id","batch","units"),r)) for r in rows],
                    separators=(",",":"),ensure_ascii=True,allow_nan=False).encode()
                # Validate the entire typed row set and exact canonical digest.
                select(payload,ExactFilter(pin.rows_sha256,pin.expected_rows,"_validation"))
                return payload
            finally:conn.close()
        except ExactToolHold:raise
        except Exception as exc:
            raise ExactToolHold("database evidence unavailable") from exc
