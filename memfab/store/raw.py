"""Raw storage: append-only JSONL per stream + content-addressed zstd blobs (plan 8.4, 10.2, 23.4)."""
from __future__ import annotations

import hashlib
import json
import os
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Iterator

import zstandard as zstd

from memfab import timeutil


class RawStore:
    def __init__(self, workspace: Path, durability: str = "fsync", max_open: int = 32):
        self.workspace = Path(workspace)
        self.raw_dir = self.workspace / "raw"
        self.blobs_dir = self.workspace / "blobs"
        self.logs_dir = self.workspace / "logs"
        self.durability = durability
        self._lock = threading.Lock()
        self._handles: OrderedDict[str, object] = OrderedDict()
        self._max_open = max_open
        self._zcache: dict = {}
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.blobs_dir.mkdir(parents=True, exist_ok=True)

    # ---------------------------------------------------------------- paths
    @staticmethod
    def rel_path_for(stream_id: str, opened_at_iso: str) -> str:
        dt = timeutil.parse_iso(opened_at_iso)
        return f"raw/{dt.year:04d}/{dt.month:02d}/{stream_id}.jsonl"

    def abs(self, rel: str) -> Path:
        return self.workspace / rel

    # ---------------------------------------------------------------- append / read
    def _handle(self, rel: str):
        h = self._handles.get(rel)
        if h is not None:
            self._handles.move_to_end(rel)
            return h
        p = self.abs(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        h = open(p, "ab")
        self._handles[rel] = h
        while len(self._handles) > self._max_open:
            _, old = self._handles.popitem(last=False)
            try:
                old.close()
            except Exception:
                pass
        return h

    def append(self, rel: str, record: dict) -> tuple[int, int]:
        """Append one JSON line, flush (+fsync). Returns (byte_offset, byte_length incl. newline)."""
        data = (json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self._lock:
            h = self._handle(rel)
            offset = h.seek(0, os.SEEK_END)
            h.write(data)
            h.flush()
            if self.durability == "fsync":
                os.fsync(h.fileno())
        return offset, len(data)

    # ---------------------------------------------------------------- compression (sleep_backup, plan 16.4 job 14)
    def compress(self, rel: str) -> bool:
        """JSONL -> `<file>.zst` (one independent zstd frame per line) + `<file>.idx` (offset -> frame), then drop the
        plain file. Offsets recorded in `event_index` stay valid. Verified before the original is removed."""
        p = self.abs(rel)
        z, idx = p.with_name(p.name + ".zst"), p.with_name(p.name + ".idx")
        if not p.exists() or p.stat().st_size == 0:
            return False
        with self._lock:
            h = self._handles.pop(rel, None)
            if h:
                h.close()
        with open(p, "rb") as f:
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                return False                                    # torn tail: repair first, compress later
        c = zstd.ZstdCompressor(level=9)
        entries: list[list[int]] = []
        tmp = z.with_suffix(".tmp")
        sha = hashlib.sha256()
        off = zoff = 0
        with open(p, "rb") as f, open(tmp, "wb") as out:
            for line in f:
                sha.update(line)
                frame = c.compress(line)
                out.write(frame)
                entries.append([off, len(line), zoff, len(frame)])
                off, zoff = off + len(line), zoff + len(frame)
            out.flush()
            os.fsync(out.fileno())
        d, chk = zstd.ZstdDecompressor(), hashlib.sha256()
        data = tmp.read_bytes()
        for _o, _l, zo, zl in entries:
            chk.update(d.decompress(data[zo:zo + zl]))
        if chk.hexdigest() != sha.hexdigest():
            tmp.unlink(missing_ok=True)
            return False
        idx.write_text(json.dumps(entries), encoding="utf-8")
        os.replace(tmp, z)
        p.unlink()
        self._zcache.pop(rel, None)
        return True

    def _zindex(self, rel: str):
        got = self._zcache.get(rel)
        if got is None:
            p = self.abs(rel)
            idx = p.with_name(p.name + ".idx")
            if not idx.exists() or not p.with_name(p.name + ".zst").exists():
                return None
            entries = json.loads(idx.read_text(encoding="utf-8"))
            got = ({e[0]: e for e in entries}, entries)
            self._zcache[rel] = got
        return got

    def _zread(self, rel: str, entry: list[int]) -> bytes:
        p = self.abs(rel)
        with open(p.with_name(p.name + ".zst"), "rb") as f:
            f.seek(entry[2])
            return zstd.ZstdDecompressor().decompress(f.read(entry[3]))

    def read_at(self, rel: str, offset: int, length: int) -> dict | None:
        p = self.abs(rel)
        if not p.exists():
            z = self._zindex(rel)
            e = z[0].get(offset) if z else None
            if e is None:
                return None
            try:
                return json.loads(self._zread(rel, e).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                return None
        with open(p, "rb") as f:
            f.seek(offset)
            raw = f.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None

    def iter_lines(self, rel: str, start_offset: int = 0) -> Iterator[tuple[int, int, dict | None]]:
        """Yield (offset, length, record|None) for each complete line starting at start_offset."""
        p = self.abs(rel)
        if not p.exists():
            z = self._zindex(rel)
            for e in (z[1] if z else []):
                if e[0] >= start_offset:
                    try:
                        rec = json.loads(self._zread(rel, e).decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        rec = None
                    yield e[0], e[1], rec
            return
        with open(p, "rb") as f:
            f.seek(start_offset)
            off = start_offset
            for line in f:
                if not line.endswith(b"\n"):
                    break  # torn tail
                try:
                    rec = json.loads(line.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    rec = None
                yield off, len(line), rec
                off += len(line)

    def repair_torn_tail(self, rel: str) -> bool:
        """Truncate a partially written last line (no trailing newline); log it. Returns True if repaired."""
        p = self.abs(rel)
        if not p.exists() or p.stat().st_size == 0:
            return False
        with self._lock:
            h = self._handles.pop(rel, None)
            if h:
                h.close()
            with open(p, "rb+") as f:
                size = f.seek(0, os.SEEK_END)
                f.seek(max(0, size - 1))
                if f.read(1) == b"\n":
                    return False
                # find last newline
                back = min(size, 1 << 20)
                f.seek(size - back)
                chunk = f.read(back)
                idx = chunk.rfind(b"\n")
                cut = (size - back + idx + 1) if idx >= 0 else 0
                f.seek(cut)
                torn = f.read()
                f.truncate(cut)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        with open(self.logs_dir / "torn-lines.log", "ab") as lg:
            lg.write(f"{timeutil.now_iso()} {rel} offset={cut} bytes={len(torn)}\n".encode())
            lg.write(torn[:4096] + b"\n")
        return True

    def erase_spans(self, rel: str, spans: list[tuple[int, int, str]]) -> int:
        """Overwrite the given lines (offset, length incl. newline, event_id) with an erase marker padded to the same length, so
        every other offset stays valid (plan 22.5). Works on plain and compressed files. Returns lines blanked."""
        if not spans:
            return 0
        p = self.abs(rel)
        z = p.with_name(p.name + ".zst")
        recompress = False
        with self._lock:
            h = self._handles.pop(rel, None)
            if h:
                h.close()
        if not p.exists() and z.exists():                           # inflate, blank, deflate again
            d = zstd.ZstdDecompressor()
            idx = json.loads(p.with_name(p.name + ".idx").read_text(encoding="utf-8"))
            data = z.read_bytes()
            with open(p, "wb") as out:
                for _o, _l, zo, zl in idx:
                    out.write(d.decompress(data[zo:zo + zl]))
            z.unlink()
            p.with_name(p.name + ".idx").unlink(missing_ok=True)
            self._zcache.pop(rel, None)
            recompress = True
        n = 0
        with open(p, "rb+") as f:
            for off, length, event_id in spans:
                body = length - 1
                mark = json.dumps({"v": 1, "event_id": event_id, "erased": True}, separators=(",", ":")).encode()
                if len(mark) > body:
                    mark = b'{"erased":true}'
                if len(mark) > body:
                    mark = b"{}"
                f.seek(off)
                f.write(mark + b" " * (body - len(mark)) + b"\n")
                n += 1
            f.flush()
            os.fsync(f.fileno())
        if recompress:
            self.compress(rel)
        return n

    def close(self) -> None:
        with self._lock:
            for h in self._handles.values():
                try:
                    h.close()
                except Exception:
                    pass
            self._handles.clear()

    # ---------------------------------------------------------------- blobs
    def put_blob(self, content: str) -> tuple[str, str]:
        """Content-addressed zstd blob. Returns (blob_ref, sha256_hex)."""
        data = content.encode("utf-8")
        sha = hashlib.sha256(data).hexdigest()
        ref = f"blobs/{sha[:2]}/{sha}.zst"
        p = self.abs(ref)
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_bytes(zstd.ZstdCompressor(level=6).compress(data))
            os.replace(tmp, p)
        return ref, sha

    def get_blob(self, ref: str) -> str | None:
        p = self.abs(ref)
        if not p.exists():
            return None
        return zstd.ZstdDecompressor().decompress(p.read_bytes()).decode("utf-8")

    def delete_blob(self, ref: str) -> None:
        try:
            self.abs(ref).unlink()
        except FileNotFoundError:
            pass
