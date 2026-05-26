# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project is

**pynput-share** is a KVM-over-LAN tool: one keyboard and mouse shared between two computers over TCP. It is modelled after Input Leap and implemented as two self-contained Python scripts — `server.py` (machine with the physical keyboard/mouse) and `client.py` (machine that receives injected input).

## Running

```bash
# Server (machine with physical K/M)
python server.py --host 0.0.0.0 --port 24800 --edge right

# Client (machine that receives input)
python client.py --host <server-ip> --port 24800 --key <token-from-server>
```

## Development commands

```bash
# Install all dependencies
pip install pynput msgpack pyperclip pytest pytest-timeout
# Python < 3.11 also needs:
pip install tomli

# Run all tests
pytest tests/ -v --timeout=30

# Run a single test file
pytest tests/test_protocol.py -v --timeout=30

# Run a single test by name
pytest tests/test_protocol.py::test_encode_decode -v
```

Expected: **61 tests pass** (57 unit + 4 end-to-end smoke tests).

## Architecture — critical to understand

### The "inlined module" pattern

`_protocol.py`, `_state.py`, `_auth.py`, `_input.py`, `_watchdog.py`, `_clipboard.py`, and `_edge.py` are **development-only helper files**. They are **not imported at runtime**. Their code is **copy-pasted verbatim** into both `server.py` and `client.py`. Changes to these helper files must be manually reflected in both entry-point files.

This means `server.py` and `client.py` are intentionally self-contained monoliths — they have no shared runtime imports between them.

### Wire protocol

- Transport: TCP with a **4-byte big-endian length prefix** + MessagePack payload
- Heartbeat: PING every 500 ms; PONG must arrive within 1 s or the connection is dropped
- Auth handshake: `HELLO` (client → server) → `WELCOME` (server → client)
- Auth uses `hmac.compare_digest` (constant-time); session token is `secrets.token_urlsafe(16)`
- Rate limiting: 3 failed auth attempts per IP per 60 s

### Thread model

Both processes are heavily multi-threaded. Key invariants:
- The **kill switch** runs in its own independent pynput Listener thread that cannot be blocked by the main session threads
- Callbacks must never block — all heavy work goes to bounded queues
- `SessionState` is the shared data container; its `lock` field guards all mutable fields accessed from multiple threads
- The `outbound` queue drops `MOUSE_MOVE` frames when full; `KEY_DOWN`/`KEY_UP`/`MOUSE_BUTTON` are never dropped

### Screen-edge transition

- **Dwell trigger**: cursor stays within 3 px of the configured edge for ≥ 150 ms
- **Push-through trigger**: cursor moves ≥ 50 px toward the edge within 50 ms
- Client reconnects with exponential backoff: 1 → 2 → 4 → 8 → 16 → 30 s (±20 % jitter); a 2 s probationary window prevents flapping

### Key safety invariants

| Invariant | Mechanism |
|-----------|-----------|
| Local input always available | Kill switch is a separate Listener thread |
| No stuck keys on disconnect | `release_all_held()` on every disconnect path + `atexit` |
| No infinite blocking | Every socket op has an explicit timeout |
| Input suppression | Server restarts listener with `suppress=True` during forwarding |
| Clipboard echo prevention | SHA-256 hash of last-synced content; 4 MB cap; never logged |

### Kill switch hotkeys (both machines)

| Hotkey | Action |
|--------|--------|
| `Ctrl+Alt+K` | Disconnect, release all keys, exit |
| `Ctrl+Alt+P` | Panic: release all held keys without disconnecting |

## Config

CLI flags override TOML values. Default config file: `pynput-share.toml`. The session key is printed to **stdout only** and never appears in log files. Clipboard content is never logged at any level.

## Platform notes

- **macOS server**: needs both Accessibility AND Input Monitoring permissions
- **macOS client**: needs only Accessibility permission (no K/M listener created)
- **Windows**: DPI-awareness is set automatically
- **Wayland**: not supported on server side (exits immediately); client warns but continues
