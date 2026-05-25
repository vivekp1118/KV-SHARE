import time
import pytest
from _edge import EdgeDetector, Edge


def test_right_edge_no_fire_mid_screen():
    det = EdgeDetector(edge=Edge.RIGHT, screen_w=1920, screen_h=1080)
    det.update(960, 540)
    assert not det.should_transition()


def test_right_edge_fires_after_dwell():
    det = EdgeDetector(edge=Edge.RIGHT, screen_w=1920, screen_h=1080)
    det.update(1919, 540)
    time.sleep(0.16)  # 160 ms > 150 ms dwell
    det.update(1919, 540)
    assert det.should_transition()


def test_right_edge_no_fire_before_dwell():
    det = EdgeDetector(edge=Edge.RIGHT, screen_w=1920, screen_h=1080)
    det.update(1919, 540)
    time.sleep(0.05)
    det.update(1919, 540)
    assert not det.should_transition()


def test_push_through_fires_on_large_delta():
    det = EdgeDetector(edge=Edge.RIGHT, screen_w=1920, screen_h=1080)
    det.update(1860, 540)
    det.update(1919, 540, dx=60, dt=0.04)
    assert det.should_transition()


def test_none_edge_never_fires():
    det = EdgeDetector(edge=Edge.NONE, screen_w=1920, screen_h=1080)
    det.update(1919, 540)
    time.sleep(0.2)
    det.update(1919, 540)
    assert not det.should_transition()


def test_transition_resets_detector():
    det = EdgeDetector(edge=Edge.RIGHT, screen_w=1920, screen_h=1080)
    det.update(1919, 540)
    time.sleep(0.16)
    det.update(1919, 540)
    assert det.should_transition()
    det.reset()
    assert not det.should_transition()


def test_entry_coords_mirror_right_to_left():
    det = EdgeDetector(edge=Edge.RIGHT, screen_w=1920, screen_h=1080)
    entry_x, entry_y = det.entry_coords(1919, 540)
    assert entry_x == pytest.approx(0.0, abs=0.01)
    assert entry_y == pytest.approx(0.5, abs=0.01)
