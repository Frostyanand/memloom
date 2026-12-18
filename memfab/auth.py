"""Clients, scopes and tokens (plan 9.2, 19.1, 22.2)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets as pysecrets
from dataclasses import dataclass, field
from pathlib import Path

from memfab import timeutil

ROOT_NAMESPACES = {"dev", "ops", "agent", "master", "user", "life", "buddy"}
_NS_RE = re.compile(r"^[a-z0-9][a-z0-9_\-]*(?:/[a-z0-9][a-z0-9_\-]*)*$")


class ScopeDenied(Exception):
    def __init__(self, namespace: str, action: str):
        super().__init__(f"{action} on namespace {namespace!r} denied")
        self.namespace, self.action = namespace, action


_AGENT_RE = re.compile(r"^agent/[A-Za-z0-9][A-Za-z0-9_.\-]*$")


def valid_namespace(ns: str) -> bool:
    if ns.startswith("agent/"):
        return bool(_AGENT_RE.match(ns))  # module ids keep their case (Portable_Agentic-dev-kit)
    return bool(_NS_RE.match(ns)) and ns.split("/")[0] in ROOT_NAMESPACES


def privacy_for_namespace(ns: str) -> str:
    root = ns.split("/")[0]
    if root == "buddy":
        return "private"
    if root == "life" or ns == "user/profile":
        return "personal"
    return "normal"


def pattern_matches(pattern: str, ns: str) -> bool:
    """Patterns: exact, or trailing '*' (`dev/*` matches `dev/x` and `dev/x/y`; `dev*` as a prefix)."""
    if pattern.endswith("!share"):
        return False
    if pattern == "*":
        return True
    if pattern.endswith("/*"):
        base = pattern[:-2]
        return ns == base or ns.startswith(base + "/")
    if pattern.endswith("*"):
        return ns.startswith(pattern[:-1])
    return ns == pattern


@dataclass
class Client:
    client_id: str
    read_scopes: list[str] = field(default_factory=list)
    write_scopes: list[str] = field(default_factory=list)
    user_facing: bool = False
    can_admin: bool = False
    is_internal: bool = False

    def can_read(self, ns: str) -> bool:
        return any(pattern_matches(p, ns) for p in self.read_scopes)

    def can_write(self, ns: str) -> bool:
        return any(pattern_matches(p, ns) for p in self.write_scopes)

    def can_share(self, ns: str) -> bool:
        """`life!share`: only the restricted share-to-life operation."""
        return any(p.endswith("!share") and pattern_matches(p[: -len("!share")], ns) for p in self.write_scopes)

    def require_read(self, ns: str) -> None:
        if not self.can_read(ns):
            raise ScopeDenied(ns, "read")

    def require_write(self, ns: str) -> None:
        if not self.can_write(ns):
            raise ScopeDenied(ns, "write")

    def narrow(self, requested: list[str] | None) -> list[str]:
        """Narrow default read scopes by a request; never widen (plan 14.1)."""
        if not requested:
            return list(self.read_scopes)
        out = []
        for r in requested:
            if any(pattern_matches(p, r.rstrip("*").rstrip("/")) or pattern_matches(p, r) for p in self.read_scopes):
                out.append(r)
            else:
                # request may be broader pattern than a scope (e.g. `dev/*` vs scope `dev/jarvis`): keep the intersection
                out.extend(p for p in self.read_scopes if pattern_matches(r, p.rstrip("*").rstrip("/")))
        return out

    def filter_readable(self, namespaces: list[str]) -> list[str]:
        return [n for n in namespaces if self.can_read(n)]


DEFAULT_CLIENTS: dict[str, dict] = {
    "Portable_Agentic-dev-kit": dict(read=["dev/*", "user/prefs", "agent/Portable_Agentic-dev-kit"],
                                     write=["dev/*", "agent/Portable_Agentic-dev-kit"], user_facing=True),
    "cli-bridge": dict(read=["dev/*", "user/prefs"], write=["dev/*", "agent/cli-bridge"], user_facing=False),
    "audio-engine": dict(read=["agent/audio-engine", "user/prefs"], write=["agent/audio-engine", "master"],
                         user_facing=True),
    "master": dict(read=["dev/*", "ops/*", "agent/*", "master", "user/*", "life"],
                   write=["dev/*", "ops/*", "master", "user/prefs", "life"], user_facing=True),
    "scheduler": dict(read=["ops/*", "user/prefs"], write=["ops/*"], user_facing=False),
    "buddy": dict(read=["buddy", "life", "user/prefs", "user/profile"], write=["buddy", "life!share"],
                  user_facing=True),
    "ui": dict(read=["*"], write=["*"], user_facing=True, admin=True),
    "worker": dict(read=["*"], write=[], user_facing=False, internal=True),
}


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def new_token() -> str:
    return base64.urlsafe_b64encode(pysecrets.token_bytes(32)).decode().rstrip("=")


def verify_token(token: str, token_hash: str) -> bool:
    return hmac.compare_digest(hash_token(token), token_hash)


def restrict_file_to_user(path: Path) -> None:
    """Owner-only ACL on Windows (icacls); chmod 600 elsewhere. Best effort, never raises."""
    try:
        if os.name == "nt":
            import getpass
            import subprocess

            user = getpass.getuser()
            subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:(R,W)"],
                           capture_output=True, check=False, timeout=15)
        else:
            os.chmod(path, 0o600)
    except Exception:
        pass


class ClientRegistry:
    """api_client table access (read through the Database wrapper passed in)."""

    def __init__(self, db, clients_dir: Path):
        self.db = db
        self.clients_dir = Path(clients_dir)
        self._cache: dict[str, Client] = {}

    def issue(self, client_id: str, read: list[str], write: list[str], *, user_facing=False, can_admin=False,
              is_internal=False, write_token_file: bool = True) -> str:
        for s in read + write:
            base = s.replace("!share", "")
            if base != "*" and not (base.endswith("*") or valid_namespace(base)):
                raise ValueError(f"invalid scope {s!r}")
        token = new_token()
        h = hash_token(token)

        def _w(c):
            c.execute(
                "INSERT INTO api_client(client_id, token_hash, read_scopes_json, write_scopes_json, user_facing, "
                "can_admin, is_internal, created_at, revoked_at) VALUES (?,?,?,?,?,?,?,?,NULL) "
                "ON CONFLICT(client_id) DO UPDATE SET token_hash=excluded.token_hash, "
                "read_scopes_json=excluded.read_scopes_json, write_scopes_json=excluded.write_scopes_json, "
                "user_facing=excluded.user_facing, can_admin=excluded.can_admin, is_internal=excluded.is_internal, "
                "revoked_at=NULL",
                (client_id, h, json.dumps(read), json.dumps(write), int(user_facing), int(can_admin),
                 int(is_internal), timeutil.now_iso()))

        self.db.write(_w)
        self._cache.clear()
        if write_token_file:
            self.clients_dir.mkdir(parents=True, exist_ok=True)
            p = self.clients_dir / f"{client_id}.token"
            p.write_text(token, encoding="utf-8")
            restrict_file_to_user(p)
        return token

    def revoke(self, client_id: str) -> None:
        self.db.write(lambda c: c.execute("UPDATE api_client SET revoked_at=? WHERE client_id=?",
                                          (timeutil.now_iso(), client_id)))
        self._cache.clear()

    def set_scopes(self, client_id: str, read: list[str], write: list[str]) -> None:
        self.db.write(lambda c: c.execute("UPDATE api_client SET read_scopes_json=?, write_scopes_json=? WHERE client_id=?",
                                          (json.dumps(read), json.dumps(write), client_id)))
        self._cache.clear()

    def list(self) -> list[dict]:
        rows = self.db.query("SELECT client_id, read_scopes_json, write_scopes_json, user_facing, can_admin, "
                             "is_internal, created_at, revoked_at FROM api_client ORDER BY client_id")
        return [dict(client_id=r["client_id"], read=json.loads(r["read_scopes_json"]),
                     write=json.loads(r["write_scopes_json"]), user_facing=bool(r["user_facing"]),
                     can_admin=bool(r["can_admin"]), is_internal=bool(r["is_internal"]),
                     created_at=r["created_at"], revoked=bool(r["revoked_at"])) for r in rows]

    def authenticate(self, token: str) -> Client | None:
        if not token:
            return None
        h = hash_token(token)
        row = self.db.query_one("SELECT * FROM api_client WHERE token_hash=? AND revoked_at IS NULL", (h,))
        if row is None or not hmac.compare_digest(row["token_hash"], h):
            return None
        return Client(client_id=row["client_id"], read_scopes=json.loads(row["read_scopes_json"]),
                      write_scopes=json.loads(row["write_scopes_json"]), user_facing=bool(row["user_facing"]),
                      can_admin=bool(row["can_admin"]), is_internal=bool(row["is_internal"]))

    def issue_defaults(self) -> dict[str, str]:
        out = {}
        for cid, d in DEFAULT_CLIENTS.items():
            out[cid] = self.issue(cid, d["read"], d["write"], user_facing=d.get("user_facing", False),
                                  can_admin=d.get("admin", False), is_internal=d.get("internal", False),
                                  write_token_file=cid != "worker")
        return out
