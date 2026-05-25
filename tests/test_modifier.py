from _input import build_modifier_snapshot, reconcile_modifiers
from unittest.mock import MagicMock, patch


def test_build_modifier_snapshot_returns_dict():
    k_ctrl = MagicMock()
    k_ctrl._modifiers = set()
    snap = build_modifier_snapshot(k_ctrl)
    assert "pressed" in snap
    assert isinstance(snap["pressed"], list)


def test_build_modifier_snapshot_no_modifiers_empty():
    k_ctrl = MagicMock()
    k_ctrl._modifiers = set()
    snap = build_modifier_snapshot(k_ctrl)
    assert snap["pressed"] == []


def test_reconcile_modifiers_no_op_when_matching():
    k_ctrl = MagicMock()
    k_ctrl._modifiers = set()
    reconcile_modifiers({"pressed": []}, k_ctrl)
    k_ctrl.press.assert_not_called()
    k_ctrl.release.assert_not_called()


def test_reconcile_modifiers_tolerates_exceptions():
    k_ctrl = MagicMock()
    k_ctrl.press.side_effect = Exception("pynput error")
    k_ctrl._modifiers = set()
    reconcile_modifiers({"pressed": ["shift"]}, k_ctrl)  # must not raise
