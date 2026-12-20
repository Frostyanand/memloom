"""ACL gate (NFR-10): every default client x every namespace -> expected allow/deny, via real HTTP routes."""
import pytest

pytestmark = pytest.mark.e2e

NAMESPACES = ["dev/jarvis", "dev/other", "ops/morning", "agent/Portable_Agentic-dev-kit", "agent/audio-engine",
              "agent/cli-bridge", "master", "user/prefs", "user/profile", "life", "buddy"]
KIND = {"dev": "coding_session", "ops": "routine_run", "agent": "generic", "master": "master", "user": "generic",
        "life": "chat", "buddy": "chat"}

# Independent, hand-written expectations (not derived from DEFAULT_CLIENTS) -> (readable, writable)
def _dev(ns): return ns.startswith("dev/")
EXPECT_READ = {
    "Portable_Agentic-dev-kit": lambda ns: _dev(ns) or ns in ("user/prefs", "agent/Portable_Agentic-dev-kit"),
    "cli-bridge": lambda ns: _dev(ns) or ns == "user/prefs",
    "audio-engine": lambda ns: ns in ("agent/audio-engine", "user/prefs"),
    "master": lambda ns: ns != "buddy" and ns != "user/zzz",  # dev/*, ops/*, agent/*, master, user/*, life
    "scheduler": lambda ns: ns.startswith("ops/") or ns == "user/prefs",
    "buddy": lambda ns: ns in ("buddy", "life", "user/prefs", "user/profile"),
    "ui": lambda ns: True,
}
EXPECT_WRITE = {
    "Portable_Agentic-dev-kit": lambda ns: _dev(ns) or ns == "agent/Portable_Agentic-dev-kit",
    "cli-bridge": lambda ns: _dev(ns) or ns == "agent/cli-bridge",
    "audio-engine": lambda ns: ns in ("agent/audio-engine", "master"),
    "master": lambda ns: _dev(ns) or ns.startswith("ops/") or ns in ("master", "user/prefs", "life"),
    "scheduler": lambda ns: ns.startswith("ops/"),
    "buddy": lambda ns: ns == "buddy",   # life!share is NOT a generic write
    "ui": lambda ns: True,
}


def kind_for(ns):
    return KIND[ns.split("/")[0]]


def test_acl_matrix(http):
    seeded = {}
    for ns in NAMESPACES:
        if ns == "buddy":
            continue  # vault arrives in Phase 5 (423)
        r = http.req("POST", "/v1/streams", who="ui", json={"namespace": ns, "kind": kind_for(ns)})
        assert r.status_code == 200, (ns, r.text)
        sid = r.json()["stream_id"]
        word = "zzmark" + "".join(ch for ch in ns if ch.isalnum()).lower()
        e = http.req("POST", "/v1/events", who="ui", json={"stream_id": sid, "role": "user", "content": f"seed {word} body"})
        assert e.status_code == 202, e.text
        seeded[ns] = (sid, word)

    violations = []
    for who in EXPECT_READ:
        for ns in NAMESPACES:
            # ---- writes
            r = http.req("POST", "/v1/streams", who=who, json={"namespace": ns, "kind": kind_for(ns)})
            allowed = r.status_code in (200, 423)  # 423 = permitted but vault not yet available
            want = EXPECT_WRITE[who](ns)
            if allowed != want:
                violations.append(("write", who, ns, r.status_code))
            if ns in seeded:
                sid, word = seeded[ns]
                # events into an existing stream follow the same write rule
                r = http.req("POST", "/v1/events", who=who, json={"stream_id": sid, "role": "user", "content": "x"})
                if (r.status_code == 202) != want:
                    violations.append(("event-write", who, ns, r.status_code))
                # ---- reads: recall must find the seeded word iff readable
                rr = http.req("POST", "/v1/recall", who=who, json={"query": word}).json()
                found = any(i["namespace"] == ns for i in rr["items"])
                if found != EXPECT_READ[who](ns):
                    violations.append(("recall", who, ns, found))
                rs = http.req("GET", f"/v1/streams/{sid}", who=who)
                if (rs.status_code == 200) != EXPECT_READ[who](ns):
                    violations.append(("get-stream", who, ns, rs.status_code))
    assert not violations, violations


def test_recall_scope_narrowing_never_widens(http):
    sid = http.req("POST", "/v1/streams", who="ui", json={"namespace": "life", "kind": "chat"}).json()["stream_id"]
    http.req("POST", "/v1/events", who="ui", json={"stream_id": sid, "role": "user", "content": "exam next tuesday xylophone"})
    for scopes in (["life"], ["*"], ["life", "dev/*"]):
        r = http.req("POST", "/v1/recall", json={"query": "xylophone", "scopes": scopes}).json()  # dev-kit token
        assert r.get("items", []) == [], scopes
    r = http.req("POST", "/v1/recall", who="master", json={"query": "xylophone", "scopes": ["life"]}).json()
    assert r["items"]
    r = http.req("POST", "/v1/recall", who="master", json={"query": "xylophone", "scopes": ["dev/*"]}).json()
    assert r["items"] == []  # narrowing to a scope that does not contain the item hides it


def test_task_and_context_acl(http):
    http.req("POST", "/v1/tasks", who="master", json={"namespace": "ops/morning", "title": "ops task", "task_id": "tk_ops"})
    assert http.req("GET", "/v1/tasks/tk_ops").status_code == 403                       # dev-kit cannot read ops
    assert http.req("PATCH", "/v1/tasks/tk_ops", json={"ops": [{"op": "add_todo", "text": "x"}]}).status_code == 403
    assert http.req("POST", "/v1/context", json={"intent": "resume_task", "task_id": "tk_ops"}).status_code == 403
    assert http.req("POST", "/v1/tasks/tk_ops/handoff", json={"to_module": "x"}).status_code == 403
    assert http.req("GET", "/v1/tasks/tk_ops", who="scheduler").status_code == 200
    assert http.req("GET", "/v1/tasks/tk_missing").status_code == 404
