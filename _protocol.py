from __future__ import annotations

# _protocol.py
# Protocol constants and framing for the KVM system.
# This file is INLINED (copy-pasted) into server.py and client.py — never imported at runtime.

import struct
import msgpack

# Message type constants
MSG_HELLO          = "HELLO"
MSG_WELCOME        = "WELCOME"
MSG_KEY_DOWN       = "KEY_DOWN"
MSG_KEY_UP         = "KEY_UP"
MSG_MOUSE_MOVE     = "MOUSE_MOVE"
MSG_MOUSE_BUTTON   = "MOUSE_BUTTON"
MSG_MOUSE_SCROLL   = "MOUSE_SCROLL"
MSG_ENTER_SCREEN   = "ENTER_SCREEN"
MSG_LEAVE_SCREEN   = "LEAVE_SCREEN"
MSG_CLIPBOARD      = "CLIPBOARD"
MSG_PING           = "PING"
MSG_PONG           = "PONG"
MSG_RESYNC         = "RESYNC"
MSG_KILL           = "KILL"

PROTOCOL_VERSION   = 1
DEFAULT_PORT       = 24800


def encode_frame(msg: dict) -> bytes:
    payload = msgpack.packb(msg, use_bin_type=True)
    return struct.pack(">I", len(payload)) + payload


def decode_frame(data: bytes) -> dict:
    return msgpack.unpackb(data, raw=False)


def _recv_exact(sock, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("EOF reading from socket")
        buf += chunk
    return buf


def recv_frame(sock) -> dict:
    """Read one length-prefixed frame from sock. sock must have a 1 s timeout set."""
    header = _recv_exact(sock, 4)
    length = struct.unpack(">I", header)[0]
    if length > 8 * 1024 * 1024:  # sanity cap: 8 MB
        raise ValueError(f"Frame too large: {length} bytes")
    payload = _recv_exact(sock, length)
    return decode_frame(payload)


def build_hello(*, auth_key: str, hostname: str, screen_w: int, screen_h: int) -> dict:
    return {"t": MSG_HELLO, "version": PROTOCOL_VERSION, "auth_key": auth_key,
            "hostname": hostname, "screen_w": screen_w, "screen_h": screen_h,
            "capabilities": []}


def build_welcome(*, accepted: bool, reason: str = "", capabilities=None) -> dict:
    return {"t": MSG_WELCOME, "version": PROTOCOL_VERSION, "accepted": accepted,
            "reason": reason, "server_capabilities": capabilities or []}


def build_key_down(*, vk: int, scancode: int, char, modifiers: dict,
                   event_id: int, ts: float) -> dict:
    return {"t": MSG_KEY_DOWN, "vk": vk, "scancode": scancode, "char": char,
            "modifiers_snapshot": modifiers, "event_id": event_id, "ts": ts}


def build_key_up(*, vk: int, scancode: int, event_id: int, ts: float) -> dict:
    return {"t": MSG_KEY_UP, "vk": vk, "scancode": scancode,
            "event_id": event_id, "ts": ts}


def build_mouse_move(*, x_norm: float, y_norm: float, event_id: int, ts: float) -> dict:
    return {"t": MSG_MOUSE_MOVE, "x_norm": x_norm, "y_norm": y_norm,
            "event_id": event_id, "ts": ts}


def build_mouse_button(*, button: str, pressed: bool, event_id: int, ts: float) -> dict:
    return {"t": MSG_MOUSE_BUTTON, "button": button, "pressed": pressed,
            "event_id": event_id, "ts": ts}


def build_mouse_scroll(*, dx: int, dy: int, event_id: int, ts: float) -> dict:
    return {"t": MSG_MOUSE_SCROLL, "dx": dx, "dy": dy,
            "event_id": event_id, "ts": ts}


def build_enter_screen(*, entry_x_norm: float, entry_y_norm: float,
                        modifiers: dict, lock_state: dict) -> dict:
    return {"t": MSG_ENTER_SCREEN, "entry_x_norm": entry_x_norm,
            "entry_y_norm": entry_y_norm, "modifiers_snapshot": modifiers,
            "lock_state": lock_state}


def build_leave_screen(*, release_all: bool) -> dict:
    return {"t": MSG_LEAVE_SCREEN, "release_all": release_all}


def build_ping(*, seq: int, ts: float) -> dict:
    return {"t": MSG_PING, "seq": seq, "sender_monotonic_ts": ts}


def build_pong(*, seq: int, ts: float) -> dict:
    return {"t": MSG_PONG, "seq": seq, "sender_monotonic_ts": ts}


def build_resync(*, held_keys: list, held_buttons: list,
                  modifiers: dict, lock_state: dict) -> dict:
    return {"t": MSG_RESYNC, "held_keys": held_keys, "held_buttons": held_buttons,
            "modifiers": modifiers, "lock_state": lock_state}


def build_kill(*, reason: str) -> dict:
    return {"t": MSG_KILL, "reason": reason}


def build_clipboard(*, mime: str, payload: bytes, seq: int, total_chunks: int) -> dict:
    return {"t": MSG_CLIPBOARD, "mime": mime, "payload": payload,
            "seq": seq, "total_chunks": total_chunks}
