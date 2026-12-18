"""A bare service plus helpers to plant sleep-eligible (non-S0) items."""
import json
from pathlib import Path

import pytest

from memfab import config as cfgmod, ids, paths as pathsmod, timeutil
from memfab.service import MemoryService
from memfab.sleep import guards
from memfab.store import memory as M


class Rig:
    def __init__(self, root: Path):
        mod = root / "mod"
        mod.mkdir(parents=True, exist_ok=True)
        p = pathsmod.resolve(module_dir=mod, env={}, workspace_override=str(root / "ws"))
        cfg = cfgmod.load_config(None, env={"MEMFAB_SERVER__DURABILITY": "flush", "MEMFAB_CORE__ENABLED": "false",
                                            "MEMFAB_MODELS__EMBEDDER": "hash"})
        self.svc = MemoryService(p, cfg)
        self.n = 0

    def add(self, text: str, *, ns="dev/jarvis", subtype="decision", trust="S2", importance=0.6, status="active",
            entity: str | None = None, kind="project", day: str | None = None, evidence=None, **kw) -> str:
        def _w(c):
            ents = []
            if entity:
                ents = [(M.resolve_entity(c, ns, entity, kind), "subject")]
            return M.insert_item(c, namespace=ns, type="fact", subtype=subtype, text=text, importance=importance,
                                 trust=trust, privacy=kw.pop("privacy", "normal"), source_module="tests",
                                 extractor="test", status=status, entities=ents, evidence=evidence or [],
                                 recorded_at=day, valid_from=kw.pop("valid_from", day), **kw)
        mid = self.svc.db.write(_w)
        self.svc.embed.drain()
        return mid

    def run(self, kind="sleep") -> str:
        rid = ids.new_id("run")
        self.svc.db.write(lambda c: c.execute("INSERT INTO run(run_id, kind, started_at, status) VALUES (?,?,?, 'running')",
                                              (rid, kind, timeutil.now_iso())))
        return rid

    def sums(self):
        return self.svc.db.write(lambda c: guards.checksums(c))

    def row(self, mem_id):
        return self.svc.db.query_one("SELECT * FROM memory WHERE mem_id=?", (mem_id,))


@pytest.fixture
def rig(tmp_path):
    r = Rig(tmp_path)
    yield r
    timeutil.set_clock(None)
    r.svc.close()
