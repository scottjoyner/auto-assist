"""MC-010F: synthetic grayscale media handoff; no external application I/O."""
from dataclasses import dataclass
import hashlib
import sys

from subprocess_reference import Outcome, Request, execute
from worker_receipt import Receipt, tag, verify

RECIPE = b"mc-pgm-invert-v1\0"
MAX_PIXELS = 1024
# Fixed trusted child program; no worker-provided code or paths.
CHILD = "import sys; w,h=map(int,sys.argv[1:3]); p=bytes.fromhex(sys.argv[3]); sys.stdout.buffer.write(('P5\\n%d %d\\n255\\n'%(w,h)).encode()+p.translate(bytes(range(255,-1,-1))))"


def digest(data):
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Source:
    width: int
    height: int
    pixels: bytes

    def __post_init__(self):
        if (type(self.width) is not int or type(self.height) is not int or
                not 1 <= self.width <= MAX_PIXELS or not 1 <= self.height <= MAX_PIXELS or
                self.width * self.height > MAX_PIXELS or type(self.pixels) is not bytes or
                len(self.pixels) != self.width * self.height):
            raise ValueError("invalid bounded grayscale source")

    def pgm(self):
        return self.header() + self.pixels

    def header(self):
        return f"P5\n{self.width} {self.height}\n255\n".encode("ascii")

    def job(self):
        return digest(RECIPE + bytes.fromhex(digest(self.pgm())))


@dataclass(frozen=True)
class Handoff:
    source_sha256: str
    artifact: bytes
    receipt: Receipt
    signature: bytes


def produce(source, worker, epoch, key, *, timeout_s=5):
    """Run a fixed transform in a bounded child; sign only successful output."""
    if type(source) is not Source:
        raise ValueError("typed source required")
    result = execute(Request((sys.executable, "-I", "-c", CHILD, str(source.width),
                              str(source.height), source.pixels.hex()),
                             timeout_s=timeout_s, max_output_bytes=len(source.pgm())))
    if result.outcome is not Outcome.OK or result.returncode != 0 or result.stderr:
        raise RuntimeError("fixture execution failed")
    receipt = Receipt(worker, source.job(), epoch, digest(result.stdout), len(result.stdout))
    return Handoff(digest(source.pgm()), result.stdout, receipt, tag(receipt, key))


def verify_handoff(source, handoff, *, worker, epoch, key):
    """Independent consumer verifies exact expected recipe output and receipt."""
    if type(source) is not Source or type(handoff) is not Handoff or type(handoff.receipt) is not Receipt:
        raise ValueError("typed handoff required")
    expected = source.header() + bytes(255 - p for p in source.pixels)
    if handoff.source_sha256 != digest(source.pgm()) or handoff.artifact != expected:
        raise ValueError("source or recipe output mismatch")
    if not verify(handoff.receipt, handoff.signature, assignment=(worker, source.job(), epoch),
                  key=key, payload=handoff.artifact):
        raise ValueError("handoff authentication failed")
    return True


def accept(store, source, handoff, *, worker, epoch, key_for_worker, sample_tick):
    """Verify independently, then use existing atomic completion (always HOLD)."""
    verify_handoff(source, handoff, worker=worker, epoch=epoch, key=key_for_worker(worker))
    return store.complete_worker(handoff.receipt, handoff.signature, key_for_worker=key_for_worker,
                                 payload=handoff.artifact, sample_tick=sample_tick)


def audit_handoff(store, source, *, worker, epoch, key_for_worker):
    """Recheck stored authenticated output against the caller's original source.

    Source bytes are supplied by the trusted caller, not persisted here. No
    subprocess or clock advance is needed to audit the historical result.
    """
    if type(source) is not Source:
        raise ValueError("typed source required")
    stored = store.audit_worker(source.job(), key_for_worker=key_for_worker)
    receipt = stored.receipt
    if (receipt.worker, receipt.job, receipt.epoch) != (worker, source.job(), epoch):
        raise ValueError("historical assignment mismatch")
    if stored.payload != source.header() + bytes(255 - p for p in source.pixels):
        raise ValueError("historical recipe output mismatch")
    return Handoff(digest(source.pgm()), stored.payload, receipt, stored.signature)
