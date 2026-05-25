# _input.py
# Input-layer helpers: held-key tracking, injection feedback-loop filter, modifier snapshot.
# INLINED into server.py and client.py — never imported at runtime.
from __future__ import annotations

import time
import threading

# ── Held-key tracking ─────────────────────────────────────────────────────────

def track_key_down(state, key) -> None:
    state.held_keys.add(key)


def track_key_up(state, key) -> None:
    state.held_keys.discard(key)


def track_button_down(state, button) -> None:
    state.held_buttons.add(button)


def track_button_up(state, button) -> None:
    state.held_buttons.discard(button)


def release_all_held(state, k_ctrl, m_ctrl) -> None:
    """Release every key and button in the held sets. Safe to call on any disconnect/kill path."""
    for key in list(state.held_keys):
        try:
            k_ctrl.release(key)
        except Exception:
            pass
    state.held_keys.clear()

    for btn in list(state.held_buttons):
        try:
            m_ctrl.release(btn)
        except Exception:
            pass
    state.held_buttons.clear()


# ── Injection feedback-loop filter ────────────────────────────────────────────
# Injected events re-enter the pynput listener on the same machine.
# We tag each injection with (vk, ts_ms) and filter in the listener.

_FEEDBACK_WINDOW_MS = 50
_recently_injected: dict[tuple, float] = {}
_fi_lock = threading.Lock()


def mark_injected(vk: int) -> None:
    ts_ms = int(time.monotonic() * 1000)
    with _fi_lock:
        _recently_injected[(vk, ts_ms)] = time.monotonic()
        _prune_injected()


def is_injected(vk: int) -> bool:
    now_ms = int(time.monotonic() * 1000)
    with _fi_lock:
        _prune_injected()
        for offset in range(-_FEEDBACK_WINDOW_MS, _FEEDBACK_WINDOW_MS + 1):
            if (vk, now_ms + offset) in _recently_injected:
                return True
    return False


def _prune_injected() -> None:
    cutoff = time.monotonic() - (_FEEDBACK_WINDOW_MS / 500)
    expired = [k for k, v in _recently_injected.items() if v < cutoff]
    for k in expired:
        del _recently_injected[k]


# ── Modifier snapshot ─────────────────────────────────────────────────────────

def build_modifier_snapshot(k_ctrl) -> dict:
    """Capture current modifier state from pynput keyboard controller."""
    try:
        pressed = set()
        if hasattr(k_ctrl, '_modifiers'):
            pressed = {str(k) for k in k_ctrl._modifiers}
        return {"pressed": list(pressed)}
    except Exception:
        return {"pressed": []}


def reconcile_modifiers(snapshot: dict, k_ctrl) -> None:
    """Inject KEY_DOWN/UP to make local modifier state match snapshot."""
    try:
        from pynput.keyboard import Key
        desired = set(snapshot.get("pressed", []))
        current = set()
        if hasattr(k_ctrl, '_modifiers'):
            current = {str(k) for k in k_ctrl._modifiers}

        to_press   = desired - current
        to_release = current - desired

        for name in to_release:
            try:
                k_ctrl.release(getattr(Key, name.replace("Key.", ""), None) or name)
            except Exception:
                pass
        for name in to_press:
            try:
                k_ctrl.press(getattr(Key, name.replace("Key.", ""), None) or name)
            except Exception:
                pass
    except Exception:
        pass
