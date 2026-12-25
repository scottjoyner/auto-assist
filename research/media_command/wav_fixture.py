"""MC-010F: bounded synthetic WAV processing and independent output oracle."""
from dataclasses import dataclass
import hashlib
import struct
import sys

from subprocess_reference import Outcome, Request, execute
from worker_receipt import Receipt, tag

# Fixed trusted program, not a caller-supplied command or script.
CHILD = '''import io, struct, sys, wave
source = bytes.fromhex(sys.argv[1])
frames = b''.join(struct.pack('<h', x[0] // 2) for x in struct.iter_unpack('<h', source))
out = io.BytesIO()
with wave.open(out, 'wb') as w:
    w.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
    w.writeframes(frames)
sys.stdout.buffer.write(out.getvalue())
'''


@dataclass(frozen=True)
class Plan:
    pcm: bytes

    def __post_init__(self):
        if type(self.pcm) is not bytes or not 2 <= len(self.pcm) <= 4096 or len(self.pcm) % 2:
            raise ValueError('invalid synthetic PCM')

    @property
    def job(self):
        return hashlib.sha256(b'MC-WAV-HALF-S16LE-8000-V1\x00' + self.pcm).hexdigest()

    def expected(self):
        # Independent RIFF construction rather than invoking the worker or wave.
        data = bytearray()
        for i in range(0, len(self.pcm), 2):
            value = int.from_bytes(self.pcm[i:i+2], 'little', signed=True)
            data.extend((value // 2).to_bytes(2, 'little', signed=True))
        n = len(data)
        return (b'RIFF' + struct.pack('<I', 36+n) + b'WAVEfmt ' +
                struct.pack('<IHHIIHH', 16, 1, 1, 8000, 16000, 2, 16) +
                b'data' + struct.pack('<I', n) + bytes(data))


def run_fixture(plan, worker, epoch, key):
    if type(plan) is not Plan:
        raise ValueError('typed plan required')
    result = execute(Request((sys.executable, '-I', '-c', CHILD, plan.pcm.hex()),
                             timeout_s=5, max_output_bytes=len(plan.pcm)+44))
    if result.outcome is not Outcome.OK or result.stderr or result.returncode != 0:
        raise RuntimeError('worker execution failed')
    payload = result.stdout
    receipt = Receipt(worker, plan.job, epoch, hashlib.sha256(payload).hexdigest(), len(payload))
    return receipt, tag(receipt, key), payload


def admit(store, plan, receipt, signature, payload, *, key_for_worker, sample_tick):
    if type(plan) is not Plan or type(receipt) is not Receipt or receipt.job != plan.job:
        raise ValueError('plan binding mismatch')
    if type(payload) is not bytes or payload != plan.expected():
        raise ValueError('independent WAV oracle mismatch')
    return store.complete_worker(receipt, signature, key_for_worker=key_for_worker,
                                 payload=payload, sample_tick=sample_tick)


def audit_wav(store, plan, *, worker, epoch, key_for_worker):
    """Verify historical WAV custody against the caller's original PCM plan.

    The plan is not recovered from storage. No worker execution, clock advance
    or publication is performed by this read-side fixture.
    """
    if type(plan) is not Plan:
        raise ValueError('typed plan required')
    if type(worker) is not str or type(epoch) is not int:
        raise ValueError('invalid expected assignment')
    stored = store.audit_worker(plan.job, key_for_worker=key_for_worker)
    if (stored.receipt.worker, stored.receipt.job, stored.receipt.epoch) != (worker, plan.job, epoch):
        raise ValueError('historical assignment mismatch')
    if stored.payload != plan.expected():
        raise ValueError('historical WAV oracle mismatch')
    return stored
