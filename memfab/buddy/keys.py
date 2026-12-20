"""Vault key handling: Windows DPAPI protection and the offline recovery kit (plan 18.2).

DPAPI ties the key to this Windows user profile, so a reinstall or a new profile loses it. The recovery kit wraps the same
key with a passphrase-derived key (scrypt N=2^15, r=8, p=1 -> AES-256-GCM) so the owner can restore it from a printout.
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import sys
from ctypes import wintypes

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

CRYPTPROTECT_UI_FORBIDDEN = 0x1
KIT_MAGIC = "MEMFAB-VAULT-RECOVERY-KIT v1"


class KeyError_(Exception):
    pass


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes) -> tuple[_Blob, ctypes.Array]:
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def dpapi_available() -> bool:
    return sys.platform == "win32"


def _call(fn_name: str, data: bytes, entropy: bytes | None) -> bytes:
    if not dpapi_available():
        raise KeyError_("Windows DPAPI is not available on this platform")
    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    fn = getattr(crypt32, fn_name)
    fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.c_void_p,
                   wintypes.DWORD, ctypes.POINTER(_Blob)]
    fn.restype = wintypes.BOOL
    inp, keep1 = _blob(data)
    ent, keep2 = _blob(entropy) if entropy else (None, None)
    out = _Blob()
    ok = fn(ctypes.byref(inp), None, ctypes.byref(ent) if ent is not None else None, None, None,
            CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out))
    if not ok:
        raise KeyError_(f"{fn_name} failed (Windows error {ctypes.GetLastError()})")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def dpapi_protect(data: bytes, entropy: bytes | None = None) -> bytes:
    return _call("CryptProtectData", data, entropy)


def dpapi_unprotect(blob: bytes, entropy: bytes | None = None) -> bytes:
    return _call("CryptUnprotectData", blob, entropy)


def new_key() -> bytes:
    return os.urandom(32)


def key_hex(key: bytes) -> str:
    return key.hex()


# ---------------------------------------------------------------------------------------------- recovery kit
def _derive(passphrase: str, salt: bytes, n: int = 2 ** 15, r: int = 8, p: int = 1) -> bytes:
    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(passphrase.encode("utf-8"))


def make_recovery_kit(key: bytes, passphrase: str, *, scrypt_n: int = 2 ** 15) -> str:
    if len(passphrase) < 8:
        raise KeyError_("the recovery passphrase must be at least 8 characters")
    salt, nonce = os.urandom(16), os.urandom(12)
    ct = AESGCM(_derive(passphrase, salt, scrypt_n)).encrypt(nonce, key, KIT_MAGIC.encode())
    payload = {"v": 1, "kdf": "scrypt", "n": scrypt_n, "r": 8, "p": 1, "salt": base64.b64encode(salt).decode(),
               "nonce": base64.b64encode(nonce).decode(), "ct": base64.b64encode(ct).decode()}
    body = base64.b64encode(json.dumps(payload).encode()).decode()
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return "\n".join([
        KIT_MAGIC, "",
        "This file lets you restore the Jarvis buddy memory vault if this Windows user profile is ever lost.",
        "Keep a copy OFFLINE (printed or on a USB stick). It is useless without your recovery passphrase, and the",
        "passphrase cannot be reset: if you lose both, the buddy memories cannot be read again.", "",
        "Restore with:  memfab vault recover --kit recovery-kit.txt", "",
        "-----BEGIN KIT-----", *lines, "-----END KIT-----", ""])


def open_recovery_kit(text: str, passphrase: str) -> bytes:
    try:
        body = text.split("-----BEGIN KIT-----", 1)[1].split("-----END KIT-----", 1)[0]
        payload = json.loads(base64.b64decode("".join(body.split())))
        salt, nonce, ct = (base64.b64decode(payload[k]) for k in ("salt", "nonce", "ct"))
        return AESGCM(_derive(passphrase, salt, int(payload["n"]), int(payload["r"]), int(payload["p"]))
                      ).decrypt(nonce, ct, KIT_MAGIC.encode())
    except KeyError_:
        raise
    except Exception as e:  # noqa: BLE001 - wrong passphrase, damaged kit, wrong file
        raise KeyError_("the recovery kit could not be opened (wrong passphrase or damaged file)") from e
