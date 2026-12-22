"""Embedder interface and the offline default (plan 13.1).

`HashEmbedder` is a deterministic, dependency-free lexical embedder (feature hashing of stems, bigrams and character
trigrams). It exists so the whole retrieval stack works and is testable without model downloads; semantic ONNX
models (bge-m3, EmbeddingGemma, bge-small) plug in through `OnnxEmbedder` and are chosen by the bake-off.
"""
from __future__ import annotations

import json
import logging
import math
import re

from memfab import textutil
import zlib
from functools import lru_cache
from pathlib import Path

import numpy as np

log = logging.getLogger("memfab.embed")

_STOP = frozenset("a an the and or of to in on for is it was were are be been am i you he she we they my me our your "
                  "his her its their this that these those with at by from as have has had do does did not no so if "
                  "then than but what which who whom how why when where about into over under up down out off can "
                  "could would should will shall may might must also just very".split())
_TOK = re.compile(r"[a-z0-9_]+")
_SUF = ("ization", "ation", "ingly", "ments", "ment", "ness", "ing", "edly", "ed", "ly")


def stem(w: str) -> str:
    """Tiny suffix stripper: only needs to map inflections of one word to the same key."""
    if len(w) <= 3:
        return w
    if w.endswith("ies") and len(w) > 4:
        w = w[:-3] + "y"
    elif w.endswith(("sses", "xes", "zes", "ches", "shes")):
        w = w[:-2]
    elif w.endswith("s") and not w.endswith(("ss", "us", "is")):
        w = w[:-1]
    for s in _SUF:
        if w.endswith(s) and len(w) - len(s) >= 3:
            w = w[: -len(s)]
            break
    if len(w) > 3 and w[-1] == w[-2] and w[-1] in "bdgmnprt":    # committed -> committ -> commit, running -> run
        w = w[:-1]
    if w.endswith("e") and len(w) > 3:
        w = w[:-1]
    return w


@lru_cache(maxsize=200_000)
def _feat(f: str, dim: int) -> tuple[int, float]:
    b = f.encode("utf-8")
    return zlib.crc32(b) % dim, 1.0 if (zlib.crc32(b, 0x9E3779B9) & 1) else -1.0


class Embedder:
    model_id: str = "base"
    dim: int = 0
    min_cos: float = 0.3            # vector-channel relevance floor (calibrated per model by the bake-off)
    dup_cos: float = 0.92           # near-duplicate merge threshold (same ns/subtype, entity overlap)
    tomb_cos: float = 0.90          # re-learning of a rejected statement
    lexical_guard: bool = False     # also require content-word overlap (for non-semantic embedders)
    solo_cos: float = 0.0           # a candidate found ONLY by the vector channel needs at least this cosine (0 = min_cos)
    semantic: bool = False

    def embed(self, texts: list[str], kind: str = "doc") -> np.ndarray:  # pragma: no cover - interface
        raise NotImplementedError


class HashEmbedder(Embedder):
    semantic = False

    def __init__(self, dim: int = 384):
        self.dim = dim
        self.model_id = f"hash-v1-{dim}"
        self.min_cos = 0.50   # calibrated on the eval world: gold p25 0.43, unanswerable p50 0.55 -> C2 is only trusted when strong
        # A feature-hash vector cannot tell "same fact restated" from "sibling fact with the same sentence shape" by
        # cosine alone (calibrated on the eval world: restatement text cosine 0.77-0.81 vs siblings up to 0.80), so merges need an
        # additional content-word guard and a lower cosine bar.
        self.solo_cos = 0.80      # sibling facts share sentence shape (cos 0.5-0.8): alone, the hash vector is not evidence
        self.dup_cos, self.tomb_cos, self.lexical_guard = 0.55, 0.60, True   # doc vectors include the verbatim: restatements 0.65-0.70

    def _vec(self, text: str) -> np.ndarray:
        v = np.zeros(self.dim, dtype=np.float32)
        words = textutil.words(text)
        stems = [stem(w) for w in words]
        counts: dict[str, float] = {}

        def add(f: str, w: float):
            counts[f] = counts.get(f, 0.0) + w

        for w, s in zip(words, stems):
            wt = 0.15 if w in _STOP else 1.0
            add("u:" + s, wt)
            if len(w) >= 5 and w not in _STOP:
                p = f"^{w}$"
                for i in range(len(p) - 2):
                    add("c:" + p[i:i + 3], 0.12)
        content = [s for w, s in zip(words, stems) if w not in _STOP]
        for a, b in zip(content, content[1:]):
            add(f"b:{a}_{b}", 0.6)
        for f, c in counts.items():
            idx, sign = _feat(f, self.dim)
            v[idx] += sign * (1.0 + math.log(c)) if c >= 1 else sign * c
        n = float(np.linalg.norm(v))
        return v / n if n > 0 else v

    def embed(self, texts: list[str], kind: str = "doc") -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        return np.stack([self._vec(t) for t in texts]).astype(np.float32)


class OnnxEmbedder(Embedder):
    """ONNX int8 CPU embedder. Folder: model.onnx, tokenizer.json, config.json {dim, max_len, query_prefix,
    doc_prefix, pooling: mean|cls, min_cos}. Requires `onnxruntime` and `tokenizers` (optional extras)."""

    semantic = True

    def __init__(self, folder: Path, threads: int = 2):
        import onnxruntime as ort  # noqa: PLC0415
        from tokenizers import Tokenizer  # noqa: PLC0415

        folder = Path(folder)
        cfg = json.loads((folder / "config.json").read_text(encoding="utf-8"))
        self.model_id = cfg.get("model_id") or folder.name
        self.dim = int(cfg["dim"])
        self.max_len = int(cfg.get("max_len", 512))
        self.qp, self.dp = cfg.get("query_prefix", ""), cfg.get("doc_prefix", "")
        self.pooling = cfg.get("pooling", "mean")
        self.min_cos = float(cfg.get("min_cos", 0.35))
        for k in ("dup_cos", "tomb_cos", "solo_cos"):          # calibrated per model by `memfab eval bakeoff`
            if k in cfg:
                setattr(self, k, float(cfg[k]))
        self.tok = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tok.enable_truncation(max_length=self.max_len)
        self.tok.enable_padding()
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.inter_op_num_threads = 1
        model = folder / cfg.get("model_file", "model.onnx")      # a model with external data keeps its original file name
        self.sess = ort.InferenceSession(str(model), so, providers=["CPUExecutionProvider"])
        self._inputs = {i.name for i in self.sess.get_inputs()}
        self.out_name = cfg.get("output")     # e.g. EmbeddingGemma: "sentence_embedding" (already pooled + projected)
        self._out_idx = [o.name for o in self.sess.get_outputs()].index(self.out_name) if self.out_name else 0

    def embed(self, texts: list[str], kind: str = "doc") -> np.ndarray:
        if not texts:
            return np.zeros((0, self.dim), dtype=np.float32)
        pre = self.qp if kind == "query" else self.dp
        out = []
        for i in range(0, len(texts), 16):
            enc = self.tok.encode_batch([pre + t for t in texts[i:i + 16]])
            ids = np.array([e.ids for e in enc], dtype=np.int64)
            mask = np.array([e.attention_mask for e in enc], dtype=np.int64)
            feeds = {"input_ids": ids, "attention_mask": mask}
            if "token_type_ids" in self._inputs:
                feeds["token_type_ids"] = np.zeros_like(ids)
            hid = self.sess.run(None, {k: v for k, v in feeds.items() if k in self._inputs})[self._out_idx]
            if self.out_name:
                v = hid
            elif self.pooling == "cls":
                v = hid[:, 0, :]
            else:
                m = mask[:, :, None].astype(np.float32)
                v = (hid * m).sum(1) / np.maximum(m.sum(1), 1e-9)
            n = np.linalg.norm(v, axis=1, keepdims=True)
            out.append((v / np.maximum(n, 1e-9)).astype(np.float32))
        return np.concatenate(out)


PREFERRED = ("embeddinggemma-300m-q4", "bge-m3-int8", "bge-small-en-v1.5-int8")   # order = Phase-4 bake-off result


def load_embedder(name: str, models_dir: Path, *, threads: int = 2) -> tuple[Embedder, str]:
    """Return (embedder, note). Falls back to the hash embedder when the requested ONNX model is absent."""
    name = (name or "auto").strip()
    models_dir = Path(models_dir)
    if name.startswith("hash"):
        dim = int(name.split("-")[1]) if "-" in name and name.split("-")[1].isdigit() else 384
        return HashEmbedder(dim), "hash embedder (explicit)"
    cands = list(PREFERRED) if name == "auto" else [name]
    for c in cands:
        d = models_dir / "embedders" / c
        mf = "model.onnx"
        if (d / "config.json").is_file():
            try:
                mf = json.loads((d / "config.json").read_text(encoding="utf-8")).get("model_file", mf)
            except ValueError:
                pass
        if (d / mf).is_file() and (d / "tokenizer.json").is_file() and (d / "config.json").is_file():
            try:
                return OnnxEmbedder(d, threads), f"onnx:{c}"
            except Exception as e:  # missing runtime or bad model: degrade, never crash startup
                log.warning("embedder %s failed to load (%s); using hash embedder", c, e)
                return HashEmbedder(384), f"hash fallback ({c} failed: {type(e).__name__})"
    return HashEmbedder(384), f"hash fallback (no ONNX model for {name!r} in {models_dir / 'embedders'})"


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b) + 1e-12))


def doc_text(text: str, verbatim: str | None, cues_json: str | None) -> str:
    """What gets embedded for a memory item (plan 13.2)."""
    out = text
    if verbatim:
        out += " | " + verbatim[:300]
    if cues_json:
        try:
            cues = json.loads(cues_json)
            if cues:
                out += " | cues: " + ", ".join(cues)
        except ValueError:
            pass
    return out
