"""Private, durable receipts for trusted exact operations.

The owner provisions a private local directory. The store does not authorize
requests, authenticate database provenance, or protect against rollback by
the same OS principal. Historical retrieval is deliberately not a fresh read.
"""
import fcntl
import json
import os
import stat
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from .lfm3_exact_tools import ExactToolHold, FilterGrant, _digest

MAX_RECEIPT=300*1024

def encode(v):
    return json.dumps(v,sort_keys=True,separators=(",",":"),allow_nan=False).encode()

def key(grant):
    if not isinstance(grant,FilterGrant):raise ExactToolHold("invalid receipt grant")
    return _digest([grant.principal,grant.request_id])+".exact.json"

def validate(grant,record):
    if (not isinstance(record,dict) or set(record)!={"schema","grant_sha256","response"}
        or record["schema"]!="lfm3-exact-receipt.v1"
        or record["grant_sha256"]!=_digest(asdict(grant))):
        raise ExactToolHold("receipt grant conflict")
    r=record["response"]
    if (not isinstance(r,dict) or set(r)!={"schema","operation","request_id","receipt_sha256",
            "result","model_calls","admission_granted"}
        or r["schema"]!="lfm3-exact-tool-result.v1" or r["operation"]!="structured_batch_filter"
        or r["request_id"]!=grant.request_id or type(r["model_calls"]) is not int
        or r["model_calls"]!=0 or r["admission_granted"] is not False
        or r["receipt_sha256"]!=_digest({"operation":r["operation"],"grant":asdict(grant),"result":r["result"]})):
        raise ExactToolHold("receipt integrity failure")
    result=r["result"]
    if (not isinstance(result,dict) or set(result)!={"schema","source_sha256","source_rows","selection",
            "total_units","status","inference_calls","admission_granted"}
        or result["schema"]!="heavy-exact-filter.v1"
        or result["source_sha256"]!=grant.contract.source_sha256
        or type(result["source_rows"]) is not int or result["source_rows"]!=grant.contract.expected_rows
        or result["status"]!="verified_against_supplied_source"
        or type(result["inference_calls"]) is not int or result["inference_calls"]!=0
        or result["admission_granted"] is not False):
        raise ExactToolHold("receipt source mismatch")
    selection=result["selection"]
    if not isinstance(selection,dict) or set(selection)!={"records"} or not isinstance(selection["records"],list):
        raise ExactToolHold("invalid receipt selection")
    prev=-1;total=0
    for row in selection["records"]:
        if (not isinstance(row,dict) or set(row)!={"id","units"}
            or type(row["id"]) is not int or not prev<row["id"]<grant.contract.expected_rows
            or type(row["units"]) is not int or not 0<=row["units"]<=10**12):
            raise ExactToolHold("invalid receipt record")
        prev=row["id"];total+=row["units"]
    if type(result["total_units"]) is not int or result["total_units"]!=total:
        raise ExactToolHold("receipt aggregate mismatch")
    return r

class ReceiptStore:
    def __init__(self,directory):
        self.root=Path(directory)
        if not self.root.is_absolute():raise ExactToolHold("absolute receipt directory required")
        with self._directory(initial=True) as fd:
            s=os.fstat(fd);self.identity=(s.st_dev,s.st_ino)

    @contextmanager
    def _directory(self,initial=False):
        fd=os.open(self.root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            s=os.fstat(fd)
            if (s.st_uid!=os.geteuid() or s.st_mode&0o077
                or not initial and (s.st_dev,s.st_ino)!=self.identity):
                raise ExactToolHold("receipt directory custody changed")
            yield fd
        finally:os.close(fd)

    @contextmanager
    def _locked_directory(self):
        """Serialize publication and reads across threads and processes.

        The temporary hard-link used for create-only publication changes the
        inode ctime when its staging link is removed. Without a directory
        lock, a concurrent reader can mistake that legitimate link-count
        transition for in-place receipt mutation.
        """
        with self._directory() as fd:
            locked=False
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                locked=True
                current=os.stat(self.root,follow_symlinks=False)
                if (not stat.S_ISDIR(current.st_mode)
                        or (current.st_dev,current.st_ino)!=self.identity):
                    raise ExactToolHold("receipt directory path changed")
                yield fd
            finally:
                if locked:
                    fcntl.flock(fd, fcntl.LOCK_UN)

    def _read(self,fd,grant):
        f=os.open(key(grant),os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK,dir_fd=fd)
        with os.fdopen(f,"rb") as h:
            s=os.fstat(h.fileno())
            if not stat.S_ISREG(s.st_mode) or s.st_uid!=os.geteuid() or s.st_mode&0o077 or not 0<s.st_size<=MAX_RECEIPT:
                raise ExactToolHold("invalid receipt object custody")
            raw=h.read(MAX_RECEIPT+1)
            end=os.fstat(h.fileno())
            before=(s.st_size,s.st_mtime_ns,s.st_ctime_ns)
            after=(end.st_size,end.st_mtime_ns,end.st_ctime_ns)
            if len(raw)!=s.st_size or before!=after:
                raise ExactToolHold("receipt object changed")
        record=json.loads(raw)
        if encode(record)!=raw:raise ExactToolHold("noncanonical receipt")
        return validate(grant,record)

    def get(self,grant):
        try:
            with self._locked_directory() as fd:
                try:return self._read(fd,grant)
                except FileNotFoundError:return None
        except ExactToolHold:raise
        except Exception as e:raise ExactToolHold("receipt read unavailable") from e

    def put(self,grant,response):
        record={"schema":"lfm3-exact-receipt.v1","grant_sha256":_digest(asdict(grant)),"response":response}
        validate(grant,record)
        raw=encode(record)
        if len(raw)>MAX_RECEIPT:raise ExactToolHold("receipt exceeds bound")
        try:
            with self._locked_directory() as fd:
                tmp=".receipt-"+uuid4().hex
                f=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600,dir_fd=fd)
                try:
                    with os.fdopen(f,"wb") as h:
                        h.write(raw);h.flush();os.fsync(h.fileno())
                    try:os.link(tmp,key(grant),src_dir_fd=fd,dst_dir_fd=fd,follow_symlinks=False)
                    except FileExistsError:
                        if self._read(fd,grant)!=response:
                            raise ExactToolHold("receipt request conflict")
                    os.fsync(fd)
                finally:
                    os.unlink(tmp,dir_fd=fd);os.fsync(fd)
        except ExactToolHold:raise
        except Exception as e:raise ExactToolHold("receipt publication unavailable") from e
        return response
