"""Observer service: turns a leased job into a prompt (prepare) and a model answer into stored items (apply)."""
from __future__ import annotations

import json
import logging

from memfab import timeutil
from memfab.errors import ApiError
from memfab.observer import gate, schema as sch, slicer, triggers
from memfab.store import jobs

log = logging.getLogger("memfab.observer")
TIME_LIMIT = {1: 600, 2: 180, 3: 120}


class ObserverService:
    def __init__(self, svc):
        self.svc = svc

    @property
    def cfg(self):
        return self.svc.cfg

    def model_for(self, gear: int) -> str:
        return self.cfg.models.observer_gear1 if gear <= 1 else self.cfg.models.observer_gear2

    def max_tokens(self, gear: int, scale: float) -> int:
        base = self.cfg.observer.max_slice_tokens_gear1 if gear <= 1 else self.cfg.observer.max_slice_tokens_gear2
        return max(500, int(base * scale))

    # ------------------------------------------------------------------ prepare (read side, API process)
    def prepare(self, job, gear: int) -> dict:
        """Build the work package for a leased job. `{"empty": True}` when nothing is left to observe."""
        if job["kind"] != "observe":
            raise ApiError("invalid_request", f"job kind {job['kind']!r} is not handled yet", 400)
        p = jobs.payload(job)
        sl = slicer.build_slice(self.svc.db.read(), p["stream_id"], max_tokens=self.max_tokens(gear, p.get("_slice_scale", 1.0)),
                                cfg=self.cfg)
        if sl is None:
            self.svc.db.write(lambda c: jobs.complete(c, job["job_id"], gear, {"empty": True}))
            return {"empty": True}
        meta = {"ids": sl.ids, "obs_map": sl.obs_map, "from_seq": sl.from_seq, "to_seq": sl.to_seq,
                "tokens": sl.tokens, "remaining": sl.remaining, "stream_id": p["stream_id"]}
        self.svc.db.write(lambda c: c.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?,?)",
                                              (f"jobslice:{job['job_id']}", json.dumps(meta))))
        model = self.model_for(gear)
        return {"empty": False, "job_id": job["job_id"], "gear": gear, "model": model,
                "extractor": slicer.extractor_name(model), "messages": slicer.build_messages(sl),
                "schema": sch.json_schema(), "domain": sl.domain, "slice_tokens": sl.tokens,
                "time_limit_sec": TIME_LIMIT.get(gear, 600),
                "options": {"num_ctx": self.cfg.models.gear1_num_ctx if gear <= 1 else self.cfg.models.gear2_num_ctx,
                            "temperature": 0, "top_p": 1, "seed": 42}}

    # ------------------------------------------------------------------ apply (writer transaction)
    def apply(self, job_id: str, gear: int, output: dict, extractor: str) -> dict:
        row = self.svc.db.query_one("SELECT * FROM job WHERE job_id=?", (job_id,))
        if row is None:
            raise ApiError("not_found", f"job {job_id}", 404)
        kv = self.svc.db.query_one("SELECT v FROM kv WHERE k=?", (f"jobslice:{job_id}",))
        if kv is None:
            raise ApiError("conflict", "no prepared slice for this job (lease expired?)", 409)
        meta = json.loads(kv["v"])

        def _w(conn):
            gi = gate.GateInput(stream_id=meta["stream_id"], slice_map=meta["ids"], obs_map=meta["obs_map"],
                                to_seq=meta["to_seq"], slice_tokens=meta["tokens"], output=output,
                                extractor=extractor, gear=gear, from_seq=meta["from_seq"],
                                raw_text=lambda eid: self.svc.raw_text(eid))
            res = gate.apply_observation(conn, gi, self.cfg)
            jobs.complete(conn, job_id, gear, res.summary())
            conn.execute("DELETE FROM kv WHERE k=?", (f"jobslice:{job_id}",))
            nxt = triggers.next_slice_if_needed(conn, self.cfg, meta["stream_id"])
            return res, nxt

        res, nxt = self.svc.db.write(_w)
        ns = self.svc.db.query_one("SELECT namespace FROM stream WHERE stream_id=?", (meta["stream_id"],))["namespace"]
        for mid in res.added:
            self.svc.bus.publish({"type": "memory_added", "mem_id": mid, "namespace": ns})
        self.svc.metrics.incr("observer_items", len(res.added))
        out = res.summary()
        out["next_job"] = nxt
        return out

    def fail(self, job_id: str, error: str, *, gear: int, kind: str = "error") -> dict:
        if kind == "preempted":
            self.svc.db.write(lambda c: jobs.requeue(c, job_id))
            return {"status": "queued"}
        st = self.svc.db.write(lambda c: jobs.fail(c, job_id, error, gear=gear, cfg=self.cfg, timeout=(kind == "timeout")))
        self.svc.metrics.incr("observer_failures")
        return {"status": st}
