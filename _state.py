# _state.py
# Shared session state container. INLINED into server.py and client.py — never imported at runtime.
from __future__ import annotations

import dataclasses
import threading
import queue
import time

OUTBOUND_MAXSIZE  = 500
INBOUND_MAXSIZE   = 500
CLIPBOARD_MAXSIZE = 8

_MOUSE_MOVE_TYPES = {"MOUSE_MOVE"}


@dataclasses.dataclass
class SessionState:
    # Queues
    outbound:    queue.Queue = dataclasses.field(
        default_factory=lambda: queue.Queue(maxsize=OUTBOUND_MAXSIZE))
    inbound:     queue.Queue = dataclasses.field(
        default_factory=lambda: queue.Queue(maxsize=INBOUND_MAXSIZE))
    clipboard_q: queue.Queue = dataclasses.field(
        default_factory=lambda: queue.Queue(maxsize=CLIPBOARD_MAXSIZE))

    # Synchronisation
    lock:        threading.Lock  = dataclasses.field(default_factory=threading.Lock)
    stop_event:  threading.Event = dataclasses.field(default_factory=threading.Event)

    # Health timestamps (monotonic)
    remote_healthy:       bool  = False
    last_pong_received:   float = dataclasses.field(default_factory=time.monotonic)
    last_listener_event:  float = dataclasses.field(default_factory=time.monotonic)
    sender_last_progress: float = dataclasses.field(default_factory=time.monotonic)

    # Input tracking
    held_keys:    set = dataclasses.field(default_factory=set)
    held_buttons: set = dataclasses.field(default_factory=set)

    # Session
    forwarding:         bool  = False
    suppression_active: bool  = False
    local_cursor_pos:   tuple = (0, 0)
    peer_screen_w:      int   = 1920
    peer_screen_h:      int   = 1080
    peer_socket:        object = None   # live socket | None

    # Auth rate limiting
    auth_failures: dict = dataclasses.field(default_factory=dict)  # ip -> [timestamp, ...]

    # Clipboard loop prevention
    last_clipboard_hash: bytes = b""

    # Internal counter (thread-safe via lock)
    _event_id: int = 0

    def next_event_id(self) -> int:
        with self.lock:
            self._event_id += 1
            return self._event_id

    def outbound_put(self, msg: dict) -> None:
        """Put msg into outbound queue. If full, drop oldest MOUSE_MOVE to make room.
        KEY_DOWN, KEY_UP, MOUSE_BUTTON are never dropped."""
        try:
            self.outbound.put_nowait(msg)
        except queue.Full:
            if msg.get("t") in _MOUSE_MOVE_TYPES:
                return  # drop this mouse move silently
            # Make room by evicting the oldest mouse move
            try:
                temp = []
                while not self.outbound.empty():
                    try:
                        item = self.outbound.get_nowait()
                        temp.append(item)
                    except queue.Empty:
                        break
                # Remove first mouse move found
                evicted = False
                kept = []
                for item in temp:
                    if not evicted and item.get("t") in _MOUSE_MOVE_TYPES:
                        evicted = True
                    else:
                        kept.append(item)
                for item in kept:
                    try:
                        self.outbound.put_nowait(item)
                    except queue.Full:
                        pass
                if evicted:
                    try:
                        self.outbound.put_nowait(msg)
                    except queue.Full:
                        pass
            except Exception:
                pass  # never crash in callback path
