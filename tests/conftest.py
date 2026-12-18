import pytest

from memfab import timeutil


class FrozenClock:
    def __init__(self):
        self._orig = timeutil._clock

    def set(self, iso: str):
        dt = timeutil.parse_iso(iso)
        timeutil.set_clock(lambda: dt)
        self._dt = dt

    def advance(self, **kw):
        from datetime import timedelta
        self._dt = self._dt + timedelta(**kw)
        dt = self._dt
        timeutil.set_clock(lambda: dt)


@pytest.fixture
def frozen_clock():
    c = FrozenClock()
    c.set("2026-12-18T09:00:00.000Z")
    yield c
    timeutil.set_clock(None)
