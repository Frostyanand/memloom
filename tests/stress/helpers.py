"""Shared builders for the adversarial suites: they plant memory the way the pipeline would, through the real write helpers."""
import json

from memfab.store import memory as M

DEV, MASTER, BUDDY, UI = "Portable_Agentic-dev-kit", "master", "buddy", "ui"
PASS = "correct horse battery staple"


def call(h, who, method, path, **kw):
    """Never raises: a server crash is reported as a 599 so a test can assert on it with a readable message."""
    try:
        return h.req(method, path, who=who, **kw)
    except Exception as e:                                        # noqa: BLE001
        class R:
            status_code = 599
            text = f"SERVER EXCEPTION {type(e).__name__}: {e}"

            def json(self):
                return {}
        return R()


def remember(h, text, ns="life", subtype="user_fact", who=MASTER, origin="user", **kw):
    r = h.req("POST", "/v1/memories", who=who, json={"namespace": ns, "subtype": subtype, "text": text, "origin": origin, **kw})
    assert r.status_code == 200, (r.status_code, r.text[:300])
    return r.json()


def recall(h, query, who=MASTER, scopes=("dev/*", "ops/*", "agent/*", "master", "user/*", "life"), budget=1500, **kw):
    r = h.req("POST", "/v1/recall", who=who, json={"query": query, "scopes": list(scopes), "budget": budget, **kw})
    assert r.status_code == 200, (r.status_code, r.text[:300])
    return r.json()


def plant_buddy(h, text, *, ns="buddy", subtype="emotional_event", entities=(), importance=0.8, trust="S2", **kw):
    """Insert straight into the vault (or the main store for ns=life) with emotion fields, then embed."""
    store = h.svc.vault.stack if ns == "buddy" else h.svc

    def _w(c):
        pairs = []
        for name in entities:
            eid = M.resolve_entity(c, ns, name, "person", privacy="private" if ns == "buddy" else "personal")
            pairs.append((eid, "mention"))
        return M.insert_item(c, namespace=ns, type="personal", subtype=subtype, text=text, importance=importance, trust=trust,
                             privacy="private" if ns == "buddy" else "personal", source_module="buddy", extractor="observer:test",
                             entities=pairs, **kw)
    mid = store.db.write(_w)
    return mid


def embed_all(h):
    h.svc.embed.drain(batch=512)
    if h.svc.vault.stack is not None:
        h.svc.vault.stack.embed.drain(batch=512)


def turn(h, text, who=BUDDY, **kw):
    return h.req("POST", "/v1/buddy/turn-context", who=who, json={"text": text, **kw})


def feedback(h, session, mentioned=(), used=()):
    return h.req("POST", "/v1/feedback", who=BUDDY, json={"session_id": session, "mentioned": list(mentioned), "used": list(used)})
