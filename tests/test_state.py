import queue
import time
import pytest
from _state import SessionState, OUTBOUND_MAXSIZE, INBOUND_MAXSIZE


def test_session_state_initial_remote_healthy_false():
    s = SessionState()
    assert s.remote_healthy is False


def test_session_state_queues_bounded():
    s = SessionState()
    assert s.outbound.maxsize == OUTBOUND_MAXSIZE
    assert s.inbound.maxsize == INBOUND_MAXSIZE


def test_session_state_held_sets_empty():
    s = SessionState()
    assert len(s.held_keys) == 0
    assert len(s.held_buttons) == 0


def test_next_event_id_increments():
    s = SessionState()
    a = s.next_event_id()
    b = s.next_event_id()
    assert b == a + 1


def test_next_event_id_thread_safe():
    import threading
    s = SessionState()
    results = []
    def worker():
        for _ in range(100):
            results.append(s.next_event_id())
    threads = [threading.Thread(target=worker) for _ in range(10)]
    for t in threads: t.start()
    for t in threads: t.join()
    assert len(results) == len(set(results))  # all unique


def test_outbound_put_nowait_drops_mouse_move_on_full():
    s = SessionState()
    for i in range(OUTBOUND_MAXSIZE):
        s.outbound_put({"t": "MOUSE_MOVE", "x_norm": 0.1, "y_norm": 0.1, "event_id": i, "ts": 0.0})
    # Should not raise; oldest mouse move dropped to make room
    s.outbound_put({"t": "MOUSE_MOVE", "x_norm": 0.9, "y_norm": 0.9, "event_id": 9999, "ts": 0.0})
    assert s.outbound.qsize() == OUTBOUND_MAXSIZE


def test_outbound_put_nowait_never_drops_key_events():
    s = SessionState()
    for i in range(OUTBOUND_MAXSIZE):
        s.outbound_put({"t": "MOUSE_MOVE", "x_norm": 0.0, "y_norm": 0.0, "event_id": i, "ts": 0.0})
    s.outbound_put({"t": "KEY_DOWN", "vk": 65, "scancode": 30, "char": "a",
                    "modifiers_snapshot": {}, "event_id": 9999, "ts": 0.0})
    items = []
    while not s.outbound.empty():
        items.append(s.outbound.get_nowait())
    assert any(i["t"] == "KEY_DOWN" for i in items)
