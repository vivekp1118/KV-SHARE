import time
import pytest
from unittest.mock import MagicMock
from _watchdog import check_health, HealthAction
from _state import SessionState


def _state_with_peer():
    s = SessionState()
    s.remote_healthy = True
    s.peer_socket = MagicMock()
    s.last_pong_received = time.monotonic()
    s.last_listener_event = time.monotonic()
    s.sender_last_progress = time.monotonic()
    return s


def test_healthy_state_no_action():
    s = _state_with_peer()
    actions = check_health(s)
    assert HealthAction.DISCONNECT not in actions
    assert HealthAction.RELEASE_ALL not in actions
    assert HealthAction.CLEAR_SUPPRESSION not in actions


def test_stale_pong_triggers_disconnect():
    s = _state_with_peer()
    s.last_pong_received = time.monotonic() - 2.0
    actions = check_health(s)
    assert HealthAction.DISCONNECT in actions


def test_stale_sender_triggers_disconnect():
    s = _state_with_peer()
    s.sender_last_progress = time.monotonic() - 1.0
    actions = check_health(s)
    assert HealthAction.DISCONNECT in actions


def test_full_outbound_triggers_disconnect():
    s = _state_with_peer()
    from _state import OUTBOUND_MAXSIZE
    for i in range(OUTBOUND_MAXSIZE):
        try:
            s.outbound.put_nowait({"t": "MOUSE_MOVE"})
        except Exception:
            break
    actions = check_health(s)
    assert HealthAction.DISCONNECT in actions


def test_suppression_with_unhealthy_peer_clears():
    s = SessionState()
    s.suppression_active = True
    s.remote_healthy = False
    actions = check_health(s)
    assert HealthAction.CLEAR_SUPPRESSION in actions


def test_held_keys_without_peer_releases():
    s = SessionState()
    s.held_keys = {"a"}
    s.peer_socket = None
    actions = check_health(s)
    assert HealthAction.RELEASE_ALL in actions
