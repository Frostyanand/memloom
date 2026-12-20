import json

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
        self.cfg = _config.load_config(None, env={"MEMFAB_OBSERVER__MIN_GROUNDING": "0"})   # scripted outputs are not worded from the slice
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


# ----------------------------------------------------------------- HTTP fixtures
from fastapi.testclient import TestClient  # noqa: E402

from memfab import paths as _paths  # noqa: E402
from memfab.api.app import create_app  # noqa: E402
from memfab.service import MemoryService  # noqa: E402


class Http:
    def __init__(self, tmp: Path, env: dict | None = None):
        mod = tmp / "mod"
        mod.mkdir()
        p = _paths.resolve(module_dir=mod, env={}, workspace_override=str(tmp / "ws"))
        cfg = _config.load_config(None, env={"MEMFAB_SERVER__DURABILITY": "flush", "MEMFAB_OBSERVER__MIN_GROUNDING": "0", **(env or {})})
        self.svc = MemoryService(p, cfg)
        self.app = create_app(self.svc)
        self.client = TestClient(self.app, base_url="http://127.0.0.1")
        self.client.__enter__()
        self.tokens = dict(self.svc.first_run_tokens)

    def h(self, who: str) -> dict:
        return {"Authorization": f"Bearer {self.tokens[who]}"}

    def req(self, method, path, who="Portable_Agentic-dev-kit", **kw):
        return self.client.request(method, path, headers=self.h(who), **kw)

    def close(self):
        self.client.__exit__(None, None, None)


@pytest.fixture
def http(tmp_path):
    h = Http(tmp_path)
    yield h
    h.close()


# ----------------------------------------------------------------- live server (real socket)
import socket  # noqa: E402
import threading  # noqa: E402
import time as _time  # noqa: E402

import uvicorn  # noqa: E402


class Live:
    def __init__(self, tmp: Path):
        mod = tmp / "mod"
        mod.mkdir(exist_ok=True)
        self.workspace = tmp / "ws"
        p = _paths.resolve(module_dir=mod, env={}, workspace_override=str(self.workspace))
        cfg = _config.load_config(None, env={"MEMFAB_SERVER__DURABILITY": "flush", "MEMFAB_SLEEP__AUTO_START": "false", "MEMFAB_OBSERVER__MIN_GROUNDING": "0",
                                                       "MEMFAB_SLEEP__NIGHT_WINDOW": "none"})
        self.svc = MemoryService(p, cfg)
        self.app = create_app(self.svc)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", self.port), timeout=0.2).close()
                break
            except OSError:
                _time.sleep(0.05)
        self.tokens = dict(self.svc.first_run_tokens)

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)


@pytest.fixture
def live(tmp_path):
    lv = Live(tmp_path)
    yield lv
    lv.stop()


# ----------------------------------------------------------------- plan 25.2: PrivateStr registry guard
@pytest.fixture(autouse=True)
def _private_str_never_left_the_device():
    """Every FakeCloudRouter created during a test is checked at teardown: no registered PrivateStr may appear in any
    request body it stored."""
    from memfab.sched import egress
    from tests.fakes import servers

    made: list = []
    orig = servers.FakeCloudRouter.__init__

    def init(self, *a, **k):
        orig(self, *a, **k)
        made.append(self)

    servers.FakeCloudRouter.__init__ = init
    egress.track_private(True)
    try:
        yield
        reg = egress.registry()
        for r in made:
            blob = r.all_text()
            leaked = [x for x in reg if x in blob or json.dumps(x, ensure_ascii=False)[1:-1] in blob]
            assert not leaked, f"PrivateStr leaked to the cloud router: {leaked[:3]}"
    finally:
        servers.FakeCloudRouter.__init__ = orig
        egress.track_private(False)
