"""Deterministic synthetic "project knowledge world" with exact gold (plan 25.5 A/C).

A world is a set of projects; each project has sessions in which the user states decisions/facts/lessons. For every
stated item the generator records gold (text, subtype, verbatim, evidence event) and derives the golden QA set:
single-fact, multi-hop (entity -> fact), temporal, knowledge-update (current + history), duplicates (re-statements)
and abstention (never stated). Gold is produced by the generator, never by the code under test.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field

PROJECTS = ["Atlas", "Borealis", "Cinder", "Dagger", "Ember", "Fjord", "Garnet", "Harbor", "Ivory", "Juniper", "Krypton",
            "Lantern", "Mosaic", "Nimbus", "Obsidian", "Pylon", "Quartz", "Raven", "Saffron", "Tundra", "Umber", "Vortex",
            "Willow", "Xenon", "Yarrow", "Zephyr", "Anvil", "Beacon", "Cobalt", "Delta"]
PURPOSES = ["session cache", "log rotation", "job scheduler", "image thumbnails", "search index", "rate limiting",
            "feature flags", "audit trail", "email delivery", "file uploads", "payment webhooks", "background workers",
            "config loading", "metrics export", "database migrations", "password hashing", "pdf rendering",
            "notification queue", "csv import", "api pagination", "backup snapshots", "health checks", "secret storage",
            "request tracing", "websocket gateway", "geo lookup", "retry policy", "schema validation", "data archival",
            "access tokens", "report export", "text tokenizer", "ocr pipeline", "thumbnail cache", "billing totals",
            "user avatars", "release notes", "build artifacts", "cron jobs", "dependency pinning"]
TOOLS = ["Redis", "Postgres", "SQLite", "RabbitMQ", "Kafka", "Celery", "Sidekick", "Prometheus", "Grafana", "Elastic",
         "Meilisearch", "Argon2", "Bcrypt", "Pillow", "Libvips", "WeasyPrint", "Pydantic", "Marshmallow", "Alembic",
         "Flyway", "Terraform", "Ansible", "Vault", "Consul", "Nginx", "Caddy", "Traefik", "Tenacity", "Backoff",
         "Loguru", "Structlog", "Sentry", "Jaeger", "Zipkin", "Minio", "Rclone", "Restic", "Borg", "Cron", "Systemd"]
REASONS = ["because it is simple to operate", "because latency matters here", "because the team already knows it",
           "because the licence is permissive", "because it runs fully offline", "because it keeps memory use small",
           "because the previous option kept crashing", "because it has the best Windows support"]
LESSON_CAUSES = ["a stale lockfile", "a missing environment variable", "a timezone mismatch", "an unclosed file handle",
                 "a race between two writers", "a wrong default encoding", "a hidden proxy setting", "a clock skew"]
FILLER = ["ok thanks", "sounds good", "let me check that", "run the tests again please", "looks fine to me",
          "continue with the next step", "can you show the diff", "great, keep going"]
OFFTOPIC_Q = ["what is the name of the user's cat", "who won the football match yesterday", "what is the capital of Australia",
              "how much does the user's rent cost", "which restaurant did we book for the anniversary",
              "what is the wifi password at the office", "what time is the dentist appointment tomorrow",
              "what is the user's favourite movie"]


@dataclass
class GoldItem:
    gid: str
    namespace: str
    project: str
    purpose: str
    tool: str
    subtype: str
    text: str
    verbatim: str
    session: int
    event_idx: int                      # index into the session's event list
    day: int                            # simulated day offset
    slot: tuple[str, str] | None = None  # (subject, predicate) for knowledge updates
    supersedes_gid: str | None = None
    dup_of: str | None = None            # re-statement of another gold item


@dataclass
class Session:
    namespace: str
    project: str
    day: int
    events: list[tuple[str, str]] = field(default_factory=list)   # (role, content)
    items: list[GoldItem] = field(default_factory=list)


@dataclass
class Question:
    qid: str
    kind: str                           # single | multihop | temporal | ku_current | ku_history | abstain | paraphrase
    text: str
    gold: list[str]                     # gids that answer it ([] for abstain)
    historical: bool = False
    forbidden: list[str] = field(default_factory=list)   # gids that must NOT be returned (superseded values for ku_current)


@dataclass
class World:
    seed: int
    sessions: list[Session]
    questions: list[Question]
    gold: dict[str, GoldItem]


def generate(seed: int = 1, n_projects: int = 12, facts_per_project: int = 6, ku_fraction: float = 0.25,
             dup_fraction: float = 0.12, n_abstain: int = 40) -> World:
    rng = random.Random(seed)
    projects = rng.sample(PROJECTS, min(n_projects, len(PROJECTS)))
    sessions: list[Session] = []
    gold: dict[str, GoldItem] = {}
    questions: list[Question] = []
    used_pairs: set[tuple[str, str]] = set()
    gid_n = 0

    def new_gid() -> str:
        nonlocal gid_n
        gid_n += 1
        return f"g{gid_n:04d}"

    for pi, project in enumerate(projects):
        ns = f"dev/{project.lower()}"
        purposes = rng.sample(PURPOSES, facts_per_project)
        sess = Session(ns, project, day=pi * 2 + 1)
        sessions.append(sess)
        project_items: list[GoldItem] = []
        for purpose in purposes:
            tool = rng.choice(TOOLS)
            reason = rng.choice(REASONS)
            say = f"For the {purpose} in the {project} project let's go with {tool}, {reason}."
            ev_idx = len(sess.events)
            sess.events.append(("user", say))
            sess.events.append(("assistant", f"Understood, I will use {tool} for the {purpose}."))
            if rng.random() < 0.5:
                sess.events.append(("user", rng.choice(FILLER)))
            text = f"Decided to use {tool} for the {purpose} in the {project} project, {reason}."
            it = GoldItem(new_gid(), ns, project, purpose, tool, "decision", text, say, len(sessions) - 1,
                          ev_idx, sess.day, slot=(f"{project} {purpose}", "uses"))
            sess.items.append(it)
            gold[it.gid] = it
            project_items.append(it)
            used_pairs.add((project, purpose))
        # a lesson per project
        cause = rng.choice(LESSON_CAUSES)
        lp = rng.choice(purposes)
        lsay = f"Lesson learned on {project}: the {lp} broke twice because of {cause}, so always check for {cause} first."
        l_idx = len(sess.events)
        sess.events.append(("user", lsay))
        lt = f"Lesson: on the {project} project the {lp} failed because of {cause}; check for {cause} first."
        lesson = GoldItem(new_gid(), ns, project, lp, "", "lesson", lt, lsay, len(sessions) - 1, l_idx, sess.day)
        sess.items.append(lesson)
        gold[lesson.gid] = lesson
        questions.append(Question(f"q_lesson_{lesson.gid}", "single",
                                  f"what went wrong with the {lp} on the {project} project", [lesson.gid]))

        # knowledge updates: a later session switches the tool for some purposes
        later = Session(ns, project, day=sess.day + 30)
        for it in project_items:
            if rng.random() < ku_fraction:
                new_tool = rng.choice([t for t in TOOLS if t != it.tool])
                say = f"We switched the {it.purpose} in the {project} project from {it.tool} to {new_tool}."
                k_idx = len(later.events)
                later.events.append(("user", say))
                later.events.append(("assistant", "Noted."))
                nt = f"Switched the {it.purpose} in the {project} project from {it.tool} to {new_tool}."
                ni = GoldItem(new_gid(), ns, project, it.purpose, new_tool, "decision", nt, say, -1,
                              k_idx, later.day, slot=it.slot, supersedes_gid=it.gid)
                later.items.append(ni)
                gold[ni.gid] = ni
                questions.append(Question(f"q_kuc_{ni.gid}", "ku_current",
                                          f"which tool does the {it.purpose} in the {project} project use now", [ni.gid],
                                          forbidden=[it.gid]))
                questions.append(Question(f"q_kuh_{ni.gid}", "ku_history",
                                          f"what did the {it.purpose} in the {project} project use before the switch to {new_tool}",
                                          [it.gid], historical=True))
        if later.items:
            sessions.append(later)
            for ni in later.items:
                ni.session = len(sessions) - 1

        # duplicates: the user restates a decision in a later session with slightly different wording
        dups = Session(ns, project, day=sess.day + 5)
        for it in project_items:
            if it.gid not in {g.supersedes_gid for g in later.items} and rng.random() < dup_fraction:
                say = f"Reminder: the {it.purpose} in the {project} project goes with {it.tool}, {rng.choice(REASONS)}."
                d_idx = len(dups.events)
                dups.events.append(("user", say))
                dt = f"Decided to use {it.tool} for the {it.purpose} in the {project} project."
                di = GoldItem(new_gid(), ns, project, it.purpose, it.tool, "decision", dt, say, -1, d_idx,
                              dups.day, slot=it.slot, dup_of=it.gid)
                dups.items.append(di)
                gold[di.gid] = di
        if dups.items:
            sessions.append(dups)
            for di in dups.items:
                di.session = len(sessions) - 1

        # single-fact + multihop + temporal questions for the (current) decisions
        superseded = {g.supersedes_gid for g in later.items}
        for it in project_items:
            if it.gid in superseded:
                continue
            questions.append(Question(f"q_s_{it.gid}", "single", f"what did we decide to use for the {it.purpose} in the {project} project", [it.gid]))
        for it in rng.sample(project_items, min(2, len(project_items))):
            if it.gid in superseded:
                continue
            questions.append(Question(f"q_mh_{it.gid}", "multihop", f"what did we decide about {it.tool} on {project}", [it.gid]))
            questions.append(Question(f"q_p_{it.gid}", "paraphrase",
                                      f"which technology handles {it.purpose} for {project}", [it.gid]))

    # abstention: plausible but never-stated project/purpose combinations + off-topic
    stated = {(g.project, g.purpose) for g in gold.values()}
    tries = 0
    while sum(q.kind == "abstain" for q in questions) < n_abstain - len(OFFTOPIC_Q) and tries < 5000:
        tries += 1
        project, purpose = rng.choice(projects), rng.choice(PURPOSES)
        if (project, purpose) in stated:
            continue
        stated.add((project, purpose))
        questions.append(Question(f"q_a_{len(questions)}", "abstain", f"what did we decide to use for the {purpose} in the {project} project", []))
    for i, t in enumerate(OFFTOPIC_Q):
        questions.append(Question(f"q_off_{i}", "abstain", t, []))
    # an unknown project name
    for i in range(4):
        questions.append(Question(f"q_unk_{i}", "abstain",
                                  f"what did we decide about the {rng.choice(PURPOSES)} in the Zorblax{i} project", []))
    return World(seed, sessions, questions, gold)
