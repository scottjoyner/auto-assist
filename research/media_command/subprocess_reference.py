"""MC-010B: bounded POSIX subprocess reference for trusted local fixtures."""
from dataclasses import dataclass
from enum import Enum
import math
import os
import selectors
import signal
import subprocess
import time


class Outcome(str, Enum):
    OK = "ok"
    EXIT_ERROR = "exit_error"
    TIMEOUT = "timeout"
    OUTPUT_LIMIT = "output_limit"
    SPAWN_ERROR = "spawn_error"


@dataclass(frozen=True)
class Request:
    argv: tuple[str, ...]
    timeout_s: float = 5.0
    max_output_bytes: int = 65536

    def __post_init__(self):
        if (type(self.argv) is not tuple or not self.argv or
                any(type(a) is not str or "\0" in a for a in self.argv) or
                not os.path.isabs(self.argv[0])):
            raise ValueError("absolute executable and literal argv required")
        if (type(self.timeout_s) not in (int, float) or
                not 0 < self.timeout_s <= 60 or not math.isfinite(self.timeout_s)):
            raise ValueError("invalid timeout")
        if type(self.max_output_bytes) is not int or not 1 <= self.max_output_bytes <= 1048576:
            raise ValueError("invalid output limit")


@dataclass(frozen=True)
class Receipt:
    outcome: Outcome
    returncode: int | None
    stdout: bytes
    stderr: bytes


def execute(request: Request) -> Receipt:
    """No shell, inherited environment, stdin, or unbounded captured output.

    POSIX only; trusted commands only, not a security sandbox. Timeout covers
    post-spawn work; cleanup has a separate one-second reap budget. Escaped
    descendants and external side effects are outside this reference contract.
    """
    if type(request) is not Request:
        raise ValueError("typed request required")
    Request.__post_init__(request)
    if os.name != "posix":
        raise NotImplementedError("POSIX reference only")
    try:
        p = subprocess.Popen(request.argv, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             env={}, start_new_session=True, shell=False)
    except OSError:
        return Receipt(Outcome.SPAWN_ERROR, None, b"", b"")
    deadline = time.monotonic() + request.timeout_s
    buffers = [bytearray(), bytearray()]
    outcome = None
    try:
        with selectors.DefaultSelector() as sel:
            for i, pipe in enumerate((p.stdout, p.stderr)):
                os.set_blocking(pipe.fileno(), False)
                sel.register(pipe, selectors.EVENT_READ, i)
            while sel.get_map() and outcome is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    outcome = Outcome.TIMEOUT
                    break
                for key, _ in sel.select(remaining):
                    room = request.max_output_bytes - sum(map(len, buffers))
                    try:
                        chunk = os.read(key.fd, min(8192, room + 1))
                    except BlockingIOError:
                        continue
                    if not chunk:
                        sel.unregister(key.fileobj)
                        continue
                    buffers[key.data].extend(chunk[:room])
                    if len(chunk) > room:
                        outcome = Outcome.OUTPUT_LIMIT
                        break
            if outcome is None:
                try:
                    p.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    outcome = Outcome.TIMEOUT
            if outcome is None:
                outcome = Outcome.OK if p.returncode == 0 else Outcome.EXIT_ERROR
    finally:
        try:
            if p.returncode is None:
                try:
                    os.killpg(p.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                p.wait(timeout=1)
        finally:
            p.stdout.close()
            p.stderr.close()
    return Receipt(outcome, p.returncode, bytes(buffers[0]), bytes(buffers[1]))
