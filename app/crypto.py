from __future__ import annotations

import hashlib
import os
from base64 import b64decode
from typing import Final

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import Settings

NONCE_BYTES: Final[int] = 12


def _master(settings: Settings) -> bytes:
    seed = settings.encryption_key or settings.master_key
    return hashlib.sha256(seed.encode("utf-8")).digest()


def encrypt(settings: Settings, plaintext: str) -> bytes:
    nonce = os.urandom(NONCE_BYTES)
    ciphertext = AESGCM(_master(settings)).encrypt(nonce, plaintext.encode("utf-8"), None)
    return nonce + ciphertext


def decrypt(settings: Settings, blob: bytes) -> str:
    nonce, ciphertext = blob[:NONCE_BYTES], blob[NONCE_BYTES:]
    return AESGCM(_master(settings)).decrypt(nonce, ciphertext, None).decode("utf-8")


def decode_key_material(raw: str) -> str:
    try:
        return b64decode(raw).decode("utf-8")
    except Exception:
        return raw
