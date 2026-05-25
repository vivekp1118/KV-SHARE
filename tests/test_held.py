import pytest
from unittest.mock import MagicMock
from _input import (release_all_held, track_key_down, track_key_up,
                    track_button_down, track_button_up)
from _state import SessionState


def _make_controller():
    ctrl = MagicMock()
    ctrl.press = MagicMock()
    ctrl.release = MagicMock()
    return ctrl


def test_track_key_down_adds_to_held():
    s = SessionState()
    track_key_down(s, "a")
    assert "a" in s.held_keys


def test_track_key_up_removes_from_held():
    s = SessionState()
    track_key_down(s, "a")
    track_key_up(s, "a")
    assert "a" not in s.held_keys


def test_track_key_up_missing_key_no_error():
    s = SessionState()
    track_key_up(s, "z")  # not in held; should not raise


def test_track_button_down_adds():
    s = SessionState()
    track_button_down(s, "left")
    assert "left" in s.held_buttons


def test_track_button_up_removes():
    s = SessionState()
    track_button_down(s, "left")
    track_button_up(s, "left")
    assert "left" not in s.held_buttons


def test_release_all_held_calls_controller():
    s = SessionState()
    k_ctrl = _make_controller()
    m_ctrl = _make_controller()
    s.held_keys = {"a", "shift"}
    s.held_buttons = {"left"}
    release_all_held(s, k_ctrl, m_ctrl)
    assert k_ctrl.release.call_count == 2
    assert m_ctrl.release.call_count == 1
    assert len(s.held_keys) == 0
    assert len(s.held_buttons) == 0


def test_release_all_held_tolerates_controller_error():
    s = SessionState()
    k_ctrl = MagicMock()
    k_ctrl.release.side_effect = Exception("controller error")
    m_ctrl = MagicMock()
    s.held_keys = {"a"}
    release_all_held(s, k_ctrl, m_ctrl)  # must not raise
    assert len(s.held_keys) == 0  # still cleared
