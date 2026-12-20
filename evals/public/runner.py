"""Public benchmark runner (Phase 7.2, plan 25.5 G & 25.7): LongMemEval-S stratified 100 and LoCoMo subset.

Runs every question through the real `MemoryService` ingest + recall pipeline (with simulated timestamps), passes the
packed context to a fixed reader (real local LLM via `llm(work)` when supplied, or a deterministic lexical-overlap
fallback when running offline/unit tests), and ALWAYS evaluates both negative controls:
  (a) no_memory (empty context)
  (b) shuffled_memory (context recalled from a different conversation/world)
Per plan 25.7, the system must beat both negative controls by >= 30 percentage points when a real reader is used.
"""
from __future__ import annotations

import json
import random
import re
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from memfab import auth, config as cfgmod, paths as pathsmod, timeutil
from memfab.store import memory as M

PUB_CLIENT = auth.Client("pub-eval", ["*"], ["*"], user_facing=True, can_admin=True)
READER_SYSTEM = (
    "You are a concise, factual benchmark reader. Answer the user's question using ONLY the provided memory context. "
    "If the context does not contain the answer, respond exactly: I don't know."
)
_STOP = {"the", "a", "an", "in", "on", "at", "to", "for", "of", "and", "or", "is", "was", "are", "were", "be",
         "it", "that", "this", "with", "as", "by", "from", "what", "when", "where", "who", "did", "do", "does"}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", (s or "").lower())).strip()


def _content_tokens(s: str) -> set[str]:
    return {t for t in _norm(s).split() if len(t) > 1 and t not in _STOP}


def score_answer(pred: str, gold: str) -> float:
    """Case-insensitive substring / token-F1 score (0..1) suitable for short factual answers."""
    pn, gn = _norm(pred), _norm(gold)
    if not gn:
        return 0.0
    if not pn:
        return 0.0
    if gn in pn:
        return 1.0
    pt, gt = _content_tokens(pred), _content_tokens(gold)
    if not gt:
        return float(pn == gn)
    if not pt:
        return 0.0
    inter = len(pt & gt)
    if inter == 0:
        return 0.0
    prec, rec = inter / len(pt), inter / len(gt)
    return round(2 * prec * rec / (prec + rec), 4)


def _parse_ts(raw: str | None, fallback: str) -> str:
    if not raw:
        return fallback
    s = str(raw).strip()
    for fmt in (
        "%Y/%m/%d (%a) %H:%M",
        "%Y/%m/%d %H:%M",
        "%Y-%m-%dT%H:%M:%S.%fZ",
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d",
        "%I:%M %p on %d %B, %Y",
        "%d %B, %Y",
    ):
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            return timeutil.iso(dt)
        except ValueError:
            continue
    return fallback


# ---------------------------------------------------------------------------------------------- loaders
def find_longmemeval(data_dir: Path) -> Path | None:
    for name in ("longmemeval_s_cleaned.json", "longmemeval_s.json"):
        p = Path(data_dir) / name
        if p.is_file():
            return p
    return None


def find_locomo(data_dir: Path) -> Path | None:
    for name in ("locomo10.json", "locomo.json"):
        p = Path(data_dir) / name
        if p.is_file():
            return p
    return None


def stratify_longmemeval(records: list[dict], limit: int = 100, seed: int = 1) -> list[dict]:
    """Stratified sample across `question_type`, deterministic for a given seed."""
    if len(records) <= limit:
        return list(records)
    rng = random.Random(seed)
    by_type: dict[str, list[dict]] = defaultdict(list)
    for r in records:
        by_type[str(r.get("question_type", "unknown"))].append(r)
    for k in by_type:
        rng.shuffle(by_type[k])
    selected: list[dict] = []
    keys = sorted(by_type)
    idx = 0
    while len(selected) < limit and any(by_type[k] for k in keys):
        k = keys[idx % len(keys)]
        if by_type[k]:
            selected.append(by_type[k].pop())
        idx += 1
    return selected


def load_longmemeval_cases(path: Path, *, limit: int = 100, seed: int = 1) -> list[dict]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    subset = stratify_longmemeval(raw, limit=limit, seed=seed)
    cases = []
    for i, r in enumerate(subset):
        dates = r.get("haystack_dates") or []
        sessions = []
        for si, turns in enumerate(r.get("haystack_sessions") or []):
            ts = _parse_ts(dates[si] if si < len(dates) else None, f"2025-01-{(si % 28) + 1:02d}T10:00:00.000Z")
            msgs = [(str(t.get("role", "user")), str(t.get("content", ""))) for t in turns if isinstance(t, dict)]
            sessions.append({"ts": ts, "turns": msgs})
        cases.append({
            "dataset": "longmemeval-s",
            "id": str(r.get("question_id", f"lme_{i}")),
            "qtype": str(r.get("question_type", "unknown")),
            "question": str(r.get("question", "")),
            "answer": str(r.get("answer", "")),
            "q_ts": _parse_ts(r.get("question_date"), "2026-01-01T10:00:00.000Z"),
            "sessions": sessions,
        })
    return cases


def load_locomo_cases(path: Path, *, max_conversations: int = 2, max_qa_per_conv: int = 50, seed: int = 1) -> list[dict]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    rng = random.Random(seed)
    cases = []
    for ci, entry in enumerate(raw[:max_conversations]):
        conv = entry.get("conversation") or {}
        sessions = []
        # LoCoMo stores session_1, session_1_date_time, ...
        nums = sorted(int(k.split("_")[1]) for k in conv if re.fullmatch(r"session_\d+", k))
        for n in nums:
            ts = _parse_ts(conv.get(f"session_{n}_date_time"), f"2025-01-{(n % 28) + 1:02d}T10:00:00.000Z")
            turns = []
            for t in conv.get(f"session_{n}") or []:
                if not isinstance(t, dict):
                    continue
                speaker = str(t.get("speaker", "user"))
                text = str(t.get("text", ""))
                turns.append(("user", f"{speaker}: {text}"))
            sessions.append({"ts": ts, "turns": turns})
        qas = list(entry.get("qa") or [])
        if len(qas) > max_qa_per_conv:
            rng.shuffle(qas)
            qas = qas[:max_qa_per_conv]
        for qi, qa in enumerate(qas):
            ans = qa.get("answer", qa.get("adversarial_answer", ""))
            if ans is None or str(ans).strip() == "":
                continue
            cases.append({
                "dataset": "locomo",
                "id": f"locomo_{ci}_{qi}",
                "qtype": f"cat_{qa.get('category', 'unknown')}",
                "question": str(qa.get("question", "")),
                "answer": str(ans),
                "q_ts": "2026-01-01T10:00:00.000Z",
                "sessions": sessions,
            })
    return cases


# ---------------------------------------------------------------------------------------------- evaluation
def _ingest_case_sessions(svc, namespace: str, sessions: list[dict]) -> int:
    n_events = 0
    for s in sessions:
        ts = s["ts"]
        timeutil.set_clock(lambda t=ts: timeutil.parse_iso(t))
        sid = svc.ingest.open_stream(PUB_CLIENT, {"namespace": namespace, "kind": "chat"})["stream_id"]
        for role, text in s["turns"]:
            if not text.strip():
                continue
            r = "user" if role in ("user", "human") else "assistant"
            ev = svc.ingest.ingest(PUB_CLIENT, {"stream_id": sid, "role": r, "kind": "message", "content": text})
            eid = ev.get("event_id") or ((ev.get("results") or [{}])[0].get("event_id"))
            if eid and r == "user":
                # Also index raw user turns as lightweight searchable memories when no Observer model is running
                svc.db.write(lambda c, eid=eid, text=text, sid=sid, ts=ts, ns=namespace: M.insert_item(
                    c, namespace=ns, type="fact", subtype="user_fact", text=text[:1200],
                    importance=0.75, trust="S1", privacy="normal", source_module="pub-eval",
                    extractor="pub:raw-turn", stream_id=sid, recorded_at=ts, evidence=[eid],
                ))
            n_events += 1
        svc.ingest.close_stream(PUB_CLIENT, sid)
    svc.embed.drain()
    return n_events


def _ask_reader(question: str, context: str, reader_llm: Callable[[dict], dict] | None) -> str:
    if reader_llm is not None:
        if not context.strip():
            return "I don't know."
        work = {
            "kind": "pub_reader",
            "messages": [
                {"role": "system", "content": READER_SYSTEM},
                {"role": "user", "content": f"MEMORY CONTEXT:\n{context}\n\nQUESTION: {question}"},
            ],
            "schema": {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"]},
            "options": {"temperature": 0, "num_ctx": 8192, "num_predict": 256},
            "time_limit_sec": 120,
        }
        out = reader_llm(work)
        return str((out or {}).get("answer", "")).strip()
    # Deterministic fallback when no reader LLM is passed (tests pipeline & negative controls)
    return context[:2000]


def evaluate_cases(cases: list[dict], workdir: Path, *, embedder: str = "auto",
                   reader_llm: Callable[[dict], dict] | None = None, seed: int = 1) -> dict:
    """Ingest each case into an isolated namespace, run recall + reader, and compute negative controls."""
    from memfab.service import MemoryService

    workdir = Path(workdir)
    mod = Path(__file__).resolve().parent.parent.parent if not embedder.startswith("hash") else (workdir / "mod")
    mod.mkdir(parents=True, exist_ok=True)
    p = pathsmod.resolve(module_dir=mod, env={}, workspace_override=str(workdir / "ws"))
    cfg = cfgmod.load_config(None, env={
        "MEMFAB_SERVER__DURABILITY": "flush",
        "MEMFAB_CORE__ENABLED": "false",
        "MEMFAB_MODELS__EMBEDDER": embedder,
    })
    svc = MemoryService(p, cfg)
    try:
        # Group identical session lists (LoCoMo shares conversations across many QA items)
        conv_ns: dict[str, str] = {}
        all_ns: list[str] = []
        total_events = 0
        for case in cases:
            key = case["dataset"] + ":" + (case["id"].rsplit("_", 1)[0] if case["dataset"] == "locomo" else case["id"])
            if key not in conv_ns:
                ns = f"dev/pub{len(conv_ns)}"
                conv_ns[key] = ns
                all_ns.append(ns)
                total_events += _ingest_case_sessions(svc, ns, case["sessions"])
            case["_ns"] = conv_ns[key]

        rng = random.Random(seed)
        real_scores, no_mem_scores, shuf_scores = [], [], []
        by_type: dict[str, list[float]] = defaultdict(list)
        t0 = time.perf_counter()
        for case in cases:
            qts = case["q_ts"]
            timeutil.set_clock(lambda t=qts: timeutil.parse_iso(t))
            rec = svc.recall(PUB_CLIENT, {"query": case["question"], "scopes": [case["_ns"]], "budget": 2000})
            ctx = rec.get("packed_text") or rec.get("packet_text") or ""
            if not ctx and rec.get("items"):
                ctx = "\n".join(it.get("text", "") for it in rec["items"])
            pred = _ask_reader(case["question"], ctx, reader_llm)
            sc = score_answer(pred, case["answer"])
            real_scores.append(sc)
            by_type[f"{case['dataset']}:{case['qtype']}"].append(sc)

            # Negative control (a): no memory
            no_pred = _ask_reader(case["question"], "", reader_llm)
            no_mem_scores.append(score_answer(no_pred, case["answer"]))

            # Negative control (b): shuffled memory from a different conversation
            other_ns = [n for n in all_ns if n != case["_ns"]]
            if other_ns:
                shuf_rec = svc.recall(PUB_CLIENT, {"query": case["question"], "scopes": [rng.choice(other_ns)], "budget": 2000})
                shuf_ctx = shuf_rec.get("packed_text") or shuf_rec.get("packet_text") or "\n".join(it.get("text", "") for it in shuf_rec.get("items", []))
            else:
                shuf_ctx = ""
            shuf_pred = _ask_reader(case["question"], shuf_ctx, reader_llm)
            shuf_scores.append(score_answer(shuf_pred, case["answer"]))

        elapsed = round(time.perf_counter() - t0, 1)
        mean = lambda xs: round(sum(xs) / len(xs), 4) if xs else 0.0
        acc = mean(real_scores)
        c_no = mean(no_mem_scores)
        c_shuf = mean(shuf_scores)
        margin = round(acc - max(c_no, c_shuf), 4)
        return {
            "metrics": {
                "cases": len(cases),
                "conversations": len(all_ns),
                "events_ingested": total_events,
                "accuracy": acc,
                "no_memory_control": c_no,
                "shuffled_memory_control": c_shuf,
                "margin_vs_controls": margin,
                "reader": "llm" if reader_llm is not None else "context-lexical-proxy",
                "embedder": svc.embedder.model_id,
                "eval_seconds": elapsed,
            },
            "by_type": {k: mean(v) for k, v in sorted(by_type.items())},
            "notes": [
                "PUB uses raw-turn indexing when run without an observer pass; pass --model for the fixed local reader.",
                "Plan 25.7 requires margin_vs_controls >= 0.30 (30 pts) with a real reader.",
            ],
        }
    finally:
        timeutil.set_clock(None)
        svc.close()


def suite_pub(workdir: Path, data_dir: Path, *, seed: int = 1, embedder: str = "auto",
              reader_llm: Callable[[dict], dict] | None = None, lme_limit: int = 100,
              locomo_convs: int = 2) -> dict:
    data_dir = Path(data_dir)
    lme = find_longmemeval(data_dir)
    loc = find_locomo(data_dir)
    if not lme and not loc:
        return {
            "metrics": {},
            "skipped": True,
            "notes": [
                f"no public benchmark datasets found in {data_dir}. Download LongMemEval-S (longmemeval_s_cleaned.json) "
                "and/or LoCoMo (locomo10.json) there (check licences), then re-run `memfab eval run PUB --model <reader-tag>`."
            ],
        }
    cases: list[dict] = []
    if lme:
        cases += load_longmemeval_cases(lme, limit=lme_limit, seed=seed)
    if loc:
        cases += load_locomo_cases(loc, max_conversations=locomo_convs, seed=seed)
    return evaluate_cases(cases, workdir, embedder=embedder, reader_llm=reader_llm, seed=seed)
