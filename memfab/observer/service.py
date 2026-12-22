"""Observer service: turns a leased job into a prompt (prepare) and a model answer into stored items (apply)."""
from __future__ import annotations

import json
import logging
import re

from memfab.errors import ApiError
from memfab.observer import gate, schema as sch, slicer, triggers
from memfab.store import jobs

log = logging.getLogger("memfab.observer")
TIME_LIMIT = {1: 600, 2: 180, 3: 120}
# A user message that plainly states a choice. A small model sometimes writes the first decision and closes the list.
DECISION_CUE = re.compile(r"\b(let'?s (?:go|use|switch|pick|choose)|we'?ll (?:go|use|pick)|we will (?:use|go)|go with|decided to|"
                          r"i(?:'ve| have)? decided|switch(?:ing)? to|i want (?:us )?to use|please use|stick with)\b", re.I)
MIN_CUES = 3


class ObserverService:
    def __init__(self, svc):
        self.svc = svc

    @property
    def cfg(self):
        return self.svc.cfg

    def model_for(self, gear: int) -> str:
        if gear >= 3:
            return f"cloud-{self.cfg.cloud.slug}"
        return self.cfg.models.observer_gear1 if gear <= 1 else self.cfg.models.observer_gear2

    def max_tokens(self, gear: int, scale: float) -> int:
        base = self.cfg.observer.max_slice_tokens_gear1 if gear <= 1 else self.cfg.observer.max_slice_tokens_gear2
        return max(500, int(base * scale))

    # ------------------------------------------------------------------ prepare (read side, API process)
    def prepare(self, job, gear: int) -> dict:
        """Build the work package for a leased job. `{"empty": True}` when nothing is left to observe."""
        kind = job["kind"]
        if kind not in ("observe", "upgrade"):
            raise ApiError("invalid_request", f"job kind {job['kind']!r} is not handled yet", 400)
        p = jobs.payload(job)
        upgrade = kind == "upgrade"
        scale = p.get("_slice_scale", 1.0)
        if upgrade:
            st = self.svc.db.query_one("SELECT upgraded_seq, observed_seq FROM stream WHERE stream_id=?", (p["stream_id"],))
            sl = None if st is None else slicer.build_slice(
                self.svc.db.read(), p["stream_id"], max_tokens=self.max_tokens(gear, scale), cfg=self.cfg,
                after_seq=st["upgraded_seq"], upto_seq=st["observed_seq"], recent_n=0)
        else:
            sl = slicer.build_slice(self.svc.db.read(), p["stream_id"], max_tokens=self.max_tokens(gear, scale), cfg=self.cfg,
                                    max_events=p.get("_max_events"))
        if sl is None:
            self.svc.db.write(lambda c: jobs.complete(c, job["job_id"], gear, {"empty": True}))
            return {"empty": True}
        messages = slicer.build_messages(sl)
        schema = sch.json_schema()
        if gear >= 3:
            from memfab.sched.cloud import with_schema

            messages = with_schema(messages, schema)       # the approved payload is exactly what will be sent
        meta = {"ids": sl.ids, "obs_map": sl.obs_map, "from_seq": sl.from_seq, "to_seq": sl.to_seq,
                "tokens": sl.tokens, "remaining": sl.remaining, "stream_id": p["stream_id"], "upgrade": upgrade,
                "gear": gear}
        if gear >= 3:
            from memfab.sched.egress import payload_sha

            meta["msg_sha"] = payload_sha(messages)
        self.svc.db.write(lambda c: c.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?,?)",
                                              (f"jobslice:{job['job_id']}", json.dumps(meta))))
        model = self.model_for(gear)
        return {"empty": False, "job_id": job["job_id"], "kind": kind, "gear": gear, "model": model,
                "extractor": slicer.extractor_name(model), "messages": messages,
                "schema": schema, "domain": sl.domain, "slice_tokens": sl.tokens,
                "time_limit_sec": TIME_LIMIT.get(gear, 600) if gear < 3 else self.cfg.cloud.timeout_sec,
                "options": self.gen_options(gear, p)}

    def gen_options(self, gear: int, payload: dict) -> dict:
        """Deterministic first (temperature 0), but a small model can fall into a repetition loop under greedy decoding
        (seen with a real 4B: 117 s of output that never closes the JSON). Output is capped, and a retry after a bad answer
        at this gear samples a little with a new seed instead of repeating the identical failing call."""
        fails = int((payload.get("_fails") or {}).get(str(gear), 0))
        return {"num_ctx": self.cfg.models.gear1_num_ctx if gear <= 1 else self.cfg.models.gear2_num_ctx,
                "temperature": 0 if fails == 0 else 0.2, "top_p": 1, "seed": 42 + fails, "num_predict": 3000}

    # ------------------------------------------------------------------ apply (writer transaction)
    def apply(self, job_id: str, gear: int, output: dict, extractor: str) -> dict:
        row = self.svc.db.query_one("SELECT * FROM job WHERE job_id=?", (job_id,))
        if row is None:
            raise ApiError("not_found", f"job {job_id}", 404)
        kv = self.svc.db.query_one("SELECT v FROM kv WHERE k=?", (f"jobslice:{job_id}",))
        if kv is None:
            raise ApiError("conflict", "no prepared slice for this job (lease expired?)", 409)
        meta = json.loads(kv["v"])
        why = self.incomplete(row, meta, output, gear)
        if why:
            raise sch.SchemaError(why)

        def _w(conn):
            cur = conn.execute("SELECT status FROM job WHERE job_id=?", (job_id,)).fetchone()
            if cur is None or cur["status"] != "leased":       # pre-empted / expired / already applied: never apply twice
                raise ApiError("conflict", f"job is {cur['status'] if cur else 'gone'}, not leased", 409)
            gi = gate.GateInput(stream_id=meta["stream_id"], slice_map=meta["ids"], obs_map=meta["obs_map"],
                                to_seq=meta["to_seq"], slice_tokens=meta["tokens"], output=output,
                                extractor=extractor, gear=gear, from_seq=meta["from_seq"],
                                raw_text=lambda eid: self.svc.raw_text(eid), upgrade=bool(meta.get("upgrade")))
            res = gate.apply_observation(conn, gi, self.cfg)
            jobs.complete(conn, job_id, gear, res.summary())
            conn.execute("DELETE FROM kv WHERE k=?", (f"jobslice:{job_id}",))
            nxt = (triggers.next_upgrade_slice(conn, self.cfg, meta["stream_id"]) if meta.get("upgrade")
                   else triggers.next_slice_if_needed(conn, self.cfg, meta["stream_id"]))
            return res, nxt

        res, nxt = self.svc.db.write(_w)
        ns = self.svc.db.query_one("SELECT namespace FROM stream WHERE stream_id=?", (meta["stream_id"],))["namespace"]
        for mid in res.added:
            self.svc.bus.publish({"type": "memory_added", "mem_id": mid, "namespace": ns})
        self.svc.metrics.incr("observer_items", len(res.added))
        out = res.summary()
        out["next_job"] = nxt
        return out

    def incomplete(self, row, meta: dict, output: dict, gear: int) -> str | None:
        """Coverage check (the first answer only, per gear): when the slice has >= 3 plainly stated decisions and the items
        cite fewer than half of them, reject once so the retry (new seed, small temperature) can list them all. The second
        answer at a gear is accepted whatever it covers, so a slice can never be lost to this check."""
        if meta.get("upgrade") or row["kind"] != "observe":
            return None
        if int((jobs.payload(row).get("_fails") or {}).get(str(gear), 0)) >= 1:
            return None
        ids = meta.get("ids") or {}
        if not ids:
            return None
        why = self._companion_noop(meta, ids, output)
        if why:
            return why
        ev = self.svc.db.query("SELECT event_id, role, filtered_text FROM event_index WHERE event_id IN (%s)" % ",".join("?" * len(ids)),
                               tuple(ids.values()))
        by_id = {r["event_id"]: r for r in ev}
        cues = [k for k, eid in ids.items() if eid in by_id and by_id[eid]["role"] in ("user", "voice_user")
                and DECISION_CUE.search(by_id[eid]["filtered_text"] or "")]
        if len(cues) < MIN_CUES:
            return None
        items = [it for it in (output.get("items") or []) if isinstance(it, dict)]
        cited = {e for it in items for e in (it.get("evidence") or [])}
        covered = sum(1 for k in cues if k in cited or f"e{int(k[1:]) + 1}" in cited)
        n_dec = sum(1 for it in items if it.get("subtype") == "decision")
        if covered * 2 < len(cues) or n_dec * 2 < len(cues):
            return f"incomplete: {n_dec} decision items, citing {covered} of {len(cues)} stated decisions"
        return None

    def _companion_noop(self, meta: dict, ids: dict, output: dict) -> str | None:
        """A companion slice with several substantive user messages that yields no item at all is almost always a miss by a small
        model, not a quiet conversation: reject the first answer once so the retry (new seed, small temperature) looks again."""
        st = self.svc.db.query_one("SELECT namespace FROM stream WHERE stream_id=?", (meta.get("stream_id"),))
        if st is None or st["namespace"] != "buddy":
            return None
        if any(isinstance(it, dict) for it in (output.get("items") or [])):
            return None
        ev = self.svc.db.query("SELECT filtered_text FROM event_index WHERE event_id IN (%s) AND role IN ('user','voice_user')"
                               % ",".join("?" * len(ids)), tuple(ids.values()))
        n = sum(1 for r in ev if len((r["filtered_text"] or "").split()) >= 8)
        return f"incomplete: companion slice with {n} substantive user messages produced no item" if n >= 3 else None

    def fail(self, job_id: str, error: str, *, gear: int, kind: str = "error") -> dict:
        if kind == "preempted":
            self.svc.db.write(lambda c: jobs.requeue(c, job_id))
            return {"status": "queued"}
        if kind == "egress_denied":
            st = self.svc.db.write(lambda c: jobs.egress_denied(c, job_id, error))
            return {"status": st}
        st = self.svc.db.write(lambda c: jobs.fail(c, job_id, error, gear=gear, cfg=self.cfg, timeout=(kind == "timeout"),
                                                   incomplete=(kind == "incomplete")))
        self.svc.metrics.incr("observer_failures")
        return {"status": st}
