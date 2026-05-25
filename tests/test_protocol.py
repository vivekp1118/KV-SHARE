from __future__ import annotations

import struct

import msgpack
import pytest

from _protocol import encode_frame, decode_frame, MSG_HELLO, MSG_KEY_DOWN, MSG_RESYNC


def test_encode_frame_has_length_prefix():
    msg = {"t": MSG_HELLO, "version": 1}
    frame = encode_frame(msg)
    length = struct.unpack(">I", frame[:4])[0]
    assert length == len(frame) - 4


def test_encode_decode_roundtrip():
    msg = {"t": MSG_KEY_DOWN, "vk": 65, "scancode": 30, "char": "a",
           "modifiers_snapshot": {}, "event_id": 1, "ts": 1.0}
    assert decode_frame(encode_frame(msg)[4:]) == msg


def test_decode_frame_binary_safe():
    msg = {"t": "CLIPBOARD", "mime": "text/plain", "payload": b"\x00\xff\xfe", "seq": 0, "total_chunks": 1}
    decoded = decode_frame(encode_frame(msg)[4:])
    assert decoded["payload"] == b"\x00\xff\xfe"


def test_encode_frame_returns_bytes():
    assert isinstance(encode_frame({"t": "PING", "seq": 0, "sender_monotonic_ts": 0.0}), bytes)


# --- Part B: Message builder functions ---

from _protocol import (build_hello, build_welcome, build_key_down, build_key_up,
                       build_mouse_move, build_mouse_button, build_mouse_scroll,
                       build_enter_screen, build_leave_screen, build_ping, build_pong,
                       build_resync, build_kill, build_clipboard)


def test_build_hello_fields():
    msg = build_hello(auth_key="tok", hostname="pc", screen_w=1920, screen_h=1080)
    assert msg["t"] == MSG_HELLO
    assert msg["auth_key"] == "tok"
    assert msg["screen_w"] == 1920
    assert "capabilities" in msg


def test_build_key_down_has_event_id():
    msg = build_key_down(vk=65, scancode=30, char="a", modifiers={}, event_id=7, ts=1.0)
    assert msg["event_id"] == 7
    assert msg["vk"] == 65


def test_build_mouse_move_normalized():
    msg = build_mouse_move(x_norm=0.5, y_norm=0.25, event_id=1, ts=0.0)
    assert 0.0 <= msg["x_norm"] <= 1.0


def test_build_ping_pong_echo():
    ping = build_ping(seq=42, ts=1.5)
    pong = build_pong(seq=ping["seq"], ts=ping["sender_monotonic_ts"])
    assert pong["seq"] == 42


def test_build_resync_fields():
    msg = build_resync(held_keys=[65], held_buttons=["left"], modifiers={}, lock_state={})
    assert msg["t"] == MSG_RESYNC
    assert 65 in msg["held_keys"]
