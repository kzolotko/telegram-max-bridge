"""Shared mutable state for bridge pause/resume control."""

import time
from datetime import datetime, timezone


class BridgeState:
    """Tracks global and per-bridge pause flags.

    All methods are synchronous — no locks needed since we run
    on a single-threaded asyncio event loop.
    """

    def __init__(self):
        self.last_confirmation: dict[str, datetime] = {}
        self._paused_global: bool = False
        self._paused_bridges: set[str] = set()
        self._global_resumed_at = 0.0
        self._bridge_resumed_at: dict[str, float] = {}

    @property
    def is_globally_paused(self) -> bool:
        return self._paused_global

    def get_paused_bridges(self) -> set[str]:
        return set(self._paused_bridges)

    def should_forward(self, bridge_name: str) -> bool:
        return not self._paused_global and bridge_name not in self._paused_bridges

    def pause_global(self):
        self._paused_global = True

    def resume_global(self):
        now = time.time()
        if self._paused_global:
            self._global_resumed_at = now
        for name in self._paused_bridges:
            self._bridge_resumed_at[name] = now
        self._paused_global = False
        self._paused_bridges.clear()

    def pause_bridge(self, name: str):
        self._paused_bridges.add(name)

    def resume_bridge(self, name: str):
        if name in self._paused_bridges:
            self._bridge_resumed_at[name] = time.time()
        self._paused_bridges.discard(name)

    def last_resume(self, name: str) -> float:
        return max(self._global_resumed_at, self._bridge_resumed_at.get(name, 0.0))

    def record_confirmation(self, direction: str):
        self.last_confirmation[direction] = datetime.now(timezone.utc)
