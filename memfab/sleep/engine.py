"""Sleep runner (plan 16.1): creates a run, walks the jobs in order, applies guards, resumes, aborts and reverts.

Model-driven jobs become queue jobs (`sleep_<job>`), one per work unit, so the existing worker, gears, pre-emption and
egress guard do the model calls. Code-only jobs run here. State lives in `kv['sleep_state']`, so a restart resumes.
`run_inline(llm)` drives the same code path without a worker (tests, evals, `memfab sleep run --inline`).
"""
from __future__ import annotations

import json
import logging
from collections import Counter
from datetime import datetime, timedelta

from memfab import ids, timeutil
from memfab.errors import ApiError
from memfab.observer import schema as obs_schema
from memfab.sleep import codejobs, guards, units as U
from memfab.sleep.guards import RunCtx
from memfab.store import jobs as jobstore

log = logging.getLogger("memfab.sleep")
JOBS = ("backlog", "upgrade", "fidelity", "dedupe", "conflicts", "corroborate", "reflect", "summaries", "buddy_model",
        "precompute", "tags", "tiers", "views", "backup")
MODEL_JOBS = tuple(U.PLANNERS)
CODE_JOBS = ("buddy_model", "precompute", "tags", "tiers", "views", "backup")
KINDS = tuple(f"sleep_{j}" for j in MODEL_JOBS)
UNIT_PRIORITY = 5


class SleepEngine:
    def __init__(self, svc):
        self.svc = svc

    @property
    def cfg(self):
        return self.svc.cfg

    # ------------------------------------------------------------------ state
    def _state(self) -> dict | None:
        r = self.svc.db.query_one("SELECT v FROM kv WHERE k='sleep_state'")
        return json.loads(r["v"]) if r else None

    def _save(self, conn, st: dict | None) -> None:
        if st is None:
            conn.execute("DELETE FROM kv WHERE k='sleep_state'")
        else:
            conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('sleep_state', ?)", (json.dumps(st),))

    def status(self) -> dict:
        st = self._state()
        last = self.svc.db.query("SELECT run_id, status, started_at, finished_at, abort_reason, stats_json FROM run "
                                 "WHERE kind='sleep' ORDER BY started_at DESC LIMIT 5")
        return {"running": st is not None, "state": st, "recent": [dict(r) for r in last]}

    def runs(self, limit: int = 30) -> list[dict]:
        return [dict(r) for r in self.svc.db.query("SELECT * FROM run ORDER BY started_at DESC LIMIT ?", (limit,))]

    # ------------------------------------------------------------------ start
    def start(self, *, jobs: tuple[str, ...] | list[str] | None = None, deadline: str | None = None,
              backup: bool = True) -> str:
        if self._state() is not None:
            raise ApiError("conflict", "a sleep run is already in progress", 409)
        todo = [j for j in (jobs or JOBS) if j in JOBS]
        carry = self.svc.db.query_one("SELECT v FROM kv WHERE k='sleep_carry'")
        if carry and jobs is None:
            first = [j for j in json.loads(carry["v"]) if j in todo]
            todo = first + [j for j in todo if j not in first]
        run_id = ids.new_id("run")
        if backup:                                              # plan 16.2.5: before the first write of the night
            self.svc.db.backup_to(self.svc.paths.backups_dir / "daily" / f"memory-{timeutil.now_iso()[:10].replace('-', '')}-prerun.db")

        def _w(conn):
            conn.execute("INSERT INTO run(run_id, kind, started_at, status) VALUES (?, 'sleep', ?, 'running')",
                         (run_id, timeutil.now_iso()))
            conn.execute("DELETE FROM kv WHERE k='sleep_carry'")
            self._save(conn, {"run_id": run_id, "jobs": todo, "i": 0, "phase": "plan", "deadline": deadline,
                              "base": guards.active_base(conn), "tripped": [], "units": {}, "started": timeutil.now_iso()})

        self.svc.db.write(_w)
        log.info("sleep run %s started: %s", run_id, todo)
        return run_id

    # ------------------------------------------------------------------ the step function
    def tick(self) -> dict:
        st = self._state()
        if st is None:
            return {"running": False}
        run_id = st["run_id"]
        if st.get("deadline") and timeutil.now_iso() >= st["deadline"] and st["i"] < len(st["jobs"]):
            return self._finish(st, truncated=True)
        if st["i"] >= len(st["jobs"]):
            return self._finish(st)
        job = st["jobs"][st["i"]]
        if st["phase"] == "plan":
            return self._plan(st, job)
        return self._wait(st, job)

    def _plan(self, st: dict, job: str) -> dict:
        run_id = st["run_id"]
        if job in MODEL_JOBS:
            def _w(conn):
                us = U.PLANNERS[job](self.svc, conn, run_id, self.cfg.sleep.max_units_per_job)
                n = 0
                for u in us:
                    p = u.payload(run_id)
                    p["messages"], p["schema"] = u.messages, u.schema
                    n += bool(jobstore.enqueue(conn, f"sleep_{job}", f"sleep:{run_id}:{job}:{u.key}", p, privacy=u.privacy,
                                               priority=UNIT_PRIORITY, min_gear=2, max_gear=u.max_gear))
                return n

            st["units"][job] = self.svc.db.write(_w)
        elif job == "backlog":
            def _w(conn):
                n = conn.execute("UPDATE job SET status='queued', attempts=0, last_error=NULL WHERE status='dead' AND "
                                 "kind IN ('observe','upgrade')").rowcount
                return n

            st["units"][job] = self.svc.db.write(_w)
        elif job == "upgrade":
            from memfab.observer import triggers

            st["units"][job] = self.svc.db.write(lambda c: triggers.nightly_upgrades(c, self.cfg))
        else:
            return self._run_code(st, job)
        st["phase"] = "wait"
        self.svc.db.write(lambda c: self._save(c, st))
        return {"running": True, "job": job, "phase": "queued", "units": st["units"][job]}

    def _pending(self, st: dict, job: str) -> int:
        if job == "backlog" or job == "upgrade":
            kinds = ("observe", "upgrade")
            return self.svc.db.query_one("SELECT COUNT(*) c FROM job WHERE kind IN (?,?) AND status IN ('queued','leased')",
                                         kinds)["c"]
        return self.svc.db.query_one("SELECT COUNT(*) c FROM job WHERE dedupe_key LIKE ? AND status IN ('queued','leased')",
                                     (f"sleep:{st['run_id']}:{job}:%",))["c"]

    def _wait(self, st: dict, job: str) -> dict:
        if self._pending(st, job) > 0:
            return {"running": True, "job": job, "phase": "waiting"}
        return self._job_done(st, job)

    def _run_code(self, st: dict, job: str) -> dict:
        ctx = RunCtx(st["run_id"], self.cfg, job=job)

        def _w(conn):
            return codejobs.run(job, self.svc, conn, ctx)

        try:
            if job == "buddy_model":                    # the buddy's memory lives in the vault: only when it is unlocked
                vs = self.svc.vault.stack
                if vs is None:
                    res = {"skipped": "vault_locked"}
                else:
                    res = vs.db.write(lambda conn: codejobs.run(job, vs, conn, ctx))
                st["units"][job] = res
                return self._job_done(st, job)
            res = self.svc.db.write(_w)
            if job in codejobs.POST:                    # work that cannot run inside the writer transaction
                res = {**res, **codejobs.POST[job](self.svc, st["run_id"])}
            st["units"][job] = res
        except Exception as e:          # noqa: BLE001  a code job failing is one tripped job, not a dead night
            log.exception("sleep code job %s failed", job)
            st["tripped"].append(job)
            st["units"][job] = {"error": str(e)[:200]}
        return self._job_done(st, job)

    def _job_done(self, st: dict, job: str) -> dict:
        run_id = st["run_id"]
        reason = self.svc.db.write(lambda c: guards.check_abort(c, run_id, st["base"], self.cfg))
        if reason:
            return self._abort(st, f"after {job}: {reason}")
        dead = self.svc.db.query_one("SELECT COUNT(*) c FROM job WHERE dedupe_key LIKE ? AND status IN ('dead','failed')",
                                     (f"sleep:{run_id}:{job}:%",))["c"]
        if dead >= self.cfg.sleep.circuit_breaker_errors and job not in st["tripped"]:
            st["tripped"].append(job)
        if len(st["tripped"]) >= 3:
            return self._abort(st, f"{len(st['tripped'])} jobs tripped the circuit breaker: {st['tripped']}")
        st["i"] += 1
        st["phase"] = "plan"
        self.svc.db.write(lambda c: self._save(c, st))
        return {"running": True, "job": job, "phase": "done"}

    # ------------------------------------------------------------------ finish / abort
    def _stats(self, st: dict) -> dict:
        run_id = st["run_id"]
        q = self.svc.db.query("SELECT tbl, op, COUNT(*) n FROM change_log WHERE run_id=? GROUP BY tbl, op", (run_id,))
        jobs_ = self.svc.db.query("SELECT kind, status, COUNT(*) n FROM job WHERE dedupe_key LIKE ? GROUP BY kind, status",
                                  (f"sleep:{run_id}:%",))
        return {"changes": {f"{r['op']}:{r['tbl']}": r["n"] for r in q},
                "units": {f"{r['kind']}:{r['status']}": r["n"] for r in jobs_}, "jobs_run": st["jobs"][:st["i"]],
                "tripped": st["tripped"], "planned": st["units"]}

    def _finish(self, st: dict, *, truncated: bool = False) -> dict:
        run_id = st["run_id"]
        stats = self._stats(st)
        stats["truncated"] = truncated
        left = st["jobs"][st["i"]:]

        def _w(conn):
            conn.execute("UPDATE job SET status='cancelled' WHERE dedupe_key LIKE ? AND status='queued'", (f"sleep:{run_id}:%",))
            conn.execute("UPDATE run SET status='committed', finished_at=?, stats_json=? WHERE run_id=?",
                         (timeutil.now_iso(), json.dumps(stats), run_id))
            if left:
                conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('sleep_carry', ?)", (json.dumps(left),))
            conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('sleep_last_date', ?)", (timeutil.now_iso()[:10],))
            self._save(conn, None)

        self.svc.db.write(_w)
        self.svc.bus.publish({"type": "sleep_finished", "run_id": run_id, "truncated": truncated})
        return {"running": False, "run_id": run_id, "status": "committed", "truncated": truncated, "stats": stats}

    def _abort(self, st: dict, reason: str) -> dict:
        run_id = st["run_id"]
        log.warning("sleep run %s aborted: %s", run_id, reason)
        self.svc.db.write(lambda c: c.execute("UPDATE job SET status='cancelled' WHERE dedupe_key LIKE ? AND status IN ('queued','leased')",
                                              (f"sleep:{run_id}:%",)))
        guards.revert(self.svc, run_id, status="aborted")

        def _w(conn):
            conn.execute("UPDATE run SET abort_reason=?, stats_json=? WHERE run_id=?",
                         (reason, json.dumps({"jobs_run": st["jobs"][:st["i"]], "tripped": st["tripped"]}), run_id))
            conn.execute("INSERT INTO review_item(review_id, kind, ref_ids_json, summary, status, run_id, created_at) "
                         "VALUES (?, 'sleep_abort', ?, ?, 'open', ?, ?)",
                         (ids.new_id("rvi"), json.dumps([run_id]), f"Sleep run aborted and reverted: {reason}"[:500], run_id,
                          timeutil.now_iso()))
            conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('sleep_last_date', ?)", (timeutil.now_iso()[:10],))
            self._save(conn, None)

        self.svc.db.write(_w)
        self.svc.bus.publish({"type": "sleep_aborted", "run_id": run_id, "reason": reason})
        return {"running": False, "run_id": run_id, "status": "aborted", "reason": reason}

    def revert(self, run_id: str) -> dict:
        st = self._state()
        if st and st["run_id"] == run_id:
            raise ApiError("conflict", "the run is still in progress", 409)
        return guards.revert(self.svc, run_id)

    # ------------------------------------------------------------------ auto start (scheduler)
    def maybe_start(self, *, in_night: bool, deadline: str | None = None) -> str | None:
        if not (self.cfg.sleep.enabled and self.cfg.sleep.auto_start and in_night) or self._state() is not None:
            return None
        last = self.svc.db.query_one("SELECT v FROM kv WHERE k='sleep_last_date'")
        if last and last["v"] == timeutil.now_iso()[:10]:
            return None
        return self.start(deadline=deadline)

    # ------------------------------------------------------------------ worker side: prepare / apply / fail
    def prepare(self, job, gear: int) -> dict:
        p = jobstore.payload(job)
        if gear >= 3:
            from memfab.sched.cloud import with_schema
            from memfab.sched.egress import payload_sha

            messages = with_schema(p["messages"], p["schema"])
            self.svc.db.write(lambda c: c.execute(
                "INSERT OR REPLACE INTO kv(k, v) VALUES (?,?)",
                (f"jobslice:{job['job_id']}", json.dumps({"sleep": True, "mem_ids": p["mem_ids"], "msg_sha": payload_sha(messages)}))))
            model = f"cloud-{self.cfg.cloud.slug}"
        else:
            messages = p["messages"]
            model = self.cfg.models.sleep_gear2 or self.cfg.models.observer_gear2
        fails = int((p.get("_fails") or {}).get(str(gear), 0))
        return {"empty": False, "job_id": job["job_id"], "kind": job["kind"], "gear": gear, "model": model,
                "extractor": f"sleep:{p['job']}:{model}", "messages": messages, "schema": p["schema"],
                "domain": "sleep", "slice_tokens": sum(len(m["content"]) for m in messages) // 4,
                "time_limit_sec": 240 if gear < 3 else self.cfg.cloud.timeout_sec,
                "options": {"num_ctx": self.cfg.models.gear2_num_ctx, "temperature": 0 if not fails else 0.2, "top_p": 1,
                            "seed": 42 + fails, "num_predict": 3000}}

    def apply(self, job_id: str, gear: int, output: dict, extractor: str) -> dict:
        row = self.svc.db.query_one("SELECT * FROM job WHERE job_id=?", (job_id,))
        if row is None:
            raise ApiError("not_found", f"job {job_id}", 404)
        p = jobstore.payload(row)
        name = p["job"]
        field = "results" if name == "fidelity" else "ops"
        if not isinstance(output, dict) or not isinstance(output.get(field), list):
            raise obs_schema.SchemaError(f"expected an object with a '{field}' list")
        from memfab.sleep.ops import IdMap, apply_ops

        idm = IdMap.load(p["idmap"])

        def _w(conn):
            cur = conn.execute("SELECT status FROM job WHERE job_id=?", (job_id,)).fetchone()
            if cur is None or cur["status"] != "leased":
                raise ApiError("conflict", f"job is {cur['status'] if cur else 'gone'}, not leased", 409)
            run = conn.execute("SELECT status FROM run WHERE run_id=?", (p["run_id"],)).fetchone()
            res = {"applied": 0, "dropped": 0, "review": 0, "skipped": "run_not_running"}
            if run is not None and run["status"] == "running":
                ctx = RunCtx(p["run_id"], self.cfg, job=name)
                if name == "fidelity":
                    res = self._apply_fidelity(conn, ctx, output["results"], idm)
                else:
                    res = apply_ops(self.svc, conn, ctx, output["ops"], idm, tuple(p["allowed"]), unit={"namespace": p["namespace"]})
            U.mark_seen(conn, name, p["key"])
            conn.execute("DELETE FROM kv WHERE k=?", (f"sleep_err:{p['run_id']}:{name}",))
            jobstore.complete(conn, job_id, gear, res)
            conn.execute("DELETE FROM kv WHERE k=?", (f"jobslice:{job_id}",))
            return res

        res = self.svc.db.write(_w)
        self.svc.metrics.incr("sleep_ops", res.get("applied", 0))
        return res

    def _apply_fidelity(self, conn, ctx: RunCtx, results: list, idm) -> dict:
        from memfab.store import memory as M

        out = {"applied": 0, "dropped": 0, "review": 0}
        for r in results:
            mid = idm.m(r.get("id")) if isinstance(r, dict) else None
            row = M.get(conn, mid) if mid else None
            v = (r.get("verdict") if isinstance(r, dict) else "") or ""
            if row is None or row["status"] not in ("active", "tentative") or v not in ("yes", "partial", "no"):
                out["dropped"] += 1
                continue
            if v == "yes":
                continue
            try:
                if v == "no":
                    ctx.set_status(conn, mid, "disputed")
                    ctx.review(conn, "fidelity", [mid], f"Evidence does not support: {row['text'][:200]}")
                    out["review"] += 1
                else:
                    ctx.update(conn, "memory", {"mem_id": mid}, {"confidence": max(0.1, round(row["confidence"] - 0.2, 3))})
                out["applied"] += 1
                ctx.stats[f"fidelity:{v}"] += 1
            except guards.Protected:
                out["dropped"] += 1
        return out

    def note_error(self, job_id: str) -> None:
        """Circuit breaker bookkeeping: consecutive model/schema errors of one sleep job cancel its remaining units."""
        row = self.svc.db.query_one("SELECT payload_json FROM job WHERE job_id=?", (job_id,))
        if row is None:
            return
        p = json.loads(row["payload_json"] or "{}")
        if "run_id" not in p:
            return
        key = f"sleep_err:{p['run_id']}:{p['job']}"

        def _w(conn):
            r = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
            n = int(r["v"]) + 1 if r else 1
            conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES (?,?)", (key, str(n)))
            if n >= self.cfg.sleep.circuit_breaker_errors:
                conn.execute("UPDATE job SET status='cancelled' WHERE dedupe_key LIKE ? AND status='queued'",
                             (f"sleep:{p['run_id']}:{p['job']}:%",))
                st = conn.execute("SELECT v FROM kv WHERE k='sleep_state'").fetchone()
                if st:
                    s = json.loads(st["v"])
                    if p["job"] not in s["tripped"]:
                        s["tripped"].append(p["job"])
                        conn.execute("INSERT OR REPLACE INTO kv(k, v) VALUES ('sleep_state', ?)", (json.dumps(s),))

        self.svc.db.write(_w)

    # ------------------------------------------------------------------ inline driver
    def run_inline(self, llm, *, jobs: tuple[str, ...] | list[str] | None = None, max_steps: int = 5000,
                   backup: bool = False, deadline: str | None = None) -> dict:
        """Run a whole night in-process. `llm(work) -> dict` answers a prepared work package (see `prepare`)."""
        run_id = self.start(jobs=jobs, backup=backup, deadline=deadline)
        for _ in range(max_steps):
            res = self.tick()
            if not res.get("running"):
                return res
            job = self.svc.db.write(lambda c: jobstore.lease_next(c, [2], "inline", kinds=[*KINDS, "observe", "upgrade"]))
            if job is None:
                continue
            self.work_one(job, llm)
        raise RuntimeError(f"sleep run {run_id} did not finish in {max_steps} steps")

    def work_one(self, job, llm) -> None:
        if job["kind"] in KINDS:
            work = self.prepare(job, 2)
            apply = self.apply
        else:
            work = self.svc.observer.prepare(job, 2)
            if work.get("empty"):
                return
            apply = self.svc.observer.apply
        try:
            out = llm(work)
            apply(job["job_id"], 2, out, work["extractor"])
        except (obs_schema.SchemaError, ApiError) as e:
            self.svc.observer.fail(job["job_id"], f"schema: {e}", gear=2, kind="schema")
            if job["kind"] in KINDS:
                self.note_error(job["job_id"])
        except Exception as e:      # noqa: BLE001
            self.svc.observer.fail(job["job_id"], f"error: {e}", gear=2, kind="error")
            if job["kind"] in KINDS:
                self.note_error(job["job_id"])


def night_deadline(local_now: datetime, spec: str) -> str | None:
    """ISO UTC time at which the night window ends (None when the spec does not parse)."""
    import re

    m = re.match(r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$", (spec or "").strip())
    if not m:
        return None
    end = local_now.replace(hour=int(m.group(3)), minute=int(m.group(4)), second=0, microsecond=0)
    if end <= local_now:
        end += timedelta(days=1)
    return timeutil.iso(end.astimezone(timeutil.parse_iso(timeutil.now_iso()).tzinfo))
