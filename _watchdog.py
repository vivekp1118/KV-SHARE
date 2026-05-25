# _watchdog.py
# Watchdog health checker: reads SessionState, returns required actions.
# INLINED into server.py and client.py — never imported at runtime.
from __future__ import annotations

import enum
import time
import threading
import logging

log = logging.getLogger(__name__)

PONG_TIMEOUT         = 1.0   # seconds
SENDER_TIMEOUT       = 0.5   # seconds
LISTENER_TIMEOUT     = 2.0   # seconds
WATCHDOG_INTERVAL    = 0.1   # seconds


class HealthAction(enum.Flag):
    NONE              = 0
    DISCONNECT        = enum.auto()
    RELEASE_ALL       = enum.auto()
    CLEAR_SUPPRESSION = enum.auto()
    RESTART_LISTENER  = enum.auto()


def check_health(state) -> HealthAction:
    """Read state (with brief lock) and return required actions. Never writes state."""
    actions = HealthAction.NONE
    now = time.monotonic()

    with state.lock:
        healthy       = state.remote_healthy
        peer          = state.peer_socket
        last_pong     = state.last_pong_received
        last_listener = state.last_listener_event
        last_sender   = state.sender_last_progress
        q_full        = state.outbound.full()
        suppression   = state.suppression_active
        has_held      = bool(state.held_keys or state.held_buttons)

    if peer is not None and healthy:
        if now - last_pong > PONG_TIMEOUT:
            log.warning("Watchdog: pong timeout (%.1fs)", now - last_pong)
            actions |= HealthAction.DISCONNECT
        if now - last_sender > SENDER_TIMEOUT:
            log.warning("Watchdog: sender stalled (%.1fs)", now - last_sender)
            actions |= HealthAction.DISCONNECT
        if q_full:
            log.warning("Watchdog: outbound queue full")
            actions |= HealthAction.DISCONNECT

    if peer is not None and healthy and now - last_listener > LISTENER_TIMEOUT:
        log.warning("Watchdog: listener stalled (%.1fs)", now - last_listener)
        actions |= HealthAction.RESTART_LISTENER

    if suppression and not healthy:
        actions |= HealthAction.CLEAR_SUPPRESSION

    if has_held and peer is None:
        actions |= HealthAction.RELEASE_ALL

    return actions


def run_watchdog(state, disconnect_fn, release_fn, clear_suppression_fn,
                 restart_listener_fn, stop_event: threading.Event) -> None:
    """Watchdog loop. Runs on its own daemon thread."""
    log.debug("Watchdog started")
    while not stop_event.is_set():
        try:
            actions = check_health(state)
            if HealthAction.DISCONNECT in actions:
                disconnect_fn()
            if HealthAction.RELEASE_ALL in actions:
                release_fn()
            if HealthAction.CLEAR_SUPPRESSION in actions:
                clear_suppression_fn()
            if HealthAction.RESTART_LISTENER in actions:
                restart_listener_fn()
        except Exception as e:
            log.error("Watchdog iteration error: %s", e)
        stop_event.wait(WATCHDOG_INTERVAL)
    log.debug("Watchdog stopped")
