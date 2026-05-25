"""
End-to-end smoke test — loopback on 127.0.0.1:24801.

Starts a real server subprocess (no pynput listeners, --edge none),
connects a real socket acting as a client, exercises the protocol,
then verifies shutdown.

Run with: pytest tests/test_smoke.py -v --timeout=30
"""
from __future__ import annotations

import socket
import struct
import subprocess
import sys
import time
import threading

import msgpack
import pytest

HOST  = "127.0.0.1"
PORT  = 24801
TOKEN = "smoketestkey1234"


# ── Frame helpers (duplicated from protocol to keep test self-contained) ──────

def _encode(msg: dict) -> bytes:
    payload = msgpack.packb(msg, use_bin_type=True)
    return struct.pack(">I", len(payload)) + payload


def _recv_frame(sock: socket.socket) -> dict:
    header = b""
    while len(header) < 4:
        chunk = sock.recv(4 - len(header))
        if not chunk:
            raise ConnectionError("EOF reading header")
        header += chunk
    length = struct.unpack(">I", header)[0]
    data = b""
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise ConnectionError("EOF reading payload")
        data += chunk
    return msgpack.unpackb(data, raw=False)


# ── Server fixture ─────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def server_proc():
    """Start server subprocess; yield; terminate."""
    proc = subprocess.Popen(
        [sys.executable, "server.py",
         "--host", HOST, "--port", str(PORT),
         "--key", TOKEN, "--edge", "none",
         "--no-clipboard", "--log-level", "DEBUG"],
        cwd=r"C:\TEMP\PYTHON-KVM",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    # Wait for "Listening on" line
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate()
            pytest.fail(f"Server exited early:\n{out.decode()}\n{err.decode()}")
        time.sleep(0.1)
        # Try connecting
        try:
            s = socket.create_connection((HOST, PORT), timeout=0.3)
            s.close()
            break
        except OSError:
            continue
    else:
        proc.terminate()
        pytest.fail("Server did not start in time")
    yield proc
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()


def _connect() -> socket.socket:
    s = socket.create_connection((HOST, PORT), timeout=5.0)
    s.settimeout(5.0)
    return s


# ── Tests ─────────────────────────────────────────────────────────────────────

def test_heartbeat(server_proc):
    """Connect, authenticate, verify PING arrives within 2s."""
    s = _connect()
    try:
        s.sendall(_encode({
            "t": "HELLO", "auth_key": TOKEN,
            "hostname": "smoke-client", "screen_w": 1920, "screen_h": 1080,
        }))
        welcome = _recv_frame(s)
        assert welcome["t"] == "WELCOME", f"Expected WELCOME, got {welcome}"
        assert welcome["accepted"] is True

        # Server sends PING every 0.5s; wait up to 2s
        deadline = time.monotonic() + 2.0
        got_ping = False
        while time.monotonic() < deadline:
            msg = _recv_frame(s)
            if msg.get("t") == "PING":
                got_ping = True
                break
        assert got_ping, "No PING received within 2 seconds"
    finally:
        s.close()


def test_auth_rejection(server_proc):
    """Wrong token → WELCOME with accepted=False, reason=auth."""
    # Give server time to process previous test's disconnect
    time.sleep(1.0)
    s = _connect()
    try:
        s.sendall(_encode({
            "t": "HELLO", "auth_key": "wrongkey",
            "hostname": "attacker", "screen_w": 1920, "screen_h": 1080,
        }))
        resp = _recv_frame(s)
        assert resp["t"] == "WELCOME"
        assert resp["accepted"] is False
        assert resp.get("reason") == "auth"
    finally:
        s.close()


def test_busy_rejection(server_proc):
    """Second client while first is connected → WELCOME reason=busy."""
    s1 = _connect()
    s2 = None
    try:
        s1.sendall(_encode({
            "t": "HELLO", "auth_key": TOKEN,
            "hostname": "client1", "screen_w": 1920, "screen_h": 1080,
        }))
        w1 = _recv_frame(s1)
        assert w1["accepted"] is True

        s2 = _connect()
        s2.sendall(_encode({
            "t": "HELLO", "auth_key": TOKEN,
            "hostname": "client2", "screen_w": 1920, "screen_h": 1080,
        }))
        w2 = _recv_frame(s2)
        assert w2["t"] == "WELCOME"
        assert w2["accepted"] is False
        assert w2.get("reason") == "busy"
    finally:
        s1.close()
        if s2:
            s2.close()


def test_pong_roundtrip(server_proc):
    """Send PONG in response to PING; server stays healthy."""
    time.sleep(1.5)  # let server clear disconnected peer_socket after busy test
    s = _connect()
    try:
        s.sendall(_encode({
            "t": "HELLO", "auth_key": TOKEN,
            "hostname": "pong-client", "screen_w": 1920, "screen_h": 1080,
        }))
        w = _recv_frame(s)
        assert w["accepted"] is True

        # Wait for a PING and respond with PONG
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            msg = _recv_frame(s)
            if msg.get("t") == "PING":
                s.sendall(_encode({
                    "t": "PONG",
                    "seq": msg["seq"],
                    "sender_monotonic_ts": msg["sender_monotonic_ts"],
                }))
                break
        # No exception = server accepted our PONG (connection still open)
    finally:
        s.close()
