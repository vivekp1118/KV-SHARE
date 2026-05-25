from __future__ import annotations

import io
import struct
import pytest
import msgpack


class MockSocket:
    """In-memory socket replacement for protocol tests."""

    def __init__(self, recv_data: bytes = b""):
        self._recv_buf = io.BytesIO(recv_data)
        self._send_buf = io.BytesIO()
        self.closed = False
        self.timeout_val = None

    def settimeout(self, t):
        # Stored for introspection; recv() always returns immediately in this mock.
        self.timeout_val = t

    def recv(self, n: int) -> bytes:
        chunk = self._recv_buf.read(n)
        return chunk  # returns b"" on EOF (simulates server close)

    def sendall(self, data: bytes):
        if self.closed:
            raise OSError("Socket closed")
        self._send_buf.write(data)

    def close(self):
        self.closed = True

    def sent_frames(self) -> list[dict]:
        """Decode all frames written via sendall()."""
        self._send_buf.seek(0)
        frames = []
        raw = self._send_buf.read()
        offset = 0
        while offset + 4 <= len(raw):
            length = struct.unpack(">I", raw[offset:offset + 4])[0]
            offset += 4
            payload = raw[offset:offset + length]
            offset += length
            frames.append(msgpack.unpackb(payload, raw=False))
        return frames


def make_frame(msg: dict) -> bytes:
    payload = msgpack.packb(msg, use_bin_type=True)
    return struct.pack(">I", len(payload)) + payload


@pytest.fixture
def mock_socket():
    return MockSocket()


@pytest.fixture
def loaded_socket():
    """Return a factory: loaded_socket(list_of_dicts) -> MockSocket with those frames pre-loaded."""
    def _factory(messages: list[dict]) -> MockSocket:
        buf = b""
        for msg in messages:
            buf += make_frame(msg)
        return MockSocket(recv_data=buf)
    return _factory
