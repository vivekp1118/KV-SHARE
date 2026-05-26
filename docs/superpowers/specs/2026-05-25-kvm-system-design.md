# KVM System Design
**Date:** 2026-05-25
**Project:** Keyboard & Mouse Sharing System (pynput-based)
**Status:** Approved

---

## 1. Overview

A two-file (server + client) keyboard and mouse sharing system built on `pynput`, modelled after Input Leap. One machine (the **server**) owns the physical keyboard and mouse. When the cursor crosses a designated screen edge, all input is forwarded over TCP to the **client**, which injects it via `pynput.Controller`. Hard fail-safe guarantees ensure local keyboard and mouse never become unresponsive under any failure mode.

### Decisions Made
- **Platform support:** Full cross-platform — Windows, macOS, Linux X11. Wayland injection refused at startup with a clear error.
- **Wire format:** MessagePack (`msgpack` library) with 4-byte big-endian length prefix.
- **Code structure:** Two self-contained monolith files — `server.py` and `client.py`. No shared imports. Each is independently deployable.
- **Build approach:** 5 parallel sub-agents (protocol, threading, input, safety, features) + 1 integration agent.

---

## 2. Non-Negotiable Invariants

These supersede every other requirement.

| # | Invariant | Enforcement mechanism |
|---|-----------|----------------------|
| 1 | Local input is always available | `remote_healthy` flag gates all suppression; watchdog clears it on any failure |
| 2 | Suppression is actively maintained, never latched | Watchdog checks every 100 ms; clears suppression the moment `remote_healthy` is False |
| 3 | Listener callbacks never block | Callbacks do only `queue.put_nowait(event)` and return; no I/O, no locks |
| 4 | Every blocking operation has a timeout | recv 1 s, send 200 ms, connect 5 s, queue.get 100 ms, put_nowait (non-blocking) |
| 5 | Stuck-key prevention is mandatory | `held_keys` + `held_buttons` sets; release all entries on every disconnect / crash / kill path |

---

## 3. File Layout

Both `server.py` and `client.py` are structured identically by section heading:

```
server.py
├── §1  Imports & platform detection (DPI awareness, Wayland guard, macOS permission probe)
├── §2  Config (argparse → TOML merge → schema validation; refuse to start on invalid)
├── §3  Protocol (constants, encode_frame, decode_frame, message builder fns)
├── §4  SessionState (frozen dataclass of queues + threading.Lock; all shared state)
├── §5  Listener thread (pynput; put_nowait; mouse-move coalescing; feedback-loop filter)
├── §6  Sender thread (drain outbound queue → socket; tracks sender_last_progress)
├── §7  Receiver thread (socket → inbound queue; EOF / error → disconnect)
├── §8  Heartbeat thread (PING every 500 ms; track last_pong_received monotonic ts)
├── §9  Watchdog thread (100 ms loop; all 6 health signals)
├── §10 Kill-switch listener (independent pynput listener; Ctrl+Alt+Shift+K)
├── §11 Edge detection (dwell 150 ms OR push-through 50 px / 50 ms)
├── §12 Accept loop + auth (rate-limit 3 failures / IP / 60 s; hmac.compare_digest)
├── §13 Clipboard poller (500 ms; text only; 4 MB cap; hash-based loop prevention)
├── §14 Signal handlers + atexit (SIGINT/SIGTERM → soft kill; atexit → release all)
└── §15 main()

client.py (symmetric; injector replaces edge detector on server side)
├── §1–4  Same as server
├── §5  Receiver thread
├── §6  Injector thread (pynput.Controller; held_keys/held_buttons sets; modifier reconciliation)
├── §7  Sender thread
├── §8  Heartbeat thread
├── §9  Watchdog thread
├── §10 Kill-switch listener
├── §11 Edge detection (return-to-server edge watch)
├── §12 Reconnect loop (backoff 1→2→4→8→16→30 s capped; ±20% jitter; probationary window)
├── §13 Clipboard poller
├── §14 Signal handlers + atexit
└── §15 main()
```

---

## 4. Protocol

### 4.1 Transport
- Plain TCP, default port `24800`.
- `TCP_NODELAY = 1`, `SO_KEEPALIVE = 1`, `SO_LINGER = 0`.
- IPv4 and IPv6 supported; bind address explicit.

### 4.2 Framing
```
[ 4-byte big-endian uint32 length ][ MessagePack payload ]
```
`encode_frame(msg: dict) -> bytes`
`decode_frame(data: bytes) -> dict`

### 4.3 Message Types

| Type | Direction | Key fields |
|------|-----------|-----------|
| HELLO | C→S | version, auth_key, hostname, screen_w, screen_h, capabilities[] |
| WELCOME | S→C | version, accepted, reason, server_capabilities[] |
| KEY_DOWN | S→C | vk, scancode, char, modifiers_snapshot, event_id, ts |
| KEY_UP | S→C | vk, scancode, event_id, ts |
| MOUSE_MOVE | S→C | x_norm, y_norm, event_id, ts |
| MOUSE_BUTTON | S→C | button, pressed, event_id, ts |
| MOUSE_SCROLL | S→C | dx, dy, event_id, ts |
| ENTER_SCREEN | S→C | entry_x_norm, entry_y_norm, modifiers_snapshot, lock_state |
| LEAVE_SCREEN | S→C | release_all |
| CLIPBOARD | both | mime, payload, seq, total_chunks |
| PING | both | seq, sender_monotonic_ts |
| PONG | both | seq, sender_monotonic_ts |
| RESYNC | S→C | held_keys[], held_buttons[], modifiers, lock_state |
| KILL | both | reason |

All event messages carry `event_id` (monotonic per-session) and `ts` (`time.monotonic()`).

### 4.4 Auth
1. Server calls `secrets.token_urlsafe(16)` on startup. Prints `Session key: <token>  (port 24800)`.
2. Client includes token in `HELLO.auth_key`.
3. Server validates with `hmac.compare_digest`. Accepts or sends `WELCOME(accepted=False)` + closes.
4. Rate limit: 3 failures / source IP / 60 s. Additional attempts dropped at `accept()`.
5. Token never persisted. Fresh token on every server start.

---

## 5. Threading Model

### 5.1 Queues

| Queue | Maxsize | Overflow policy |
|-------|--------:|----------------|
| outbound | 500 | Drop oldest MOUSE_MOVE; never drop KEY_DOWN/UP or MOUSE_BUTTON |
| inbound | 500 | Force disconnect; watchdog recovers |
| clipboard | 8 | Drop oldest |

Unbounded queues are forbidden.

### 5.2 SessionState

A dataclass holding all mutable shared state under a single `threading.Lock`. Lock hold time < 1 ms.

Fields include: `remote_healthy: bool`, `last_pong_received: float`, `last_listener_event: float`, `sender_last_progress: float`, `held_keys: set`, `held_buttons: set`, `forwarding: bool`, `suppression_active: bool`, `local_cursor_pos: tuple`, plus the three queues.

### 5.3 Watchdog Health Signals (100 ms loop, read-only on state)

| Signal | Threshold | Action |
|--------|-----------|--------|
| now − last_pong_received | > 1.0 s | Force-disconnect (recovery §6) |
| now − last_listener_event | > 2.0 s | Restart listener thread |
| outbound_queue.qsize() == maxsize | True | Force-disconnect |
| now − sender_last_progress | > 500 ms | Force-disconnect |
| suppression_active AND NOT remote_healthy | True | Clear suppression |
| held_keys or held_buttons AND no peer | True | Release all |

---

## 6. Disconnect & Recovery

Triggered by: pong timeout, send error/timeout, recv EOF, recv error, inbound queue full, watchdog decision.

Recovery procedure (each step bounded):
1. Set `remote_healthy = False`.
2. Clear suppression; restore local input.
3. Release all `held_keys`, release all `held_buttons`. Clear sets.
4. Restore cursor visibility and position.
5. Drain and discard outbound queue.
6. Close socket (`SO_LINGER=0`).
7. **Server:** return to accept loop. **Client:** enter reconnect loop.

Total budget: < 500 ms from detection to local control fully restored.

### 6.1 Client Reconnect
Backoff: 1 s → 2 → 4 → 8 → 16 → 30 s (capped), ±20% jitter. 5 s connect timeout.
On success: full HELLO/WELCOME exchange, wait for RESYNC before enabling injection.
Anti-flapping: probationary 2 s window; disconnect within window advances backoff one step.

---

## 7. Kill Switch & Panic

### 7.1 Kill Switch (`Ctrl+Alt+Shift+K`, configurable)
Independent `pynput.Listener` thread — cannot be blocked by main listener.
Sequence (each step bounded):
1. Best-effort `KILL(reason="user")` to peer (100 ms timeout; failure OK).
2. Stop main listener.
3. Release all held keys/buttons.
4. Restore cursor.
5. Close sockets (`SO_LINGER=0`).
6. Signal all threads to exit; join with 500 ms timeout each (daemons abandoned).
7. `sys.exit(0)`.

Total budget: < 1.5 s from hotkey to process exit.

### 7.2 Panic (`Ctrl+Alt+Shift+P`, configurable)
Does not exit or disconnect.
1. Release all `held_keys` locally.
2. Release all `held_buttons` locally.
3. Force `remote_healthy = False` for 1 s (drops suppression), then let heartbeat recover normally.

### 7.3 Signal Handlers
`SIGINT` / `SIGTERM` → soft-kill sequence. `SIGHUP` (Unix) → no-op (reserved for reload).

---

## 8. Screen-Edge Detection

Configurable edge per side: `left | right | top | bottom | none`.

Transition fires when either:
- Cursor dwells at edge for ≥ 150 ms, **or**
- Cumulative delta toward edge ≥ 50 px within 50 ms (push-through).

On **transition out** (server → client):
1. Send `LEAVE_SCREEN(release_all=False)`.
2. Send `ENTER_SCREEN` with mirrored entry coordinates (leaving right edge at y=Y → entering left at y=Y on client).
3. Send `RESYNC` with current modifier + lock-key state.
4. Enable suppression. Hide/park local cursor.

On **transition back** (client → server):
1. Send `LEAVE_SCREEN(release_all=True)` → client releases all held keys/buttons.
2. Disable suppression. Restore cursor to last local position.

Scroll Lock toggles lock-to-screen (disables edge transitions).

---

## 9. Modifier & Lock-Key Reconciliation

- Every KEY_DOWN, KEY_UP, and screen-transition message includes `modifiers_snapshot` (left+right variants of Shift, Ctrl, Alt, Meta).
- Client compares against locally-tracked modifier state; injects synthetic KEY_DOWN/UP for any mismatch before applying the main event. Primary mitigation for "stuck Shift."
- On `ENTER_SCREEN`: server sends Caps/Num/Scroll Lock state. Client toggles lock keys if they differ.

---

## 10. Features

### 10.1 Mouse
- Absolute, normalized `(x_norm, y_norm)` in [0.0, 1.0] against client screen. No relative deltas.
- Coalesced to ≤ 125 Hz (8 ms minimum gap between MOUSE_MOVE sends).
- Windows server: `SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2)` before any cursor query.
- Buttons tracked in `held_buttons`; released on disconnect.

### 10.2 Keyboard
- Forward `vk`, `scancode`, and `char` (nullable) on KEY_DOWN.
- Auto-repeat forwarded as-is.
- All keys tracked in `held_keys`; released on disconnect.
- pynput injection feedback-loop filter: `recently_injected` set keyed by `(vk, ts_ms)`, ±50 ms window.

### 10.3 Clipboard
- Polled at 500 ms. Text only (UTF-8). Chunked at 64 KB. Cap at 4 MB (silently dropped above cap with WARNING log, no content logged).
- Loop prevention: hash of applied payload; ignore next local change matching hash.
- Disabled with `--no-clipboard`. Default: enabled.
- Clipboard contents never logged at any log level.

---

## 11. Configuration

### 11.1 CLI (Server)
```
--bind ADDR          (default 0.0.0.0)
--port PORT          (default 24800)
--edge {left,right,top,bottom,none}  (default right)
--no-clipboard
--kill-hotkey COMBO  (default ctrl+alt+shift+k)
--panic-hotkey COMBO (default ctrl+alt+shift+p)
--config PATH
--log-level LEVEL
--debug-keys         (WARNING banner on startup; vk numbers only, never chars)
```

### 11.2 CLI (Client)
```
--server HOST:PORT
--key TOKEN          (or interactive prompt)
--no-clipboard
--kill-hotkey COMBO
--panic-hotkey COMBO
--config PATH
--log-level LEVEL
--debug-keys
```

### 11.3 TOML Config (`pynput-share.toml`)
```toml
[network]
bind = "0.0.0.0"
port = 24800
server = "192.168.1.50:24800"

[screen]
edge = "right"
target_monitor = 0

[features]
clipboard = true

[hotkeys]
kill = "ctrl+alt+shift+k"
panic = "ctrl+alt+shift+p"
lock_screen = "scroll_lock"

[logging]
level = "INFO"
file = ""
```
Invalid config → refuse to start.

---

## 12. Logging

- Rotating file handler: 10 MB / file, 5 files retained.
- INFO: connection lifecycle, transitions, disconnects, reconnects, kill/panic, auth (IP + result, never token).
- DEBUG: queue sizes, heartbeat RTT, event counts.
- `--debug-keys`: vk numbers only. Startup WARNING banner.
- **Never logged:** clipboard contents, auth token, raw key characters.

---

## 13. OS-Specific Handling

| OS | Requirement |
|----|------------|
| Windows | `SetProcessDpiAwarenessContext` before cursor queries; warn if not elevated (injection into elevated windows fails) |
| macOS | Probe Accessibility + Input Monitoring at startup; print exact System Settings path and exit if not granted |
| Linux X11 | Works. Grab failure detection (e.g., screen lock holds grab) → refuse forwarding mode |
| Wayland | Detect via `XDG_SESSION_TYPE`; print clear error and exit |

Single-instance enforcement: PID file + `fcntl.flock` (Unix), named mutex (Windows).

---

## 14. Parallel Agent Assignments

| Agent | Scope | Source sections |
|-------|-------|----------------|
| **1 — Protocol** | `encode_frame`, `decode_frame`, all message builder fns, type constants — duplicated into §3 of both files | §3.4–3.5, §4 |
| **2 — Threading infra** | `SessionState` dataclass, queue creation, heartbeat thread, disconnect recovery, reconnect backoff | §3.2–3.3, §6 |
| **3 — Input layer** | Server: listener thread, suppression, mouse coalescing, feedback-loop filter. Client: injector thread, held-set management | §5.1–5.2, §9.1 |
| **4 — Safety layer** | Watchdog thread, kill-switch listener, panic hotkey, signal handlers, atexit release-all | §2, §7, §8 |
| **5 — Features** | Edge detection, modifier reconciliation, lock-key sync, clipboard poller | §5.3–5.6, §9.3 |
| **6 — Integration** | Assemble final `server.py` + `client.py`; wire threads in `main()`; platform detection §1; config §2; run §12 test checklist | All |

Agents 1–5 run in parallel. Agent 6 runs after all five complete.

---

## 15. Testing Checklist (§12 from requirements)

Critical stuck-key tests must pass before shipping:
- Hold key → yank cable → local control within 1 s
- Hold Shift → transition → release Shift → no stuck Shift on client
- `kill -9` client while key held → server releases within 1 s
- `kill -9` server → client releases within 1 s
- Kill switch while peer unreachable → clean exit < 1.5 s
- Panic mid-stuck → keys released, session continues

See requirements §12 for full checklist across all categories.
