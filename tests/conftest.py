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


# ----------------------------------------------------------------- service fixtures
from pathlib import Path  # noqa: E402

from memfab import auth as _auth  # noqa: E402
from memfab import config as _config  # noqa: E402
from memfab.ingest.pipeline import IngestService  # noqa: E402
from memfab.store import db as _db  # noqa: E402
from memfab.store.raw import RawStore  # noqa: E402


class Stack:
    """Database + raw store + ingest service over a temp workspace (no HTTP)."""

    def __init__(self, ws: Path):
        self.ws = ws
        self.cfg = _config.load_config(None, env={})
        _db.migrate(ws / "memory.db")
        self.db = _db.Database(ws / "memory.db")
        self.raw = RawStore(ws, durability="flush")
        self.ingest = IngestService(self.db, self.raw, self.cfg)
        self.registry = _auth.ClientRegistry(self.db, ws / "clients")
        self.dev = _auth.Client("dev", ["dev/*", "user/prefs"], ["dev/*"], user_facing=True)
        self.tool = _auth.Client("tool", ["dev/*"], ["dev/*"], user_facing=False)

    def open(self, ns="dev/jarvis", kind="coding_session", client=None, **kw):
        return self.ingest.open_stream(client or self.dev, {"namespace": ns, "kind": kind, **kw})

    def ev(self, stream_id, role, content="", kind=None, client=None, **kw):
        body = {"stream_id": stream_id, "role": role, "kind": kind or ("tool_call" if role == "tool_call" else
                "tool_result" if role == "tool_result" else "message"), "content": content, **kw}
        r = self.ingest.ingest(client or self.dev, body)["results"][0]
        return r

    def close(self):
        self.db.close()
        self.raw.close()


@pytest.fixture
def stack(tmp_path):
    s = Stack(tmp_path)
    yield s
    s.close()
