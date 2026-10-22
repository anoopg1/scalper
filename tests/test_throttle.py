import asyncio

import pytest

from kite_scalp.throttle import RateLimiter


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.t += s


async def test_allows_burst_then_waits():
    clock = FakeClock()
    rl = RateLimiter(3, 1.0, clock=clock, sleep=clock.sleep)
    starts = []
    for _ in range(7):
        await rl.acquire()
        starts.append(clock.t)
    assert starts == [0, 0, 0, 1, 1, 1, 2]


async def test_never_more_than_max_in_any_window():
    clock = FakeClock()
    rl = RateLimiter(9, 1.0, clock=clock, sleep=clock.sleep)
    starts = []
    for _ in range(50):
        await rl.acquire()
        starts.append(clock.t)
        clock.t += 0.03
    for s in starts:
        assert sum(1 for x in starts if s <= x < s + 1.0) <= 9


async def test_concurrent_callers_are_serialised():
    clock = FakeClock()
    rl = RateLimiter(2, 1.0, clock=clock, sleep=clock.sleep)
    await asyncio.gather(*(rl.acquire() for _ in range(6)))
    assert clock.t == 2.0


def test_rejects_bad_config():
    with pytest.raises(ValueError):
        RateLimiter(0)
