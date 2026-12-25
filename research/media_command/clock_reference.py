"""MC-010 isolated coordinator clock reference; no graph or network I/O."""
from dataclasses import dataclass
from typing import Callable

MAX_TICK = (1 << 64) - 1


def tick(value: int) -> int:
    if type(value) is not int or not 0 <= value <= MAX_TICK:
        raise ValueError("invalid tick")
    return value


@dataclass(frozen=True)
class RestartPlan:
    previous: int
    advance_to: int


def restart_plan(previous: int, active_expiries: tuple[int, ...]) -> RestartPlan:
    """Expire all prior active leases before admitting new work.

    Caller must hold exclusive coordinator authority and obtain a complete,
    consistent lease census. This does not fence external worker effects.
    """
    previous = tick(previous)
    expiries = tuple(tick(x) for x in active_expiries)
    target = max((previous, *expiries))
    if target == MAX_TICK:
        raise OverflowError("clock exhausted")
    return RestartPlan(previous, target)


class CoordinatorClock:
    def __init__(self, plan: RestartPlan, persist: Callable[[int], int], monotonic_ns: Callable[[], int]):
        self._persist = persist
        self._monotonic = monotonic_ns
        self._base = tick(plan.advance_to)
        if self._base < tick(plan.previous) or self._base == MAX_TICK:
            raise ValueError("invalid restart plan")
        self._origin = self._last_sample = monotonic_ns()
        self._last_tick = self._base
        self._failed = False
        self._commit(self._base)

    def _commit(self, target: int) -> int:
        try:
            observed = tick(self._persist(target))
            if observed != target:
                raise RuntimeError("durable clock readback mismatch")
        except Exception:
            self._failed = True
            raise
        self._last_tick = target
        return target

    def advance(self) -> int:
        if self._failed:
            raise RuntimeError("clock held after persistence failure")
        sample = self._monotonic()
        if sample < self._last_sample:
            self._failed = True
            raise RuntimeError("monotonic clock regressed")
        self._last_sample = sample
        target = self._base + (sample - self._origin) // 1_000_000
        if target >= MAX_TICK:
            self._failed = True
            raise OverflowError("clock exhausted")
        return self._commit(max(self._last_tick, target))
