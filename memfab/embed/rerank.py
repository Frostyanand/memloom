"""Cross-encoder reranker (plan 14.5): ONNX int8, CPU. Folder models/rerankers/<name>/ with model.onnx + tokenizer.json
(+ optional config.json {max_len}). `score` returns raw logits: higher = the document answers the query."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import numpy as np

log = logging.getLogger("memfab.rerank")


class OnnxReranker:
    def __init__(self, folder: Path, threads: int = 2):
        import onnxruntime as ort  # noqa: PLC0415
        from tokenizers import Tokenizer  # noqa: PLC0415

        folder = Path(folder)
        cfg = json.loads((folder / "config.json").read_text(encoding="utf-8")) if (folder / "config.json").is_file() else {}
        self.model_id = cfg.get("model_id") or folder.name
        self.tok = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tok.enable_truncation(max_length=int(cfg.get("max_len", 256)))
        self.tok.enable_padding()
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        so.inter_op_num_threads = 1
        self.sess = ort.InferenceSession(str(folder / "model.onnx"), so, providers=["CPUExecutionProvider"])
        self._inputs = {i.name for i in self.sess.get_inputs()}

    def score(self, query: str, texts: list[str]) -> list[float]:
        out: list[float] = []
        for i in range(0, len(texts), 16):
            enc = self.tok.encode_batch([(query, t) for t in texts[i:i + 16]])
            feeds = {"input_ids": np.array([e.ids for e in enc], dtype=np.int64),
                     "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64),
                     "token_type_ids": np.array([e.type_ids for e in enc], dtype=np.int64)}
            logits = self.sess.run(None, {k: v for k, v in feeds.items() if k in self._inputs})[0]
            out.extend(float(x) for x in np.asarray(logits).reshape(len(enc), -1)[:, 0])
        return out


def load_reranker(name: str, models_dir: Path, *, threads: int = 2):
    d = Path(models_dir) / "rerankers" / name
    if not name or not (d / "model.onnx").is_file() or not (d / "tokenizer.json").is_file():
        return None
    try:
        return OnnxReranker(d, threads)
    except Exception as e:  # noqa: BLE001 - degrade, never crash startup
        log.warning("reranker %s failed to load (%s); continuing without it", name, e)
        return None
