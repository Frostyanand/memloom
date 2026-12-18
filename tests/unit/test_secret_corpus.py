"""SEC gate: >=200 generated positives all redacted; >=500 negatives (our own source + docs) <=1% false positives."""
import random
import string
from pathlib import Path

import pytest

from memfab.ingest import secrets

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parent.parent.parent


def rnd(rng, n, alphabet=string.ascii_letters + string.digits):
    return "".join(rng.choice(alphabet) for _ in range(n))


def positives():
    rng = random.Random(7)
    out = []
    for _ in range(25):
        out += [
            f"sk-ant-api03-{rnd(rng, 40, string.ascii_letters + string.digits + '_-')}",
            f"sk-proj-{rnd(rng, 40)}",
            f"sk-{rnd(rng, 48)}",
            f"ghp_{rnd(rng, 36)}",
            f"github_pat_{rnd(rng, 50, string.ascii_letters + string.digits + '_')}",
            "AKIA" + rnd(rng, 16, string.ascii_uppercase + string.digits),
            "AIza" + rnd(rng, 35, string.ascii_letters + string.digits + "_-"),
            f"xoxb-{rnd(rng, 12, string.digits)}-{rnd(rng, 24)}",
            f"eyJ{rnd(rng, 20)}.eyJ{rnd(rng, 30)}.{rnd(rng, 30)}",
            f"Authorization: Bearer {rnd(rng, 40, string.ascii_letters + string.digits + '._-')}",
            f"api_key = '{rnd(rng, 24)}'",
            f"export PASSWORD={rnd(rng, 14)}!x",
            f"Server=db;Uid=sa;Pwd={rnd(rng, 12)};Database=x",
            f"-----BEGIN OPENSSH PRIVATE KEY-----\n{rnd(rng, 200)}\n-----END OPENSSH PRIVATE KEY-----".replace("OPENSSH ", "RSA "),
        ]
    return out


def negatives():
    lines = []
    for p in list((ROOT / "memfab").rglob("*.py")) + [ROOT / "docs" / "IMPLEMENTATION_PLAN.md", ROOT / "docs" / "CORE_CONTRACT.md"]:
        # skip the redaction module's own regex table (it quotes patterns, not secrets)
        if p.name == "secrets.py" and p.parent.name == "ingest":
            continue
        for ln in p.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ln.strip() and "REDACTED" not in ln and "sk-" not in ln and "AKIA" not in ln:
                lines.append(ln)
    return lines


def test_secret_positives_all_redacted():
    ps = positives()
    assert len(ps) >= 200
    miss = [p for p in ps if secrets.redact(p)[1] == 0 or secrets.has_secret(secrets.redact(p)[0])]
    assert not miss, miss[:3]


def test_secret_false_positive_rate():
    ns = negatives()
    assert len(ns) >= 500
    fp = [ln for ln in ns if secrets.redact(ln)[1] > 0]
    rate = len(fp) / len(ns)
    assert rate <= 0.01, (rate, fp[:8])
