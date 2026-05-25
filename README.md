# pynput-share — KVM over LAN

Share one keyboard and mouse between two computers over a local network.
No subscription, no Bonjour, no X11 forwarding. Two self-contained Python files.

Modelled after [Input Leap](https://github.com/input-leap/input-leap). Requires Python 3.9+.

---

## Quick start

### 1. Install dependencies (both machines)

```bash
pip install pynput msgpack pyperclip
# Python < 3.11 also needs:
pip install tomli
```

### 2. On the server machine (the one with the physical keyboard/mouse)

```bash
python server.py --host 0.0.0.0 --port 24800 --edge right
```

The server prints a session key on startup:

```
Session key: abc123XYZ  (port 24800)
```

Copy that key — you'll need it on the client.

### 3. On the client machine (the one that receives input)

```bash
python client.py --host 192.168.1.10 --port 24800 --key abc123XYZ
```

Move your cursor to the **right edge** of the server screen. After a 150 ms dwell,
control transfers to the client. Move back to the **left edge** of the client screen
to return control to the server.

---

## How it works

```
Server machine                     Client machine
┌──────────────────┐               ┌──────────────────┐
│  Physical K/M    │               │  Virtual K/M     │
│  pynput Listener │──── TCP ────▶│  pynput Controller│
│  EdgeDetector    │               │  EdgeDetector    │
│  Watchdog        │               │  Reconnect loop  │
└──────────────────┘               └──────────────────┘
```

- **Wire protocol**: 4-byte big-endian length prefix + MessagePack payload
- **Heartbeat**: PING every 500 ms; disconnect if PONG not received within 1 s
- **Screen-edge trigger**: dwell (150 ms) *or* push-through (≥ 50 px in 50 ms)
- **Clipboard sync**: SHA-256 hash prevents echo loops; 4 MB cap; never logged
- **Auth**: `secrets.token_urlsafe(16)` + `hmac.compare_digest` (constant-time)
- **Rate limiting**: 3 failed auth attempts per IP per 60 s

---

## Safety guarantees

| Invariant | How it's enforced |
|-----------|-------------------|
| Local input always available | Kill switch is a completely separate pynput Listener thread |
| No stuck keys on disconnect | `release_all_held()` called on every disconnect/kill path + `atexit` |
| No infinite blocking | Every socket op has an explicit timeout |
| Callbacks never block | All heavy work goes to bounded queues; callbacks return immediately |
| Input suppression | Server restarts listener with `suppress=True` during forwarding |

### Kill switch

| Hotkey | Action |
|--------|--------|
| `Ctrl+Alt+Shift+K` | Disconnect client, release all keys, exit |
| `Ctrl+Alt+Shift+P` | **Panic**: release all held keys without disconnecting |

---

## Configuration

### Command-line (server)

| Flag | Default | Description |
|------|---------|-------------|
| `--host` | `0.0.0.0` | Bind address |
| `--port` | `24800` | TCP port |
| `--edge` | `right` | Screen edge that triggers forwarding (`left/right/top/bottom/none`) |
| `--key` | *(auto-generated)* | Auth token (printed on start) |
| `--no-clipboard` | off | Disable clipboard sync |
| `--kill-hotkey` | `ctrl+alt+shift+k` | Kill switch hotkey |
| `--panic-hotkey` | `ctrl+alt+shift+p` | Panic hotkey |
| `--log-level` | `INFO` | `DEBUG/INFO/WARNING/ERROR` |
| `--config` | `pynput-share.toml` | TOML config file path |

### Command-line (client)

| Flag | Default | Description |
|------|---------|-------------|
| `--host` | *(prompted)* | Server hostname or IP |
| `--port` | `24800` | Server port |
| `--key` | *(prompted)* | Auth token from server |
| `--edge` | `left` | Return edge on client screen |
| `--no-clipboard` | off | Disable clipboard sync |
| `--log-level` | `INFO` | Log level |
| `--config` | `pynput-share.toml` | TOML config file path |

### TOML config file (`pynput-share.toml`)

CLI flags override TOML values.

```toml
[network]
server = "192.168.1.10:24800"   # client only
bind   = "0.0.0.0"              # server only
port   = 24800

[screen]
edge        = "right"           # server: trigger edge
client_edge = "left"            # client: return edge

[features]
clipboard = true

[hotkeys]
kill  = "ctrl+alt+shift+k"
panic = "ctrl+alt+shift+p"

[logging]
level = "INFO"
file  = ""    # leave empty to log to stderr only
```

---

## Platform notes

| Platform | Notes |
|----------|-------|
| **Windows** | Requires no extra setup. DPI-awareness set automatically. |
| **macOS** | Grant Accessibility permissions: *System Settings → Privacy & Security → Accessibility* |
| **Linux (X11)** | Works with default pynput backend. |
| **Linux (Wayland)** | Requires XWayland or the `libei` pynput backend. A warning is printed on start. |

---

## Security

- The session key is printed to **stdout only** — it never appears in log files
- Clipboard content is **never logged** at any level
- Auth token comparison is constant-time (`hmac.compare_digest`)
- Rate limiting blocks IPs after 3 failed auth attempts per 60 s
- The auth token input on the client uses `getpass` (no terminal echo)

---

## Running tests

```bash
pip install pytest pytest-timeout
pytest tests/ -v --timeout=30
```

Expected: **61 tests pass** (57 unit tests + 4 end-to-end smoke tests).

---

## Architecture

Both `server.py` and `client.py` are **self-contained monoliths** — no shared
runtime imports between them. All helper code (protocol, state, watchdog, edge
detection, clipboard, auth) is inlined verbatim into each file.

### Thread map (server)

| Thread | Role |
|--------|------|
| `listener` | Captures physical K/M via pynput; suppress=True during forwarding |
| `sender` | Drains outbound queue to peer socket |
| `receiver` | Reads inbound frames from peer socket |
| `heartbeat` | Sends PING every 500 ms |
| `edge` | Polls cursor position; triggers screen-edge transition |
| `clipboard` | Polls clipboard every 500 ms; syncs changes |
| `inbound` | Dispatches PONG/PING/KILL/CLIPBOARD/LEAVE_SCREEN |
| `watchdog` | 100 ms health loop; triggers disconnect/release/restart |
| `kill_switch` | Independent hotkey listener (cannot be blocked by main threads) |

### Thread map (client)

| Thread | Role |
|--------|------|
| `receiver` | Reads inbound frames from server |
| `injector` | Injects K/M events via pynput; feedback-loop filter |
| `sender` | Drains outbound queue to server |
| `heartbeat` | Sends PING every 500 ms |
| `edge` | Polls cursor; sends LEAVE_SCREEN on return edge |
| `clipboard` | Polls and syncs clipboard |
| `watchdog` | Health loop |
| `kill_switch` | Independent hotkey listener |

### Reconnect (client)

Exponential backoff: 1 → 2 → 4 → 8 → 16 → 30 s (±20 % jitter).
A 2 s probationary window prevents flapping: if the connection drops within
2 s of connecting, the backoff index advances.
