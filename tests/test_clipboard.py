import hashlib
import pytest
from _clipboard import (clipboard_hash, chunk_payload, should_sync,
                        mark_applied, MAX_CLIPBOARD_BYTES, CHUNK_SIZE)


def test_chunk_payload_single_chunk():
    data = b"hello"
    chunks = chunk_payload(data)
    assert len(chunks) == 1
    assert chunks[0] == data


def test_chunk_payload_multiple_chunks():
    data = b"x" * (CHUNK_SIZE + 1)
    chunks = chunk_payload(data)
    assert len(chunks) == 2
    assert b"".join(chunks) == data


def test_clipboard_hash_deterministic():
    assert clipboard_hash("hello") == clipboard_hash("hello")


def test_clipboard_hash_different_content():
    assert clipboard_hash("hello") != clipboard_hash("world")


def test_should_sync_first_time():
    state_hash = b""
    assert should_sync("new content", state_hash) is True


def test_should_sync_same_content_false():
    h = clipboard_hash("same")
    assert should_sync("same", h) is False


def test_should_sync_over_cap():
    big = "x" * (MAX_CLIPBOARD_BYTES + 1)
    assert should_sync(big, b"") is False


def test_mark_applied_returns_hash():
    h = mark_applied("hello")
    assert h == clipboard_hash("hello")
