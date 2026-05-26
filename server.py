#!/usr/bin/env python3
# server.py — KVM Server
# Usage: python server.py [--bind ADDR] [--port PORT] [--edge right|left|top|bottom|none]
# Install: pip install pynput msgpack pyperclip

from __future__ import annotations

# §1 Standard library imports
import sys, os, platform, argparse, signal, atexit, socket, struct
import threading, queue, time, logging, logging.handlers
import hashlib, hmac, secrets, dataclasses, enum

# §1 Optional stdlib
try:
    import tomllib
except ImportError:
    try:
        import tomli as tomllib
    except ImportError:
        tomllib = None

# §1 Third-party
import msgpack
import pyperclip
from pynput import mouse as M, keyboard as K

# §1 Platform guards
if os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland":
    print("ERROR: Wayland injection not supported.", file=sys.stderr)
    sys.exit(1)

if platform.system() == "Windows":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwarenessContext(-4)
    except Exception:
        pass

if platform.system() == "Darwin":
    # Server needs exactly two macOS permissions — check both at startup with clear guidance.
    # Accessibility  — for mouse/keyboard controller (cursor restore, panic release)
    # Input Monitoring — for K.Listener + M.Listener (input capture)
    _darwin_ok = True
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
            _darwin_ok = False
    if not _darwin_ok:
        sys.exit(1)


# §2 Config: argparse + TOML merge

def _parse_args():
    p = argparse.ArgumentParser(description="KVM Server")
    p.add_argument("--host",  default=None, help="Bind address (default: 0.0.0.0)")
    p.add_argument("--bind",  default=None, help="Alias for --host")
    p.add_argument("--port",  type=int, default=None)
    p.add_argument("--edge",  choices=["left","right","top","bottom","none"], default=None)
    p.add_argument("--no-clipboard",  action="store_true")
    p.add_argument("--kill-hotkey",   default=None)
    p.add_argument("--panic-hotkey",  default=None)
    p.add_argument("--config",        default="pynput-share.toml")
    p.add_argument("--log-level",     default=None, choices=["DEBUG","INFO","WARNING","ERROR"])
    p.add_argument("--debug-keys",    action="store_true")
    p.add_argument("--key",           default=None)
    return p.parse_args()

def _load_toml(path):
    if not os.path.exists(path) or tomllib is None: return {}
    with open(path, "rb") as f: return tomllib.load(f)

def _merge_config(args, toml):
    net = toml.get("network", {}); feat = toml.get("features", {})
    hot = toml.get("hotkeys", {}); scr = toml.get("screen", {}); lg = toml.get("logging", {})
    # CLI args override TOML; TOML overrides built-in defaults
    bind_cli = args.host or args.bind  # --host and --bind are aliases
    return {
        "bind":         bind_cli or net.get("bind", "0.0.0.0"),
        "port":         args.port or net.get("port", DEFAULT_PORT),
        "edge":         args.edge or scr.get("edge", "right"),
        "clipboard":    feat.get("clipboard", not args.no_clipboard),
        "kill_hotkey":  args.kill_hotkey or hot.get("kill",  "ctrl+alt+shift+k"),
        "panic_hotkey": args.panic_hotkey or hot.get("panic", "ctrl+alt+shift+p"),
        "log_level":    args.log_level or lg.get("level", "INFO"),
        "log_file":     lg.get("file", ""),
        "debug_keys":   args.debug_keys,
        "auth_key":     args.key,
    }


# §3 Protocol (inlined)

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
    if length > 8 * 1024 * 1024:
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

def build_key_down(*, vk: int, scancode: int, char, modifiers: dict, event_id: int, ts: float) -> dict:
    return {"t": MSG_KEY_DOWN, "vk": vk, "scancode": scancode, "char": char,
            "modifiers_snapshot": modifiers, "event_id": event_id, "ts": ts}

def build_key_up(*, vk: int, scancode: int, event_id: int, ts: float) -> dict:
    return {"t": MSG_KEY_UP, "vk": vk, "scancode": scancode, "event_id": event_id, "ts": ts}

def build_mouse_move(*, x_norm: float, y_norm: float, event_id: int, ts: float) -> dict:
    return {"t": MSG_MOUSE_MOVE, "x_norm": x_norm, "y_norm": y_norm, "event_id": event_id, "ts": ts}

def build_mouse_button(*, button: str, pressed: bool, event_id: int, ts: float) -> dict:
    return {"t": MSG_MOUSE_BUTTON, "button": button, "pressed": pressed, "event_id": event_id, "ts": ts}

def build_mouse_scroll(*, dx: int, dy: int, event_id: int, ts: float) -> dict:
    return {"t": MSG_MOUSE_SCROLL, "dx": dx, "dy": dy, "event_id": event_id, "ts": ts}

def build_enter_screen(*, entry_x_norm: float, entry_y_norm: float, modifiers: dict, lock_state: dict) -> dict:
    return {"t": MSG_ENTER_SCREEN, "entry_x_norm": entry_x_norm, "entry_y_norm": entry_y_norm,
            "modifiers_snapshot": modifiers, "lock_state": lock_state}

def build_leave_screen(*, release_all: bool) -> dict:
    return {"t": MSG_LEAVE_SCREEN, "release_all": release_all}

def build_ping(*, seq: int, ts: float) -> dict:
    return {"t": MSG_PING, "seq": seq, "sender_monotonic_ts": ts}

def build_pong(*, seq: int, ts: float) -> dict:
    return {"t": MSG_PONG, "seq": seq, "sender_monotonic_ts": ts}

def build_resync(*, held_keys: list, held_buttons: list, modifiers: dict, lock_state: dict) -> dict:
    return {"t": MSG_RESYNC, "held_keys": held_keys, "held_buttons": held_buttons,
            "modifiers": modifiers, "lock_state": lock_state}

def build_kill(*, reason: str) -> dict:
    return {"t": MSG_KILL, "reason": reason}

def build_clipboard(*, mime: str, payload: bytes, seq: int, total_chunks: int) -> dict:
    return {"t": MSG_CLIPBOARD, "mime": mime, "payload": payload, "seq": seq, "total_chunks": total_chunks}


# §4 SessionState (inlined)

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
    auth_failures: dict = dataclasses.field(default_factory=dict)
    last_clipboard_hash: bytes = b""
    _event_id: int = 0
    _active_listeners: tuple = dataclasses.field(default_factory=tuple)

    def next_event_id(self) -> int:
        with self.lock:
            self._event_id += 1
            return self._event_id

    def outbound_put(self, msg: dict) -> None:
        try:
            self.outbound.put_nowait(msg)
        except queue.Full:
            if msg.get("t") in _MOUSE_MOVE_TYPES:
                return
            try:
                temp = []
                while not self.outbound.empty():
                    try:
                        item = self.outbound.get_nowait()
                        temp.append(item)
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


# §5 Auth (inlined)

def generate_token() -> str:
    return secrets.token_urlsafe(16)

def validate_token(expected: str, received: str) -> bool:
    if not expected or not received:
        return False
    return hmac.compare_digest(expected.encode(), received.encode())

class RateLimiter:
    def __init__(self, max_failures: int = 3, window_seconds: int = 60):
        self._max = max_failures
        self._window = window_seconds
        self._failures: dict = {}
        self._lock = threading.Lock()

    def _prune(self, ip: str) -> None:
        cutoff = time.monotonic() - self._window
        self._failures[ip] = [t for t in self._failures.get(ip, []) if t > cutoff]

    def record_failure(self, ip: str) -> bool:
        with self._lock:
            self._prune(ip)
            self._failures.setdefault(ip, []).append(time.monotonic())
        return True

    def is_blocked(self, ip: str) -> bool:
        with self._lock:
            self._prune(ip)
            return len(self._failures.get(ip, [])) >= self._max


# §6 Watchdog (inlined)

_wlog = logging.getLogger("server.watchdog")

PONG_TIMEOUT      = 1.0
SENDER_TIMEOUT    = 0.5
LISTENER_TIMEOUT  = 2.0
WATCHDOG_INTERVAL = 0.1

class HealthAction(enum.Flag):
    NONE              = 0
    DISCONNECT        = enum.auto()
    RELEASE_ALL       = enum.auto()
    CLEAR_SUPPRESSION = enum.auto()
    RESTART_LISTENER  = enum.auto()

def check_health(state) -> "HealthAction":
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
        if now - last_pong > PONG_TIMEOUT:
            actions |= HealthAction.DISCONNECT
        if now - last_sender > SENDER_TIMEOUT:
            actions |= HealthAction.DISCONNECT
        if q_full:
            actions |= HealthAction.DISCONNECT
    if peer is not None and healthy and now - last_listener > LISTENER_TIMEOUT:
        actions |= HealthAction.RESTART_LISTENER
    if suppression and not healthy:
        actions |= HealthAction.CLEAR_SUPPRESSION
    if has_held and peer is None:
        actions |= HealthAction.RELEASE_ALL
    return actions


# §7 Edge Detection (inlined)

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
    def __init__(self, edge, screen_w: int, screen_h: int):
        self.edge = edge; self.screen_w = screen_w; self.screen_h = screen_h
        self._at_edge_since = None; self._push_accum = 0.0
        self._push_since = 0.0; self._fired = False

    def _on_edge(self, x, y):
        if self.edge == Edge.RIGHT:  return x >= self.screen_w - 1
        if self.edge == Edge.LEFT:   return x <= 0
        if self.edge == Edge.TOP:    return y <= 0
        if self.edge == Edge.BOTTOM: return y >= self.screen_h - 1
        return False

    def update(self, x, y, dx=0.0, dt=0.0):
        now = time.monotonic()
        if not self._on_edge(x, y):
            self._at_edge_since = None; self._push_accum = 0.0; return
        if self._at_edge_since is None: self._at_edge_since = now
        if dx and dt:
            if now - self._push_since > PUSH_WINDOW_MS / 1000:
                self._push_accum = 0.0; self._push_since = now
            self._push_accum += abs(dx)

    def should_transition(self):
        if self._fired or self.edge == Edge.NONE: return False
        now = time.monotonic()
        if self._at_edge_since and (now - self._at_edge_since) * 1000 >= DWELL_MS:
            self._fired = True; return True
        if self._push_accum >= PUSH_PX:
            self._fired = True; return True
        return False

    def reset(self):
        self._at_edge_since = None; self._push_accum = 0.0; self._fired = False

    def entry_coords(self, x, y):
        y_norm = y / self.screen_h if self.screen_h else 0.5
        if self.edge == Edge.RIGHT: return (0.0, y_norm)
        if self.edge == Edge.LEFT:  return (1.0, y_norm)
        x_norm = x / self.screen_w if self.screen_w else 0.5
        if self.edge == Edge.TOP:    return (x_norm, 1.0)
        if self.edge == Edge.BOTTOM: return (x_norm, 0.0)
        return (0.5, 0.5)


# §8 Clipboard (inlined)

MAX_CLIPBOARD_BYTES = 4 * 1024 * 1024
CHUNK_SIZE          = 64 * 1024

def clipboard_hash(text: str) -> bytes:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).digest()

def chunk_payload(data: bytes) -> list:
    return [data[i:i + CHUNK_SIZE] for i in range(0, max(1, len(data)), CHUNK_SIZE)]

def should_sync(text: str, last_hash: bytes) -> bool:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) > MAX_CLIPBOARD_BYTES: return False
    return clipboard_hash(text) != last_hash

def mark_applied(text: str) -> bytes:
    return clipboard_hash(text)


# §9 Platform helpers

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
    return {}  # v1 stub


# §10 Disconnect & Release

_k_ctrl_ref: list = [None]
_m_ctrl_ref: list = [None]
_cfg_ref:    list = [{}]
_server_sock_ref: list = [None]
# macOS: kill/panic callbacks stored here so main K.Listener can handle them
_kill_fn_ref:  list = [None]
_panic_fn_ref: list = [None]
_kill_combo_ref:  list = [None]
_panic_combo_ref: list = [None]
_ks_current_keys: set = set()  # tracked in main listener on macOS

def _release_all(state, k_ctrl, m_ctrl):
    for key in list(state.held_keys):
        try: k_ctrl.release(key)
        except Exception: pass
    state.held_keys.clear()
    for btn in list(state.held_buttons):
        try: m_ctrl.release(btn)
        except Exception: pass
    state.held_buttons.clear()

def _trigger_disconnect(state):
    log = logging.getLogger("server.disconnect")
    with state.lock:
        if not state.remote_healthy and state.peer_socket is None: return
        state.remote_healthy = False
        state.forwarding = False
        state.suppression_active = False
        sock = state.peer_socket
        state.peer_socket = None
    k_ctrl = _k_ctrl_ref[0]; m_ctrl = _m_ctrl_ref[0]
    if k_ctrl and m_ctrl: _release_all(state, k_ctrl, m_ctrl)
    if sock:
        try: sock.close()
        except Exception: pass
    log.info("Disconnected — local input restored")


# §11 Kill switch & Panic

def _parse_hotkey(combo: str):
    parts = combo.lower().split("+")
    result = set()
    for p in parts:
        try: result.add(K.Key[p])
        except KeyError: result.add(K.KeyCode.from_char(p))
    return frozenset(result)

def _start_kill_switch(cfg, kill_fn, panic_fn):
    kill_combo  = _parse_hotkey(cfg["kill_hotkey"])
    panic_combo = _parse_hotkey(cfg["panic_hotkey"])
    if platform.system() == "Darwin":
        # On macOS: store refs so the main K.Listener handles hotkeys.
        # This avoids creating a second K.Listener (which triggers a second
        # Input Monitoring permission prompt).
        _kill_combo_ref[0]  = kill_combo
        _panic_combo_ref[0] = panic_combo
        _kill_fn_ref[0]     = kill_fn
        _panic_fn_ref[0]    = panic_fn
        return None
    # Windows / Linux: separate listener is safer (survives main listener crash)
    current = set()
    def on_press(key):
        current.add(key)
        if frozenset(current) == kill_combo: kill_fn()
        elif frozenset(current) == panic_combo: panic_fn()
    def on_release(key): current.discard(key)
    lst = K.Listener(on_press=on_press, on_release=on_release)
    lst.daemon = True; lst.start(); return lst

def _soft_kill(state, k_ctrl, m_ctrl):
    log = logging.getLogger("server")
    log.info("Kill switch — shutting down")
    with state.lock: sock = state.peer_socket
    if sock:
        try:
            sock.settimeout(0.1)
            sock.sendall(encode_frame(build_kill(reason="user")))
        except Exception: pass
    state.stop_event.set()
    _release_all(state, k_ctrl, m_ctrl)
    s = _server_sock_ref[0]
    if s:
        try: s.close()
        except Exception: pass
    time.sleep(0.1)
    sys.exit(0)

def _panic(state, k_ctrl, m_ctrl):
    logging.getLogger("server").info("Panic — releasing held keys")
    _release_all(state, k_ctrl, m_ctrl)
    with state.lock: state.remote_healthy = False
    def _restore():
        time.sleep(1.0)
        with state.lock:
            if state.peer_socket is not None: state.remote_healthy = True
    threading.Thread(target=_restore, daemon=True).start()


# §12 Listener thread (server — captures physical input)

MOUSE_MOVE_INTERVAL = 0.008  # 125 Hz

def _listener_thread(state, cfg):
    log = logging.getLogger("server.listener")
    _last_move_ts = 0.0
    sw, sh = _get_screen_size()

    def on_move(x, y):
        nonlocal _last_move_ts
        state.last_listener_event = time.monotonic()
        if not state.forwarding: return
        now = time.monotonic()
        if now - _last_move_ts < MOUSE_MOVE_INTERVAL: return
        _last_move_ts = now
        # Normalize against LOCAL screen dimensions (sw, sh from closure)
        x_norm = max(0.0, min(1.0, x / sw)) if sw else 0.5
        y_norm = max(0.0, min(1.0, y / sh)) if sh else 0.5
        state.outbound_put(build_mouse_move(x_norm=x_norm, y_norm=y_norm,
                           event_id=state.next_event_id(), ts=time.monotonic()))

    def on_click(x, y, btn, pressed):
        state.last_listener_event = time.monotonic()
        if not state.forwarding: return
        btn_name = btn.name if hasattr(btn, 'name') else str(btn)
        state.outbound_put(build_mouse_button(button=btn_name, pressed=pressed,
                           event_id=state.next_event_id(), ts=time.monotonic()))
        if pressed: state.held_buttons.add(btn_name)
        else: state.held_buttons.discard(btn_name)

    def on_scroll(x, y, dx, dy):
        state.last_listener_event = time.monotonic()
        if not state.forwarding: return
        state.outbound_put(build_mouse_scroll(dx=int(dx), dy=int(dy),
                           event_id=state.next_event_id(), ts=time.monotonic()))

    def on_press(key):
        state.last_listener_event = time.monotonic()
        # On macOS, the kill switch runs inside this listener (no separate Listener)
        if _kill_combo_ref[0] is not None:
            _ks_current_keys.add(key)
            combo = frozenset(_ks_current_keys)
            kill_fn  = _kill_fn_ref[0]
            panic_fn = _panic_fn_ref[0]
            if kill_fn  and combo == _kill_combo_ref[0]:  kill_fn();  return
            if panic_fn and combo == _panic_combo_ref[0]: panic_fn(); return
        if not state.forwarding: return
        vk = getattr(key, 'vk', None) or 0
        scancode = getattr(key, '_scan', 0) or 0
        char = getattr(key, 'char', None)
        state.outbound_put(build_key_down(vk=vk, scancode=scancode, char=char,
                           modifiers={}, event_id=state.next_event_id(), ts=time.monotonic()))
        state.held_keys.add(vk)

    def on_release(key):
        state.last_listener_event = time.monotonic()
        if _kill_combo_ref[0] is not None:
            _ks_current_keys.discard(key)
        if not state.forwarding: return
        vk = getattr(key, 'vk', None) or 0
        scancode = getattr(key, '_scan', 0) or 0
        state.outbound_put(build_key_up(vk=vk, scancode=scancode,
                           event_id=state.next_event_id(), ts=time.monotonic()))
        state.held_keys.discard(vk)

    suppress = state.suppression_active
    ml = M.Listener(on_move=on_move, on_click=on_click, on_scroll=on_scroll, suppress=suppress)
    kl = K.Listener(on_press=on_press, on_release=on_release, suppress=suppress)
    state._active_listeners = (ml, kl)
    ml.start(); kl.start()
    log.info("Listeners started (suppress=%s)", suppress)
    ml.join(); kl.join()


# §13 Sender thread

def _sender_thread(state):
    log = logging.getLogger("server.sender")
    while not state.stop_event.is_set():
        try:
            msg = state.outbound.get(timeout=0.1)
        except queue.Empty:
            continue
        with state.lock: sock = state.peer_socket
        if sock is None: continue
        try:
            sock.settimeout(0.2)
            sock.sendall(encode_frame(msg))
            state.sender_last_progress = time.monotonic()
        except Exception as e:
            log.warning("Send error: %s", e)
            _trigger_disconnect(state)


# §14 Receiver thread

def _receiver_thread(state):
    log = logging.getLogger("server.receiver")
    while not state.stop_event.is_set():
        with state.lock: sock = state.peer_socket
        if sock is None:
            time.sleep(0.05); continue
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
            log.info("Receiver EOF: %s", e)
            _trigger_disconnect(state)
        except Exception as e:
            log.warning("Receiver error: %s", e)
            _trigger_disconnect(state)


# §15 Heartbeat thread

PING_INTERVAL = 0.5

def _heartbeat_thread(state):
    seq = 0
    while not state.stop_event.is_set():
        with state.lock: sock = state.peer_socket
        if sock is not None:
            state.outbound_put(build_ping(seq=seq, ts=time.monotonic()))
            seq += 1
        state.stop_event.wait(PING_INTERVAL)

def _handle_pong(state, msg):
    state.last_pong_received = time.monotonic()
    with state.lock: state.remote_healthy = True


# §16 Watchdog runner

def _start_watchdog(state, k_ctrl, m_ctrl):
    def _disconnect(): _trigger_disconnect(state)
    def _release():    _release_all(state, k_ctrl, m_ctrl)
    def _clear_sup():
        with state.lock: state.suppression_active = False
    def _restart_listener():
        t = threading.Thread(target=_listener_thread, args=(state, _cfg_ref[0]), daemon=True)
        t.start()
    t = threading.Thread(
        target=_run_watchdog_loop,
        args=(state, _disconnect, _release, _clear_sup, _restart_listener, state.stop_event),
        daemon=True, name="watchdog")
    t.start()
    return t

def _run_watchdog_loop(state, disconnect_fn, release_fn, clear_sup_fn, restart_fn, stop_event):
    while not stop_event.is_set():
        try:
            actions = check_health(state)
            if HealthAction.DISCONNECT in actions: disconnect_fn()
            if HealthAction.RELEASE_ALL in actions: release_fn()
            if HealthAction.CLEAR_SUPPRESSION in actions: clear_sup_fn()
            if HealthAction.RESTART_LISTENER in actions: restart_fn()
        except Exception as e:
            logging.getLogger("server.watchdog").error("Watchdog error: %s", e)
        stop_event.wait(WATCHDOG_INTERVAL)


def _stop_active_listeners(state):
    listeners = getattr(state, '_active_listeners', None)
    if listeners:
        for lsnr in listeners:
            try: lsnr.stop()
            except Exception: pass
        for lsnr in listeners:
            try: lsnr.join(timeout=0.5)
            except Exception: pass
        state._active_listeners = None

# §17 Edge watcher thread

def _edge_watcher_thread(state, cfg, m_ctrl):
    log = logging.getLogger("server.edge")
    edge = Edge[cfg["edge"].upper()]
    sw, sh = _get_screen_size()
    detector = EdgeDetector(edge=edge, screen_w=sw, screen_h=sh)
    prev_x = prev_y = None
    dt = 0.005
    while not state.stop_event.is_set():
        if state.forwarding:
            prev_x = prev_y = None
            state.stop_event.wait(0.01); continue
        try:
            x, y = m_ctrl.position
        except Exception:
            state.stop_event.wait(0.05); continue
        dx = (x - prev_x) if prev_x is not None else 0.0
        dy = (y - prev_y) if prev_y is not None else 0.0
        prev_x, prev_y = x, y
        # Pass the axis-relevant delta for push-through accumulation
        axis_delta = dx if edge in (Edge.LEFT, Edge.RIGHT) else dy
        detector.update(x, y, dx=axis_delta, dt=dt)
        if detector.should_transition():
            detector.reset()
            _enter_forwarding(state, cfg, m_ctrl, x, y)
        state.stop_event.wait(dt)

def _enter_forwarding(state, cfg, m_ctrl, x, y):
    log = logging.getLogger("server.edge")
    with state.lock:
        if not state.remote_healthy:
            log.info("Edge: no healthy peer — suppressed")
            return
        state.forwarding = True
        state.suppression_active = True
        state.local_cursor_pos = (x, y)
        # Snapshot held sets under lock to avoid race with listener callbacks
        held_keys_snap    = list(state.held_keys)
        held_buttons_snap = list(state.held_buttons)
    sw, sh = _get_screen_size()
    edge = Edge[cfg["edge"].upper()]
    dummy = EdgeDetector(edge=edge, screen_w=sw, screen_h=sh)
    ex, ey = dummy.entry_coords(x, y)
    mods = {}; lock_state = _get_lock_state()
    state.outbound_put(build_leave_screen(release_all=False))
    state.outbound_put(build_enter_screen(entry_x_norm=ex, entry_y_norm=ey,
                                          modifiers=mods, lock_state=lock_state))
    state.outbound_put(build_resync(held_keys=held_keys_snap,
                                    held_buttons=held_buttons_snap,
                                    modifiers=mods, lock_state=lock_state))
    # Restart listener with suppress=True so local apps don't see forwarded input.
    # On macOS: skip restart to avoid repeated Accessibility/Input Monitoring prompts;
    # software forwarding flag prevents forwarding when not active.
    if platform.system() != "Darwin":
        _stop_active_listeners(state)
        threading.Thread(target=_listener_thread, args=(state, cfg), daemon=True, name="listener").start()
    log.info("Entered forwarding (edge=%s, suppress=%s)", cfg["edge"],
             "True" if platform.system() != "Darwin" else "software-only")

def _leave_forwarding(state, m_ctrl):
    log = logging.getLogger("server.edge")
    with state.lock:
        state.forwarding = False
        state.suppression_active = False
        restore_pos = state.local_cursor_pos
    state.outbound_put(build_leave_screen(release_all=True))
    try: m_ctrl.position = restore_pos
    except Exception: pass
    # Restart listener with suppress=False (non-macOS only — see _enter_forwarding note)
    if platform.system() != "Darwin":
        cfg = _cfg_ref[0]
        _stop_active_listeners(state)
        threading.Thread(target=_listener_thread, args=(state, cfg), daemon=True, name="listener").start()
    log.info("Left forwarding (suppress=False)")


# §18 Accept loop + auth

def _accept_loop(server_sock, state, auth_token, cfg, rate_limiter):
    log = logging.getLogger("server.accept")
    while not state.stop_event.is_set():
        try:
            server_sock.settimeout(1.0)
            conn, addr = server_sock.accept()
        except socket.timeout: continue
        except Exception as e:
            if not state.stop_event.is_set(): log.error("Accept error: %s", e)
            break
        ip = addr[0]
        if rate_limiter.is_blocked(ip):
            log.warning("Rate-limited %s", ip); conn.close(); continue
        with state.lock: busy = state.peer_socket is not None
        if busy:
            log.info("Rejecting %s — busy", ip)
            try:
                conn.settimeout(1.0)
                conn.sendall(encode_frame(build_welcome(accepted=False, reason="busy")))
                conn.shutdown(socket.SHUT_WR)
                # Drain unread client data — on Windows, unread recv-buffer causes RST on close
                try:
                    while conn.recv(65536): pass
                except Exception: pass
            except Exception: pass
            conn.close(); continue
        threading.Thread(target=_handle_new_client,
                         args=(conn, addr, state, auth_token, cfg, rate_limiter),
                         daemon=True).start()

def _handle_new_client(conn, addr, state, auth_token, cfg, rate_limiter):
    log = logging.getLogger("server.accept")
    ip = addr[0]
    try:
        conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        conn.settimeout(5.0)
        msg = recv_frame(conn)
    except Exception as e:
        log.warning("Failed reading HELLO from %s: %s", ip, e); conn.close(); return
    if msg.get("t") != MSG_HELLO:
        log.warning("Expected HELLO from %s, got %s", ip, msg.get("t")); conn.close(); return
    received_key = msg.get("auth_key", "")
    if not validate_token(auth_token, received_key):
        log.warning("Auth FAILED from %s", ip)
        rate_limiter.record_failure(ip)
        try:
            conn.sendall(encode_frame(build_welcome(accepted=False, reason="auth")))
            conn.shutdown(socket.SHUT_WR)
        except Exception: pass
        conn.close(); return
    log.info("Auth OK from %s (%s)", ip, msg.get("hostname", "?"))
    # Only set SO_LINGER after auth succeeds (setting it earlier causes RST before rejection data is read)
    try: conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    except Exception: pass
    # Send WELCOME BEFORE exposing conn via peer_socket to avoid receiver TOCTOU
    try:
        conn.sendall(encode_frame(build_welcome(accepted=True)))
    except Exception as e:
        log.error("Failed sending WELCOME: %s", e)
        conn.close(); return
    with state.lock:
        state.peer_screen_w = msg.get("screen_w", 1920)
        state.peer_screen_h = msg.get("screen_h", 1080)
        state.peer_socket = conn
        state.remote_healthy = True
        state.last_pong_received  = time.monotonic()
        state.sender_last_progress = time.monotonic()  # prevent watchdog stale-sender false-positive
    log.info("Client connected: %s, screen %dx%d", msg.get("hostname","?"),
             state.peer_screen_w, state.peer_screen_h)


# §19 Clipboard thread

def _clipboard_thread(state, cfg):
    log = logging.getLogger("server.clipboard")
    if not cfg.get("clipboard", True): return
    last_text = ""
    while not state.stop_event.is_set():
        state.stop_event.wait(0.5)
        try:
            text = pyperclip.paste()
            if text == last_text: continue
            if not should_sync(text, state.last_clipboard_hash):
                last_text = text; continue
            encoded = text.encode("utf-8", errors="replace")
            chunks = chunk_payload(encoded)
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
        text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else str(payload)
        if should_sync(text, state.last_clipboard_hash):
            pyperclip.copy(text)
            state.last_clipboard_hash = mark_applied(text)
    except Exception:
        pass


# §20 Inbound message processor

def _process_inbound(state, m_ctrl):
    log = logging.getLogger("server.inbound")
    while not state.stop_event.is_set():
        try:
            msg = state.inbound.get(timeout=0.1)
        except queue.Empty:
            continue
        t = msg.get("t")
        if t == MSG_PONG:     _handle_pong(state, msg)
        elif t == MSG_PING:   state.outbound_put(build_pong(seq=msg["seq"], ts=msg["sender_monotonic_ts"]))
        elif t == MSG_LEAVE_SCREEN: _leave_forwarding(state, m_ctrl)
        elif t == MSG_KILL:
            log.info("KILL from peer: %s", msg.get("reason"))
            _trigger_disconnect(state)
        elif t == MSG_CLIPBOARD: _handle_received_clipboard(state, msg)


# §21 Logging setup

def _setup_logging(cfg):
    level = getattr(logging, cfg.get("log_level", "INFO"), logging.INFO)
    handlers = [logging.StreamHandler()]
    log_file = cfg.get("log_file", "")
    if log_file:
        handlers.append(logging.handlers.RotatingFileHandler(
            log_file, maxBytes=10*1024*1024, backupCount=5))
    logging.basicConfig(level=level,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s",
                        handlers=handlers)
    if cfg.get("debug_keys"):
        logging.warning("WARNING: key logging enabled. Do not use in production.")


# §22 main()

def main():
    args = _parse_args()
    toml = _load_toml(args.config)
    cfg  = _merge_config(args, toml)
    _cfg_ref[0] = cfg
    _setup_logging(cfg)
    log = logging.getLogger("server")

    auth_token = cfg.get("auth_key") or generate_token()
    # Print to stdout only — never passed to any log handler (log files must not contain the token)
    print(f"Session key: {auth_token}  (port {cfg['port']})", flush=True)

    # Prime screen-size cache on the main thread — tkinter/AppKit must not be called from threads
    sw, sh = _prime_screen_size_cache()
    log.info("Screen size: %dx%d", sw, sh)

    state  = SessionState()
    k_ctrl = K.Controller()
    m_ctrl = M.Controller()
    _k_ctrl_ref[0] = k_ctrl
    _m_ctrl_ref[0] = m_ctrl

    rate_limiter = RateLimiter()
    atexit.register(lambda: _release_all(state, k_ctrl, m_ctrl))

    server_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server_sock.bind((cfg["bind"], cfg["port"]))
    server_sock.listen(1)
    _server_sock_ref[0] = server_sock
    log.info("Listening on %s:%d", cfg["bind"], cfg["port"])

    def _sig_handler(sig, frame): _soft_kill(state, k_ctrl, m_ctrl)
    signal.signal(signal.SIGINT,  _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    _start_kill_switch(cfg,
        kill_fn=lambda: _soft_kill(state, k_ctrl, m_ctrl),
        panic_fn=lambda: _panic(state, k_ctrl, m_ctrl))

    threading.Thread(target=_listener_thread,    args=(state, cfg),       daemon=True, name="listener").start()
    threading.Thread(target=_sender_thread,       args=(state,),           daemon=True, name="sender").start()
    threading.Thread(target=_receiver_thread,     args=(state,),           daemon=True, name="receiver").start()
    threading.Thread(target=_heartbeat_thread,    args=(state,),           daemon=True, name="heartbeat").start()
    threading.Thread(target=_edge_watcher_thread, args=(state, cfg, m_ctrl), daemon=True, name="edge").start()
    threading.Thread(target=_clipboard_thread,    args=(state, cfg),       daemon=True, name="clipboard").start()
    threading.Thread(target=_process_inbound,     args=(state, m_ctrl),    daemon=True, name="inbound").start()
    _start_watchdog(state, k_ctrl, m_ctrl)

    sw, sh = _get_screen_size()
    print(f"KVM Server ready — screen {sw}x{sh}, edge: {cfg['edge']}")
    print(f"Kill: {cfg['kill_hotkey']}  Panic: {cfg['panic_hotkey']}")

    _accept_loop(server_sock, state, auth_token, cfg, rate_limiter)

if __name__ == "__main__":
    main()
