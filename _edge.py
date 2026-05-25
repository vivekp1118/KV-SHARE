# _edge.py
# Screen-edge detection: dwell timer + push-through.
# INLINED into server.py and client.py — never imported at runtime.
from __future__ import annotations

import enum
import time

DWELL_MS       = 150    # ms cursor must sit at edge
PUSH_PX        = 50     # cumulative delta px to trigger push-through
PUSH_WINDOW_MS = 50     # time window for push-through accumulation


class Edge(enum.Enum):
    LEFT   = "left"
    RIGHT  = "right"
    TOP    = "top"
    BOTTOM = "bottom"
    NONE   = "none"


class EdgeDetector:
    def __init__(self, edge: Edge, screen_w: int, screen_h: int):
        self.edge     = edge
        self.screen_w = screen_w
        self.screen_h = screen_h
        self._at_edge_since: float | None = None
        self._push_accum:    float = 0.0
        self._push_since:    float = 0.0
        self._fired:         bool  = False

    def _on_edge(self, x: int, y: int) -> bool:
        if self.edge == Edge.RIGHT:  return x >= self.screen_w - 1
        if self.edge == Edge.LEFT:   return x <= 0
        if self.edge == Edge.TOP:    return y <= 0
        if self.edge == Edge.BOTTOM: return y >= self.screen_h - 1
        return False

    def update(self, x: int, y: int, dx: float = 0.0, dt: float = 0.0) -> None:
        now = time.monotonic()
        if not self._on_edge(x, y):
            self._at_edge_since = None
            self._push_accum    = 0.0
            return

        # Dwell
        if self._at_edge_since is None:
            self._at_edge_since = now

        # Push-through accumulation
        if dx and dt:
            if now - self._push_since > PUSH_WINDOW_MS / 1000:
                self._push_accum = 0.0
                self._push_since = now
            self._push_accum += abs(dx)

    def should_transition(self) -> bool:
        if self._fired:
            return False
        if self.edge == Edge.NONE:
            return False
        now = time.monotonic()
        if self._at_edge_since and (now - self._at_edge_since) * 1000 >= DWELL_MS:
            self._fired = True
            return True
        if self._push_accum >= PUSH_PX:
            self._fired = True
            return True
        return False

    def reset(self) -> None:
        self._at_edge_since = None
        self._push_accum    = 0.0
        self._fired         = False

    def entry_coords(self, x: int, y: int) -> tuple[float, float]:
        """Return normalized (entry_x_norm, entry_y_norm) for the PEER screen."""
        y_norm = y / self.screen_h if self.screen_h else 0.5
        if self.edge == Edge.RIGHT:   return (0.0, y_norm)
        if self.edge == Edge.LEFT:    return (1.0, y_norm)
        x_norm = x / self.screen_w if self.screen_w else 0.5
        if self.edge == Edge.TOP:     return (x_norm, 1.0)
        if self.edge == Edge.BOTTOM:  return (x_norm, 0.0)
        return (0.5, 0.5)
