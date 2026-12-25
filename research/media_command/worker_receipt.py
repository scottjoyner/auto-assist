"""MC-010E: synthetic symmetric receipt authentication contract."""
from dataclasses import dataclass
import hashlib
import hmac
import re
import struct


def identity(value):
    if type(value) is not str or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', value):
        raise ValueError('invalid identity')
    return value.encode('ascii')


@dataclass(frozen=True)
class Receipt:
    worker: str
    job: str
    epoch: int
    digest: str
    size: int

    def canonical(self):
        worker, job = identity(self.worker), identity(self.job)
        if type(self.epoch) is not int or not 0 <= self.epoch < 2**64:
            raise ValueError('invalid epoch')
        if type(self.size) is not int or not 0 < self.size <= 2**20:
            raise ValueError('invalid size')
        if type(self.digest) is not str or not re.fullmatch(r'[0-9a-f]{64}', self.digest):
            raise ValueError('invalid digest')
        return (b'MC-WORKER-RECEIPT\x00\x01' + bytes([len(worker)]) + worker +
                bytes([len(job)]) + job + struct.pack('>QQ', self.epoch, self.size) +
                bytes.fromhex(self.digest))


def tag(receipt, key):
    if type(receipt) is not Receipt or type(key) is not bytes or len(key) != 32:
        raise ValueError('invalid receipt or fixture key')
    return hmac.digest(key, receipt.canonical(), 'sha256')


def verify(receipt, signature, *, assignment, key, payload):
    """Assignment is trusted (worker, job, epoch); key is bound to that worker.

    Pure verification only: caller must fence completion and replay atomically.
    """
    expected = tag(receipt, key)
    if type(signature) is not bytes or not hmac.compare_digest(expected, signature):
        return False
    if assignment != (receipt.worker, receipt.job, receipt.epoch):
        return False
    return (type(payload) is bytes and len(payload) == receipt.size and
            hmac.compare_digest(hashlib.sha256(payload).hexdigest(), receipt.digest))
