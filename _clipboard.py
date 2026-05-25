# _clipboard.py
# Clipboard sync helpers: hashing, chunking, loop prevention.
# INLINED into server.py and client.py — never imported at runtime.
from __future__ import annotations

import hashlib

MAX_CLIPBOARD_BYTES = 4 * 1024 * 1024   # 4 MB
CHUNK_SIZE          = 64 * 1024          # 64 KB


def clipboard_hash(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).digest()


def chunk_payload(data: bytes) -> list[bytes]:
    return [data[i:i + CHUNK_SIZE] for i in range(0, max(1, len(data)), CHUNK_SIZE)]


def should_sync(text: str, last_hash: bytes) -> bool:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) > MAX_CLIPBOARD_BYTES:
        return False
    return clipboard_hash(text) != last_hash


def mark_applied(text: str) -> bytes:
    """Call after applying a received clipboard payload. Returns hash to store."""
    return clipboard_hash(text)
