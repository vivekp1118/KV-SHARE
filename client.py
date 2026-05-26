from __future__ import annotations

# ---------------------------------------------------------------------------
# Standard library imports
# ---------------------------------------------------------------------------
import sys
import os
import platform
import argparse
import signal
import atexit
import socket
import struct
import threading
import queue
import time
import logging
import logging.handlers
import hashlib
import hmac
import secrets
import dataclasses
import enum
import random
import getpass

# ---------------------------------------------------------------------------
# tomllib / tomli
# ---------------------------------------------------------------------------
try:
    import tomllib
except ImportError:
    try:
        import tomli as tomllib  # type: ignore
    except ImportError:
        tomllib = None  # type: ignore

# ---------------------------------------------------------------------------
# Third-party imports
# ---------------------------------------------------------------------------
import msgpack
import pyperclip
from pynput import keyboard as K
from pynput import mouse as M

# ---------------------------------------------------------------------------
# Platform guards
# ---------------------------------------------------------------------------
if platform.system() == "Linux":
    _wl = os.environ.get("WAYLAND_DISPLAY")
    if _wl:
        logging.warning("Wayland detected — pynput may require XWayland or libei backend.")

if platform.system() == "Windows":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

if platform.system() == "Darwin":
    # Client only needs Accessibility (for K.Controller + M.Controller injection).
    # It does NOT need Input Monitoring — no keyboard/mouse listener is created.
    try:
        from pynput import keyboard as _K
        _probe = _K.Controller()
        _probe.press(_K.Key.shift); _probe.release(_K.Key.shift)
        del _probe
    except Exception as _e:
        if "accessibility" in str(_e).lower() or "axisui" in str(_e).lower() or "1719" in str(_e):
            print("\n[macOS] Accessibility permission required.", file=sys.stderr)
            print("  System Settings → Privacy & Security → Accessibility", file=sys.stderr)
            print("  Add & enable: your terminal app (Terminal / iTerm2 / etc.)\n", file=sys.stderr)
            sys.exit(1)

# ---------------------------------------------------------------------------
# §1  CONFIG
# ---------------------------------------------------------------------------

def _parse_args():
    p = argparse.ArgumentParser(description="KVM Client")
    p.add_argument("--server", default=None, help="HOST:PORT (combined, for backward compat)")
    p.add_argument("--host",   default=None, help="Server hostname or IP")
    p.add_argument("--port",   default=None, type=int, help="Server port")
    p.add_argument("--key",    default=None, help="Auth token")
    p.add_argument("--edge",   default=None, choices=["left", "right", "top", "bottom"],
                   help="Return edge (default: left)")
    p.add_argument("--no-clipboard", action="store_true")
    p.add_argument("--kill-hotkey",  default="ctrl+alt+k")
    p.add_argument("--panic-hotkey", default="ctrl+alt+p")
    p.add_argument("--config",       default="pynput-share.toml")
    p.add_argument("--log-level",    default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    p.add_argument("--debug-keys",   action="store_true")
    return p.parse_args()


def _load_toml(path):
    if not os.path.exists(path) or tomllib is None:
        return {}
    with open(path, "rb") as f:
        return tomllib.load(f)


def _merge_config(args, toml):
    net  = toml.get("network", {})
    feat = toml.get("features", {})
    hot  = toml.get("hotkeys", {})
    lg   = toml.get("logging", {})
    scr  = toml.get("screen",  {})

    # Build server string: explicit --host/--port beat --server beat TOML
    if args.host:
        port = args.port or net.get("port", DEFAULT_PORT)
        server_arg = f"{args.host}:{port}"
    elif args.server:
        server_arg = args.server
    else:
        server_arg = net.get("server", "")

    return {
        "server":       server_arg,
        "edge":         args.edge or scr.get("client_edge", "left"),
        "clipboard":    feat.get("clipboard", not args.no_clipboard),
        "kill_hotkey":  hot.get("kill",  args.kill_hotkey),
        "panic_hotkey": hot.get("panic", args.panic_hotkey),
        "log_level":    lg.get("level",  args.log_level),
        "log_file":     lg.get("file",   ""),
        "debug_keys":   args.debug_keys,
        "auth_key":     args.key or net.get("key"),
    }

# ---------------------------------------------------------------------------
# §2  PROTOCOL
# ---------------------------------------------------------------------------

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

PROTOCOL_VERSION = 1
DEFAULT_PORT     = 24800


def encode_frame(msg):
    payload = msgpack.packb(msg, use_bin_type=True)
    return struct.pack(">I", len(payload)) + payload


def decode_frame(data):
    return msgpack.unpackb(data, raw=False)


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("EOF reading from socket")
        buf += chunk
    return buf


def recv_frame(sock):
    header = _recv_exact(sock, 4)
    length = struct.unpack(">I", header)[0]
    if length > 8 * 1024 * 1024:
        raise ValueError(f"Frame too large: {length}")
    return decode_frame(_recv_exact(sock, length))


def build_hello(*, auth_key, hostname, screen_w, screen_h):
    return {"t": MSG_HELLO, "version": PROTOCOL_VERSION, "auth_key": auth_key,
            "hostname": hostname, "screen_w": screen_w, "screen_h": screen_h, "capabilities": []}


def build_welcome(*, accepted, reason="", capabilities=None):
    return {"t": MSG_WELCOME, "version": PROTOCOL_VERSION, "accepted": accepted,
            "reason": reason, "server_capabilities": capabilities or []}


def build_key_down(*, vk, scancode, char, modifiers, event_id, ts):
    return {"t": MSG_KEY_DOWN, "vk": vk, "scancode": scancode, "char": char,
            "modifiers_snapshot": modifiers, "event_id": event_id, "ts": ts}


def build_key_up(*, vk, scancode, event_id, ts):
    return {"t": MSG_KEY_UP, "vk": vk, "scancode": scancode, "event_id": event_id, "ts": ts}


def build_mouse_move(*, x_norm, y_norm, event_id, ts):
    return {"t": MSG_MOUSE_MOVE, "x_norm": x_norm, "y_norm": y_norm,
            "event_id": event_id, "ts": ts}


def build_mouse_button(*, button, pressed, event_id, ts):
    return {"t": MSG_MOUSE_BUTTON, "button": button, "pressed": pressed,
            "event_id": event_id, "ts": ts}


def build_mouse_scroll(*, dx, dy, event_id, ts):
    return {"t": MSG_MOUSE_SCROLL, "dx": dx, "dy": dy, "event_id": event_id, "ts": ts}


def build_enter_screen(*, entry_x_norm, entry_y_norm, modifiers, lock_state):
    return {"t": MSG_ENTER_SCREEN, "entry_x_norm": entry_x_norm, "entry_y_norm": entry_y_norm,
            "modifiers_snapshot": modifiers, "lock_state": lock_state}


def build_leave_screen(*, release_all):
    return {"t": MSG_LEAVE_SCREEN, "release_all": release_all}


def build_ping(*, seq, ts):
    return {"t": MSG_PING, "seq": seq, "sender_monotonic_ts": ts}


def build_pong(*, seq, ts):
    return {"t": MSG_PONG, "seq": seq, "sender_monotonic_ts": ts}


def build_resync(*, held_keys, held_buttons, modifiers, lock_state):
    return {"t": MSG_RESYNC, "held_keys": held_keys, "held_buttons": held_buttons,
            "modifiers": modifiers, "lock_state": lock_state}


def build_kill(*, reason):
    return {"t": MSG_KILL, "reason": reason}


def build_clipboard(*, mime, payload, seq, total_chunks):
    return {"t": MSG_CLIPBOARD, "mime": mime, "payload": payload,
            "seq": seq, "total_chunks": total_chunks}

# ---------------------------------------------------------------------------
# §3  SESSION STATE
# ---------------------------------------------------------------------------

OUTBOUND_MAXSIZE  = 500
INBOUND_MAXSIZE   = 500
CLIPBOARD_MAXSIZE = 8
_MOUSE_MOVE_TYPES = {"MOUSE_MOVE"}


@dataclasses.dataclass
class SessionState:
    outbound:    queue.Queue = dataclasses.field(default_factory=lambda: queue.Queue(maxsize=OUTBOUND_MAXSIZE))
    inbound:     queue.Queue = dataclasses.field(default_factory=lambda: queue.Queue(maxsize=INBOUND_MAXSIZE))
    clipboard_q: queue.Queue = dataclasses.field(default_factory=lambda: queue.Queue(maxsize=CLIPBOARD_MAXSIZE))
    lock:        threading.Lock  = dataclasses.field(default_factory=threading.Lock)
    stop_event:  threading.Event = dataclasses.field(default_factory=threading.Event)
    remote_healthy:       bool  = False
    last_pong_received:   float = dataclasses.field(default_factory=time.monotonic)
    last_listener_event:  float = dataclasses.field(default_factory=time.monotonic)
    sender_last_progress: float = dataclasses.field(default_factory=time.monotonic)
    held_keys:    set = dataclasses.field(default_factory=set)
    held_buttons: set = dataclasses.field(default_factory=set)
    forwarding:         bool  = False
    suppression_active: bool  = False
    local_cursor_pos:   tuple = (0, 0)
    peer_screen_w:      int   = 1920
    peer_screen_h:      int   = 1080
    peer_socket:        object = None
    last_clipboard_hash: bytes = b""
    _event_id: int = 0

    def next_event_id(self):
        with self.lock:
            self._event_id += 1
            return self._event_id

    def outbound_put(self, msg):
        try:
            self.outbound.put_nowait(msg)
        except queue.Full:
            if msg.get("t") in _MOUSE_MOVE_TYPES:
                return
            try:
                temp = []
                while not self.outbound.empty():
                    try:
                        temp.append(self.outbound.get_nowait())
                    except queue.Empty:
                        break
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
                pass

# ---------------------------------------------------------------------------
# §4  WATCHDOG
# ---------------------------------------------------------------------------

PONG_TIMEOUT      = 1.0
SENDER_TIMEOUT    = 0.5
LISTENER_TIMEOUT  = 2.0
WATCHDOG_INTERVAL = 0.1


class HealthAction(enum.Flag):
    NONE               = 0
    DISCONNECT         = enum.auto()
    RELEASE_ALL        = enum.auto()
    CLEAR_SUPPRESSION  = enum.auto()
    RESTART_LISTENER   = enum.auto()


def check_health(state):
    actions = HealthAction.NONE
    now = time.monotonic()
    with state.lock:
        healthy       = state.remote_healthy
        peer          = state.peer_socket
        last_pong     = state.last_pong_received
        last_listener = state.last_listener_event
        last_sender   = state.sender_last_progress
        q_full        = state.outbound.full()
        suppression   = state.suppression_active
        has_held      = bool(state.held_keys or state.held_buttons)
    if peer is not None and healthy:
        if now - last_pong   > PONG_TIMEOUT:  actions |= HealthAction.DISCONNECT
        if now - last_sender > SENDER_TIMEOUT: actions |= HealthAction.DISCONNECT
        if q_full:                             actions |= HealthAction.DISCONNECT
    if peer is not None and healthy and now - last_listener > LISTENER_TIMEOUT:
        actions |= HealthAction.RESTART_LISTENER
    if suppression and not healthy:
        actions |= HealthAction.CLEAR_SUPPRESSION
    if has_held and peer is None:
        actions |= HealthAction.RELEASE_ALL
    return actions

# ---------------------------------------------------------------------------
# §5  EDGE DETECTION
# ---------------------------------------------------------------------------

class Edge(enum.Enum):
    LEFT   = "left"
    RIGHT  = "right"
    TOP    = "top"
    BOTTOM = "bottom"
    NONE   = "none"


DWELL_MS       = 150
PUSH_PX        = 50
PUSH_WINDOW_MS = 50


class EdgeDetector:
    def __init__(self, edge, screen_w, screen_h):
        self.edge      = edge
        self.screen_w  = screen_w
        self.screen_h  = screen_h
        self._at_edge_since = None
        self._push_accum    = 0.0
        self._push_since    = 0.0
        self._fired         = False

    def _on_edge(self, x, y):
        if self.edge == Edge.RIGHT:  return x >= self.screen_w - 1
        if self.edge == Edge.LEFT:   return x <= 0
        if self.edge == Edge.TOP:    return y <= 0
        if self.edge == Edge.BOTTOM: return y >= self.screen_h - 1
        return False

    def update(self, x, y, dx=0.0, dt=0.0):
        now = time.monotonic()
        if not self._on_edge(x, y):
            self._at_edge_since = None
            self._push_accum    = 0.0
            return
        if self._at_edge_since is None:
            self._at_edge_since = now
        if dx and dt:
            if now - self._push_since > PUSH_WINDOW_MS / 1000:
                self._push_accum = 0.0
                self._push_since = now
            self._push_accum += abs(dx)

    def should_transition(self):
        if self._fired or self.edge == Edge.NONE:
            return False
        now = time.monotonic()
        if self._at_edge_since and (now - self._at_edge_since) * 1000 >= DWELL_MS:
            self._fired = True
            return True
        if self._push_accum >= PUSH_PX:
            self._fired = True
            return True
        return False

    def reset(self):
        self._at_edge_since = None
        self._push_accum    = 0.0
        self._fired         = False

    def entry_coords(self, x, y):
        y_norm = y / self.screen_h if self.screen_h else 0.5
        if self.edge == Edge.RIGHT:  return (0.0, y_norm)
        if self.edge == Edge.LEFT:   return (1.0, y_norm)
        x_norm = x / self.screen_w if self.screen_w else 0.5
        if self.edge == Edge.TOP:    return (x_norm, 1.0)
        if self.edge == Edge.BOTTOM: return (x_norm, 0.0)
        return (0.5, 0.5)

# ---------------------------------------------------------------------------
# §6  CLIPBOARD HELPERS
# ---------------------------------------------------------------------------

MAX_CLIPBOARD_BYTES = 4 * 1024 * 1024
CHUNK_SIZE          = 64 * 1024


def clipboard_hash(text):
    return hashlib.sha256(text.encode("utf-8", errors="replace")).digest()


def chunk_payload(data):
    return [data[i:i + CHUNK_SIZE] for i in range(0, max(1, len(data)), CHUNK_SIZE)]


def should_sync(text, last_hash):
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) > MAX_CLIPBOARD_BYTES:
        return False
    return clipboard_hash(text) != last_hash


def mark_applied(text):
    return clipboard_hash(text)

# ---------------------------------------------------------------------------
# §6b  INJECTION FEEDBACK-LOOP FILTER
# ---------------------------------------------------------------------------
# Injected events re-enter the pynput listener on the same machine.
# We tag each injection with (vk, ts_ms) and filter in the listener.

_FEEDBACK_WINDOW_MS = 50
_recently_injected: dict = {}
_fi_lock = threading.Lock()


def mark_injected(vk: int) -> None:
    ts_ms = int(time.monotonic() * 1000)
    with _fi_lock:
        _recently_injected[(vk, ts_ms)] = time.monotonic()
        _prune_injected()


def is_injected(vk: int) -> bool:
    now_ms = int(time.monotonic() * 1000)
    with _fi_lock:
        _prune_injected()
        for offset in range(-_FEEDBACK_WINDOW_MS, _FEEDBACK_WINDOW_MS + 1):
            if (vk, now_ms + offset) in _recently_injected:
                return True
    return False


def _prune_injected() -> None:
    cutoff = time.monotonic() - (_FEEDBACK_WINDOW_MS / 1000)
    expired = [k for k, v in _recently_injected.items() if v < cutoff]
    for k in expired:
        del _recently_injected[k]


# ---------------------------------------------------------------------------
# §6c  MODIFIER RECONCILIATION
# ---------------------------------------------------------------------------

def build_modifier_snapshot(k_ctrl) -> dict:
    try:
        pressed = set()
        if hasattr(k_ctrl, '_modifiers'):
            pressed = {str(k) for k in k_ctrl._modifiers}
        return {"pressed": list(pressed)}
    except Exception:
        return {"pressed": []}


def reconcile_modifiers(snapshot: dict, k_ctrl) -> None:
    try:
        desired = set(snapshot.get("pressed", []))
        current = set()
        if hasattr(k_ctrl, '_modifiers'):
            current = {str(k) for k in k_ctrl._modifiers}
        to_press   = desired - current
        to_release = current - desired
        for name in to_release:
            try:
                k_ctrl.release(getattr(K.Key, name.replace("Key.", ""), None) or name)
            except Exception:
                pass
        for name in to_press:
            try:
                k_ctrl.press(getattr(K.Key, name.replace("Key.", ""), None) or name)
            except Exception:
                pass
    except Exception:
        pass

# ---------------------------------------------------------------------------
# §7  PLATFORM HELPERS
# ---------------------------------------------------------------------------

_screen_size_cache: tuple = (0, 0)

def _get_screen_size() -> tuple:
    """Return cached screen size. Cache must be primed on the main thread before any threads start."""
    if _screen_size_cache[0]:
        return _screen_size_cache
    return _detect_screen_size()

def _detect_screen_size() -> tuple:
    if platform.system() == "Windows":
        try:
            import ctypes
            u = ctypes.windll.user32
            return u.GetSystemMetrics(0), u.GetSystemMetrics(1)
        except Exception:
            pass
    if platform.system() == "Darwin":
        try:
            from AppKit import NSScreen  # type: ignore
            frame = NSScreen.mainScreen().frame()
            return int(frame.size.width), int(frame.size.height)
        except Exception:
            pass
        try:
            import subprocess, re
            out = subprocess.check_output(
                ["system_profiler", "SPDisplaysDataType"], text=True, timeout=3)
            m = re.search(r"Resolution:\s*(\d+)\s*x\s*(\d+)", out)
            if m:
                return int(m.group(1)), int(m.group(2))
        except Exception:
            pass
    try:
        import tkinter as tk
        r = tk.Tk(); r.withdraw()
        w, h = r.winfo_screenwidth(), r.winfo_screenheight()
        r.destroy(); return w, h
    except Exception:
        pass
    return 1920, 1080

def _prime_screen_size_cache() -> tuple:
    """Call once from main() on the main thread before any threads start."""
    global _screen_size_cache
    _screen_size_cache = _detect_screen_size()
    return _screen_size_cache


def _get_lock_state():
    return {}

# ---------------------------------------------------------------------------
# §8  MODULE-LEVEL CONTROLLER REFS
# ---------------------------------------------------------------------------

_k_ctrl_ref: list = [None]
_m_ctrl_ref: list = [None]
_cfg_ref:    list = [{}]

# ---------------------------------------------------------------------------
# §9  DISCONNECT / RELEASE
# ---------------------------------------------------------------------------

def _release_all(state, k_ctrl, m_ctrl):
    for key in list(state.held_keys):
        try:
            k_ctrl.release(key)
        except Exception:
            pass
    state.held_keys.clear()
    for btn in list(state.held_buttons):
        try:
            m_ctrl.release(btn)
        except Exception:
            pass
    state.held_buttons.clear()


def _trigger_disconnect(state):
    log = logging.getLogger("client.disconnect")
    with state.lock:
        if not state.remote_healthy and state.peer_socket is None:
            return
        state.remote_healthy     = False
        state.forwarding         = False
        state.suppression_active = False
        sock              = state.peer_socket
        state.peer_socket = None
    k_ctrl = _k_ctrl_ref[0]
    m_ctrl = _m_ctrl_ref[0]
    if k_ctrl and m_ctrl:
        _release_all(state, k_ctrl, m_ctrl)
    if sock:
        try:
            sock.close()
        except Exception:
            pass
    log.info("Disconnected — local control restored")

# ---------------------------------------------------------------------------
# §10  KILL SWITCH / PANIC
# ---------------------------------------------------------------------------

def _parse_hotkey(combo):
    parts  = combo.lower().split("+")
    result = set()
    for p in parts:
        try:
            result.add(K.Key[p])
        except KeyError:
            result.add(K.KeyCode.from_char(p))
    return frozenset(result)


def _start_kill_switch(cfg, kill_fn, panic_fn):
    if platform.system() == "Darwin":
        # The client never creates a K.Listener on macOS — it only injects, never captures.
        # A K.Listener solely for the kill switch would trigger an Input Monitoring permission
        # prompt that is otherwise unnecessary.  Ctrl+C (SIGINT) cleanly exits the process.
        return None
    kill_combo  = _parse_hotkey(cfg["kill_hotkey"])
    panic_combo = _parse_hotkey(cfg["panic_hotkey"])
    current = set()

    def on_press(key):
        current.add(key)
        if frozenset(current) == kill_combo:
            kill_fn()
        elif frozenset(current) == panic_combo:
            panic_fn()

    def on_release(key):
        current.discard(key)

    lst = K.Listener(on_press=on_press, on_release=on_release)
    lst.daemon = True
    lst.start()
    return lst


def _soft_kill(state, k_ctrl, m_ctrl):
    logging.getLogger("client").info("Kill switch — shutting down")
    with state.lock:
        sock = state.peer_socket
    if sock:
        try:
            sock.settimeout(0.1)
            sock.sendall(encode_frame(build_kill(reason="user")))
        except Exception:
            pass
    state.stop_event.set()
    _release_all(state, k_ctrl, m_ctrl)
    time.sleep(0.1)
    sys.exit(0)


def _panic(state, k_ctrl, m_ctrl):
    logging.getLogger("client").info("Panic — releasing held keys")
    _release_all(state, k_ctrl, m_ctrl)
    with state.lock:
        state.remote_healthy = False

    def _restore():
        time.sleep(1.0)
        with state.lock:
            if state.peer_socket is not None:
                state.remote_healthy = True

    threading.Thread(target=_restore, daemon=True).start()

# ---------------------------------------------------------------------------
# §11  RECEIVER THREAD
# ---------------------------------------------------------------------------

def _receiver_thread(state):
    log = logging.getLogger("client.receiver")
    while not state.stop_event.is_set():
        with state.lock:
            sock = state.peer_socket
        if sock is None:
            time.sleep(0.05)
            continue
        try:
            sock.settimeout(1.0)
            msg = recv_frame(sock)
            try:
                state.inbound.put_nowait(msg)
            except queue.Full:
                log.error("Inbound queue full — disconnecting")
                _trigger_disconnect(state)
        except socket.timeout:
            continue
        except ConnectionError as e:
            log.info("Server disconnected: %s", e)
            _trigger_disconnect(state)
        except Exception as e:
            log.warning("Receiver error: %s", e)
            _trigger_disconnect(state)

# ---------------------------------------------------------------------------
# §12  INJECTOR THREAD
# ---------------------------------------------------------------------------

def _injector_thread(state, k_ctrl, m_ctrl, cfg):
    log = logging.getLogger("client.injector")
    while not state.stop_event.is_set():
        try:
            msg = state.inbound.get(timeout=0.1)
        except queue.Empty:
            continue
        try:
            _inject(msg, state, k_ctrl, m_ctrl, cfg)
        except Exception as e:
            log.error("Injector error on %s: %s", msg.get("t"), e)


def _inject(msg, state, k_ctrl, m_ctrl, cfg):
    t   = msg.get("t")
    log = logging.getLogger("client.inject")

    if t == MSG_KEY_DOWN:
        vk   = msg.get("vk", 0)
        char = msg.get("char")
        try:
            key = K.KeyCode.from_char(char) if (char and len(char) == 1) else K.KeyCode.from_vk(vk)
            mark_injected(vk)
            k_ctrl.press(key)
            state.held_keys.add(vk)
        except Exception as e:
            log.debug("KEY_DOWN vk=%s error: %s", vk, e)

    elif t == MSG_KEY_UP:
        vk = msg.get("vk", 0)
        try:
            key = K.KeyCode.from_vk(vk)
            mark_injected(vk)
            k_ctrl.release(key)
            state.held_keys.discard(vk)
        except Exception as e:
            log.debug("KEY_UP vk=%s error: %s", vk, e)

    elif t == MSG_MOUSE_MOVE:
        sw, sh = _get_screen_size()
        x = int(msg.get("x_norm", 0.5) * sw)
        y = int(msg.get("y_norm", 0.5) * sh)
        try:
            m_ctrl.position = (x, y)
        except Exception as e:
            log.debug("MOUSE_MOVE error: %s", e)

    elif t == MSG_MOUSE_BUTTON:
        btn_name = msg.get("button", "left")
        pressed  = msg.get("pressed", False)
        try:
            btn = getattr(M.Button, btn_name, M.Button.left)
            if pressed:
                m_ctrl.press(btn)
                state.held_buttons.add(btn_name)
            else:
                m_ctrl.release(btn)
                state.held_buttons.discard(btn_name)
        except Exception as e:
            log.debug("MOUSE_BUTTON error: %s", e)

    elif t == MSG_MOUSE_SCROLL:
        try:
            m_ctrl.scroll(msg.get("dx", 0), msg.get("dy", 0))
        except Exception as e:
            log.debug("MOUSE_SCROLL error: %s", e)

    elif t == MSG_ENTER_SCREEN:
        sw, sh = _get_screen_size()
        try:
            m_ctrl.position = (int(msg.get("entry_x_norm", 0.0) * sw),
                               int(msg.get("entry_y_norm", 0.5) * sh))
        except Exception:
            pass
        snap = msg.get("modifiers_snapshot", {})
        if snap:
            reconcile_modifiers(snap, k_ctrl)
        state.forwarding = True
        log.info("ENTER_SCREEN — client active")

    elif t == MSG_LEAVE_SCREEN:
        if msg.get("release_all"):
            _release_all(state, k_ctrl, m_ctrl)
        state.forwarding = False
        log.info("LEAVE_SCREEN — server resumed")

    elif t == MSG_RESYNC:
        for vk in msg.get("held_keys", []):
            state.held_keys.add(vk)

    elif t == MSG_PING:
        state.outbound_put(build_pong(seq=msg["seq"], ts=msg["sender_monotonic_ts"]))

    elif t == MSG_PONG:
        state.last_pong_received = time.monotonic()
        with state.lock:
            state.remote_healthy = True

    elif t == MSG_CLIPBOARD:
        _handle_received_clipboard(state, msg)

    elif t == MSG_KILL:
        log.info("KILL from server: %s", msg.get("reason"))
        _trigger_disconnect(state)

# ---------------------------------------------------------------------------
# §13  SENDER THREAD
# ---------------------------------------------------------------------------

def _sender_thread(state):
    log = logging.getLogger("client.sender")
    while not state.stop_event.is_set():
        try:
            msg = state.outbound.get(timeout=0.1)
        except queue.Empty:
            continue
        with state.lock:
            sock = state.peer_socket
        if sock is None:
            continue
        try:
            sock.settimeout(0.2)
            sock.sendall(encode_frame(msg))
            state.sender_last_progress = time.monotonic()
        except Exception as e:
            log.warning("Send error: %s", e)
            _trigger_disconnect(state)

# ---------------------------------------------------------------------------
# §14  HEARTBEAT THREAD
# ---------------------------------------------------------------------------

PING_INTERVAL = 0.5


def _heartbeat_thread(state):
    seq = 0
    while not state.stop_event.is_set():
        with state.lock:
            sock = state.peer_socket
        if sock is not None:
            state.outbound_put(build_ping(seq=seq, ts=time.monotonic()))
            seq += 1
        state.stop_event.wait(PING_INTERVAL)

# ---------------------------------------------------------------------------
# §15  EDGE WATCHER THREAD (return edge — left by default)
# ---------------------------------------------------------------------------

def _edge_watcher_thread(state, m_ctrl, return_edge: str = "left"):
    log = logging.getLogger("client.edge")
    sw, sh   = _get_screen_size()
    edge     = Edge[return_edge.upper()]
    detector = EdgeDetector(edge=edge, screen_w=sw, screen_h=sh)
    while not state.stop_event.is_set():
        if not state.forwarding:
            state.stop_event.wait(0.01)
            continue
        try:
            x, y = m_ctrl.position
        except Exception:
            state.stop_event.wait(0.05)
            continue
        detector.update(x, y)
        if detector.should_transition():
            detector.reset()
            log.info("Return edge hit — sending LEAVE_SCREEN")
            state.forwarding = False
            state.outbound_put(build_leave_screen(release_all=False))
        state.stop_event.wait(0.005)

# ---------------------------------------------------------------------------
# §16  RECONNECT LOOP
# ---------------------------------------------------------------------------

BACKOFF_STEPS = [1, 2, 4, 8, 16, 30]
AUTH_TIMEOUT  = 5.0


def _reconnect_loop(state, cfg, k_ctrl, m_ctrl):
    log    = logging.getLogger("client.reconnect")
    server = cfg.get("server") or ""
    if not server:
        server = input("Server HOST:PORT: ").strip()

    if ":" in server:
        host, port_str = server.rsplit(":", 1)
        port = int(port_str)
    else:
        host = server
        port = DEFAULT_PORT

    auth_key = cfg.get("auth_key") or getpass.getpass("Session key: ")
    hostname = socket.gethostname()
    sw, sh   = _get_screen_size()

    backoff_idx    = 0
    PROBATION_SECS = 2.0

    while not state.stop_event.is_set():
        delay = BACKOFF_STEPS[min(backoff_idx, len(BACKOFF_STEPS) - 1)]
        delay *= (1 + random.uniform(-0.2, 0.2))
        log.info("Connecting in %.1f s...", delay)
        state.stop_event.wait(delay)
        if state.stop_event.is_set():
            break

        try:
            sock = socket.create_connection((host, port), timeout=5.0)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET,  socket.SO_KEEPALIVE, 1)
            sock.setsockopt(socket.SOL_SOCKET,  socket.SO_LINGER, struct.pack("ii", 1, 0))
        except Exception as e:
            log.warning("Connect failed: %s", e)
            backoff_idx = min(backoff_idx + 1, len(BACKOFF_STEPS) - 1)
            continue

        try:
            sock.settimeout(AUTH_TIMEOUT)
            sock.sendall(encode_frame(build_hello(
                auth_key=auth_key, hostname=hostname, screen_w=sw, screen_h=sh)))
            resp = recv_frame(sock)
        except Exception as e:
            log.warning("HELLO exchange failed: %s", e)
            sock.close()
            backoff_idx = min(backoff_idx + 1, len(BACKOFF_STEPS) - 1)
            continue

        resp_type = resp.get("t")
        if resp_type != MSG_WELCOME or not resp.get("accepted"):
            reason = resp.get("reason", "?")
            log.error("Server rejected (t=%s reason=%s)", resp_type, reason)
            sock.close()
            if reason == "auth":
                log.error("Wrong session key.")
                state.stop_event.wait(5.0)
            elif reason == "busy":
                log.warning("Server is busy (already has a client) — will retry.")
            backoff_idx = min(backoff_idx + 1, len(BACKOFF_STEPS) - 1)
            continue

        log.info("Connected to %s:%d", host, port)
        connect_ts = time.monotonic()
        with state.lock:
            state.peer_socket        = sock
            state.remote_healthy     = True
            state.last_pong_received = time.monotonic()

        while not state.stop_event.is_set():
            with state.lock:
                still_connected = state.peer_socket is not None
            if not still_connected:
                break
            state.stop_event.wait(0.1)

        # Ensure local sock reference is closed on clean stop
        if state.stop_event.is_set():
            try: sock.close()
            except Exception: pass
            break

        if time.monotonic() - connect_ts < PROBATION_SECS:
            backoff_idx = min(backoff_idx + 1, len(BACKOFF_STEPS) - 1)
            log.warning("Disconnected in probationary window — advancing backoff")
        else:
            backoff_idx = 0

# ---------------------------------------------------------------------------
# §17  CLIPBOARD THREAD
# ---------------------------------------------------------------------------

def _clipboard_thread(state, cfg):
    log = logging.getLogger("client.clipboard")
    if not cfg.get("clipboard", True):
        return
    last_text = ""
    while not state.stop_event.is_set():
        state.stop_event.wait(0.5)
        try:
            text = pyperclip.paste()
            if text == last_text:
                continue
            if not should_sync(text, state.last_clipboard_hash):
                last_text = text
                continue
            encoded = text.encode("utf-8", errors="replace")
            chunks  = chunk_payload(encoded)
            for i, chunk in enumerate(chunks):
                state.outbound_put(build_clipboard(mime="text/plain", payload=chunk,
                                                   seq=i, total_chunks=len(chunks)))
            state.last_clipboard_hash = mark_applied(text)
            last_text = text
        except Exception as e:
            log.debug("Clipboard error: %s", e)


def _handle_received_clipboard(state, msg):
    try:
        payload = msg.get("payload", b"")
        text = (payload.decode("utf-8", errors="replace")
                if isinstance(payload, bytes) else str(payload))
        if should_sync(text, state.last_clipboard_hash):
            pyperclip.copy(text)
            state.last_clipboard_hash = mark_applied(text)
    except Exception:
        pass

# ---------------------------------------------------------------------------
# §18  WATCHDOG
# ---------------------------------------------------------------------------

def _start_watchdog(state, k_ctrl, m_ctrl):
    def _disconnect():
        _trigger_disconnect(state)

    def _release():
        _release_all(state, k_ctrl, m_ctrl)

    def _clear_sup():
        with state.lock:
            state.suppression_active = False

    def _noop():
        pass  # client has no listener thread to restart

    t = threading.Thread(
        target=_run_watchdog_loop,
        args=(state, _disconnect, _release, _clear_sup, _noop, state.stop_event),
        daemon=True,
        name="watchdog")
    t.start()
    return t


def _run_watchdog_loop(state, disconnect_fn, release_fn, clear_sup_fn, restart_fn, stop_event):
    while not stop_event.is_set():
        try:
            actions = check_health(state)
            if HealthAction.DISCONNECT        in actions: disconnect_fn()
            if HealthAction.RELEASE_ALL       in actions: release_fn()
            if HealthAction.CLEAR_SUPPRESSION in actions: clear_sup_fn()
        except Exception as e:
            logging.getLogger("client.watchdog").error("Watchdog error: %s", e)
        stop_event.wait(WATCHDOG_INTERVAL)

# ---------------------------------------------------------------------------
# §19  LOGGING
# ---------------------------------------------------------------------------

def _setup_logging(cfg):
    level    = getattr(logging, cfg.get("log_level", "INFO"), logging.INFO)
    handlers = [logging.StreamHandler()]
    log_file = cfg.get("log_file", "")
    if log_file:
        handlers.append(logging.handlers.RotatingFileHandler(
            log_file, maxBytes=10 * 1024 * 1024, backupCount=5))
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
        handlers=handlers)
    if cfg.get("debug_keys"):
        logging.warning("WARNING: key logging enabled. Do not use in production.")

# ---------------------------------------------------------------------------
# §20  MAIN
# ---------------------------------------------------------------------------

def main():
    args = _parse_args()
    toml = _load_toml(args.config)
    cfg  = _merge_config(args, toml)
    _cfg_ref[0] = cfg
    _setup_logging(cfg)
    log = logging.getLogger("client")

    # Prime screen-size cache on the main thread — tkinter/AppKit must not be called from threads
    sw, sh = _prime_screen_size_cache()
    log.info("Screen size: %dx%d", sw, sh)

    state  = SessionState()
    k_ctrl = K.Controller()
    m_ctrl = M.Controller()
    _k_ctrl_ref[0] = k_ctrl
    _m_ctrl_ref[0] = m_ctrl

    atexit.register(lambda: _release_all(state, k_ctrl, m_ctrl))

    def _sig_handler(sig, frame):
        _soft_kill(state, k_ctrl, m_ctrl)

    signal.signal(signal.SIGINT,  _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    _start_kill_switch(cfg,
        kill_fn=lambda:  _soft_kill(state, k_ctrl, m_ctrl),
        panic_fn=lambda: _panic(state, k_ctrl, m_ctrl))

    threading.Thread(target=_receiver_thread,     args=(state,),                     daemon=True, name="receiver").start()
    threading.Thread(target=_injector_thread,     args=(state, k_ctrl, m_ctrl, cfg), daemon=True, name="injector").start()
    threading.Thread(target=_sender_thread,       args=(state,),                     daemon=True, name="sender").start()
    threading.Thread(target=_heartbeat_thread,    args=(state,),                     daemon=True, name="heartbeat").start()
    threading.Thread(target=_edge_watcher_thread, args=(state, m_ctrl, cfg.get("edge", "left")), daemon=True, name="edge").start()
    threading.Thread(target=_clipboard_thread,    args=(state, cfg),                 daemon=True, name="clipboard").start()
    _start_watchdog(state, k_ctrl, m_ctrl)

    sw, sh = _get_screen_size()
    print(f"\nKVM Client  |  screen {sw}x{sh}")
    print(f"Kill: {cfg['kill_hotkey']}  Panic: {cfg['panic_hotkey']}")

    _reconnect_loop(state, cfg, k_ctrl, m_ctrl)


if __name__ == "__main__":
    main()
