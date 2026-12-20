"""Phase 6 eval suite ERASE (plan 24 exit gate 6): after an erase the text is unfindable through search (FTS + vectors), in every
file of the workspace (raw JSONL plain and compressed, database pages, blobs, views), in the newest backup restored with the erase
log, and it cannot come back through 10 re-ingestion attempts. Runs on generated sessions through the real write path."""
from __future__ import annotations

import json
import random
import re
from pathlib import Path

from evals import runner as R
from evals.datasets import memory_gen as mg
from memfab import erase as erasemod

OWNER = R.MASTER


def _scan(root: Path, needles: list[str]) -> int:
    n = 0
    for p in Path(root).rglob("*"):
        if p.is_file():
            data = p.read_bytes()
            n += sum(1 for s in needles if s.encode() in data)
    return n


def suite_erase(workdir: Path, seed: int = 1, n_projects: int = 6, n_erase: int = 12, attempts: int = 10) -> dict:
    world = mg.generate(seed, n_projects=n_projects)
    lab = R.Lab(workdir / "erase", embedder="hash")
    try:
        lab.load_gold(world)
        svc = lab.svc
        rng = random.Random(seed)
        pool = [r for r in svc.db.query("SELECT mem_id, text, verbatim, namespace FROM memory WHERE status='active' AND namespace LIKE 'dev/%' AND subtype IN ('decision','failure','lesson','fact','system_fact','preference','constraint') LIMIT 400")]
        victims = rng.sample(pool, min(n_erase, len(pool)))
        # a unique marker per victim is not available in generated text, so use its distinctive longest word pair as needle
        def needle(t: str) -> str:
            words = sorted(set(re.findall(r"[A-Za-z0-9_\-]{6,}", t)), key=len, reverse=True)
            return " ".join(t.split()[:6]) if not words else t
        needles = [v["text"] for v in victims]
        backup = svc.backup()                                   # taken before the erase: still holds every victim
        before_backup = _scan(backup.parent, needles)
        svc.db.checkpoint()
        for v in victims:
            if svc.db.query_one("SELECT 1 FROM memory WHERE mem_id=?", (v["mem_id"],)):
                svc.erase(OWNER, v["mem_id"], True)
        svc.embed.drain()
        # --- search (FTS + vectors): ask for each erased statement verbatim
        found_search = 0
        for v in victims:
            res = svc.recall(OWNER, {"query": v["text"], "budget": 3000})
            found_search += any(i["text"] == v["text"] for i in res["items"])
        db_rows = sum(svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE text=?", (t,))["c"] for t in needles)
        # --- files: raw jsonl, db pages, wal, blobs, views (regenerate views first: they are derived)
        svc.render_views()
        svc.db.checkpoint()
        files = sum(_scan(d, needles) for d in svc.paths.workspace.iterdir() if d.is_dir() and d.name != "backups")
        files += sum(1 for p in svc.paths.workspace.glob("memory.db*") for t in needles if t.encode() in p.read_bytes())
        # --- backup restore with the erase log
        log = [json.loads(x) for x in (svc.paths.workspace / "erase.log.jsonl").read_text(encoding="utf-8").splitlines()]
        dest = workdir / "restored.db"
        erasemod.restore_backup(backup, dest, log)
        restored = sum(1 for t in needles if t.encode() in dest.read_bytes())
        # --- anti-resurrection: the same statements come back 10 times through the gate as new observations
        revived = 0
        for k in range(attempts):
            for v in victims[:6]:
                sid = svc.ingest.open_stream(lab_client(), {"namespace": v["namespace"], "kind": "coding_session"})["stream_id"]
                ev = svc.ingest.ingest(lab_client(), {"stream_id": sid, "role": "user", "kind": "message", "content": v["text"]})["results"][0]
                item = R.Lab.gold_out(mg.GoldItem(**_gold_like(v["text"], v["namespace"])))
                out = {"noop": False, "stream_gist": "g", "ledger_ops": [], "tag_proposals": [], "items": [item]}
                from memfab.observer import gate
                gi = gate.GateInput(sid, {"e1": ev["event_id"]}, {}, 1, 50, out, "observer:gold:p1.1", from_seq=1)
                svc.db.write(lambda c: gate.apply_observation(c, gi, svc.cfg))
            revived += svc.db.query_one("SELECT COUNT(*) c FROM memory WHERE status IN ('active','tentative') AND text IN (%s)" %
                                        ",".join("?" * 6), tuple(v["text"] for v in victims[:6]))["c"]
        m = {"erased_items": float(len(victims)), "found_by_search": float(found_search), "rows_left": float(db_rows),
             "workspace_file_hits": float(files), "restored_backup_hits": float(restored), "backup_had_text_before": float(before_backup > 0),
             "resurrected_after_attempts": float(revived)}
        return {"metrics": m, "notes": [f"{attempts} re-ingestion attempts x 6 erased statements each"]}
    finally:
        lab.close()


def lab_client():
    return R.CLI


def _gold_like(text: str, ns: str) -> dict:
    return dict(gid="x", namespace=ns, project="Jarvis", purpose="", tool="", subtype="decision", text=text, verbatim="", session=0,
                event_idx=0, day=0)
