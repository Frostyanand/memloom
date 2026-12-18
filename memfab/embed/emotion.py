"""Emotion prototypes from seed sentences (plan 13.1, 14.2 step 3)."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np

SEEDS_PATH = Path(__file__).with_name("emotion_seeds.json")


class EmotionPrototypes:
    def __init__(self, embedder):
        data = json.loads(SEEDS_PATH.read_text(encoding="utf-8"))
        self.labels = list(data)
        self.defaults = {k: (v["valence"], v["arousal"]) for k, v in data.items()}
        protos = []
        for k in self.labels:
            vs = embedder.embed(data[k]["seeds"], "doc")
            m = vs.mean(0)
            protos.append(m / (np.linalg.norm(m) + 1e-12))
        self.matrix = np.stack(protos)
        self.embedder = embedder

    def classify(self, qvec: np.ndarray, min_cos: float = 0.35, margin: float = 0.03) -> dict:
        """Top label if cosine >= min_cos and it beats the runner-up by `margin`, else neutral (plan 14.2)."""
        sims = self.matrix @ (qvec / (np.linalg.norm(qvec) + 1e-12))
        order = np.argsort(-sims)
        top, second = int(order[0]), int(order[1])
        label = self.labels[top]
        if sims[top] < min_cos or sims[top] - sims[second] < margin or label == "neutral":
            label = "neutral"
        v, a = self.defaults[label]
        return {"label": label, "valence": v, "arousal": a, "score": float(sims[top])}
