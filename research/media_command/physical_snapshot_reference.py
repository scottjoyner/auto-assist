"""MC-010H: bounded, terminal-only local SQLite snapshot recovery."""
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time

from clock_reference import tick, MAX_TICK
from provenance_reference import Audit, audit
from restart_reference import unpack

MAX_BYTES = 4 * 1024 * 1024
MAX_JOBS = 64


@dataclass(frozen=True)
class Pin:
    sha256: str
    size: int
    history: Audit
    epoch: int
    clock: int

    def __post_init__(self):
        if (type(self.sha256) is not str or not re.fullmatch(r'[0-9a-f]{64}', self.sha256) or
                type(self.size) is not int or not 0 < self.size <= MAX_BYTES or
                type(self.history) is not Audit or type(self.history.count) is not int or
                not 0 <= self.history.count <= MAX_JOBS or type(self.history.digest) is not str or
                not re.fullmatch(r'[0-9a-f]{64}', self.history.digest)):
            raise ValueError('invalid snapshot pin')
        if tick(self.epoch) == MAX_TICK or tick(self.clock) == MAX_TICK:
            raise ValueError('exhausted snapshot coordinator')


def read_bounded(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_BYTES:
            raise ValueError('snapshot size or file type refused')
        data = f.read(MAX_BYTES + 1)
        if len(data) != info.st_size or len(data) > MAX_BYTES:
            raise ValueError('snapshot size changed')
        return data


def inspect(path, key_for_worker):
    """Private, quiescent staging file only; never inspect an unpinned import."""
    data = read_bounded(path)
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.1)
    try:
        if db.execute('PRAGMA journal_mode').fetchone() != ('delete',):
            raise ValueError('snapshot journal mode refused')
        states = db.execute('SELECT id,epoch,clock FROM coordinator LIMIT 2').fetchall()
        if len(states) != 1 or states[0][0] != 1:
            raise ValueError('invalid coordinator state')
        epoch, clock = map(unpack, states[0][1:])
        count = db.execute('SELECT count(*) FROM completion').fetchone()[0]
        if count > MAX_JOBS:
            raise ValueError('snapshot job budget exceeded')
        if db.execute("SELECT 1 FROM lease WHERE state!='expired' LIMIT 1").fetchone():
            raise ValueError('active lease refused')
        for table in ('lease', 'worker_assignment'):
            if (db.execute('SELECT job FROM '+table+' EXCEPT SELECT job FROM completion').fetchone() or
                    db.execute('SELECT job FROM completion EXCEPT SELECT job FROM '+table).fetchone()):
                raise ValueError('nonterminal or incomplete job refused')
        for old_epoch, expiry in db.execute('SELECT epoch,expiry FROM lease'):
            if unpack(old_epoch) > epoch or unpack(expiry) == MAX_TICK:
                raise ValueError('invalid historical lease')
    finally:
        db.close()
    history = audit(path, key_for_worker)
    if history.count != count:
        raise ValueError('snapshot count mismatch')
    return Pin(hashlib.sha256(data).hexdigest(), len(data), history, epoch, clock)


def publish(staged, destination):
    """No-clobber atomic link on a trusted local filesystem, then fsync."""
    for suffix in ('-wal', '-shm', '-journal'):
        if os.path.lexists(str(destination) + suffix):
            raise FileExistsError('destination sidecar exists')
    with staged.open('rb') as f:
        os.fsync(f.fileno())
    os.link(staged, destination)
    fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def export(source, destination, *, expected_history, key_for_worker):
    """Use SQLite backup API; source is a trusted local reference store."""
    if type(expected_history) is not Audit:
        raise ValueError('trusted expected history required')
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / 'snapshot.sqlite'
        src = sqlite3.connect(source.resolve().as_uri() + '?mode=ro', uri=True, timeout=0.1)
        try:
            page_size = src.execute('PRAGMA page_size').fetchone()[0]
            if src.execute('PRAGMA page_count').fetchone()[0] * page_size > MAX_BYTES:
                raise ValueError('source exceeds snapshot budget')
            dest = sqlite3.connect(staged)
            try:
                deadline = time.monotonic() + 5
                def progress(status, remaining, total):
                    if total * page_size > MAX_BYTES or time.monotonic() > deadline:
                        raise RuntimeError('backup budget exceeded')
                src.backup(dest, pages=32, progress=progress, sleep=0.01)
                if dest.execute('PRAGMA journal_mode=DELETE').fetchone() != ('delete',):
                    raise RuntimeError('cannot seal snapshot')
            finally:
                dest.close()
        finally:
            src.close()
        pin = inspect(staged, key_for_worker)
        if pin.history != expected_history:
            raise ValueError('trusted history mismatch')
        publish(staged, destination)
        return pin


def restore(snapshot, destination, *, pin, key_for_worker):
    """Verify trusted raw pin before opening SQLite; never resume active work."""
    if type(pin) is not Pin:
        raise ValueError('trusted snapshot pin required')
    data = read_bounded(snapshot)
    if (len(data), hashlib.sha256(data).hexdigest()) != (pin.size, pin.sha256):
        raise ValueError('snapshot byte pin mismatch')
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        staged = Path(tmp) / 'restore.sqlite'
        staged.write_bytes(data)
        if inspect(staged, key_for_worker) != pin:
            raise ValueError('snapshot logical pin mismatch')
        publish(staged, destination)
    return pin
