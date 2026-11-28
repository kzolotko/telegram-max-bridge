import logging
from collections import OrderedDict

log = logging.getLogger("bridge.mirror_tracker")

# Keep at most this many mirror IDs per direction.
# At ~1 msg/sec this covers ~2.7 hours, more than enough for echo detection.
MAX_SIZE = 10_000


class MirrorTracker:
    """In-memory LRU set of recently sent mirror message IDs."""

    def __init__(self):
        # OrderedDict gives us O(1) insertion-order eviction.
        # Values are unused (always True) — we only care about key membership.
        self._tg: OrderedDict[tuple, bool] = OrderedDict()
        self._max: OrderedDict[tuple, bool] = OrderedDict()
        # Reaction mirrors: "(msg_id, emoji_or_empty)" pairs
        # Used to suppress echo when the bridge sets a reaction on one side
        # and gets notified about it on the same side.
        self._tg_reactions: OrderedDict[tuple, bool] = OrderedDict()
        self._max_reactions: OrderedDict[tuple, bool] = OrderedDict()

    # ── mark sent ─────────────────────────────────────────────────────────────

    def mark_tg(self, chat_id: int, account_id: int, msg_id: int):
        """Called after the bridge sends a mirror message to Telegram."""
        self._tg[(chat_id, account_id, msg_id)] = True
        if len(self._tg) > MAX_SIZE:
            # Evict oldest 10%
            for _ in range(MAX_SIZE // 10):
                self._tg.popitem(last=False)
        log.debug("mark_tg: %s  (tracked=%d)", msg_id, len(self._tg))

    def mark_max(self, chat_id: int, msg_id: str):
        """Called after the bridge sends a mirror message to MAX."""
        self._max[(chat_id, msg_id)] = True
        if len(self._max) > MAX_SIZE:
            for _ in range(MAX_SIZE // 10):
                self._max.popitem(last=False)
        log.debug("mark_max: %r  (tracked=%d)", msg_id, len(self._max))

    # ── check ─────────────────────────────────────────────────────────────────

    def is_tg_mirror(self, chat_id: int, account_id: int, msg_id: int) -> bool:
        """Returns True if this TG message ID was sent by the bridge."""
        result = (chat_id, account_id, msg_id) in self._tg
        log.debug("is_tg_mirror(%s) -> %s  (tracked=%d)", msg_id, result, len(self._tg))
        return result

    def is_max_mirror(self, chat_id: int, msg_id: str) -> bool:
        """Returns True if this MAX message ID was sent by the bridge."""
        result = (chat_id, msg_id) in self._max
        log.debug("is_max_mirror(%r) -> %s  (tracked=%d)", msg_id, result, len(self._max))
        return result

    # ── Reaction mirrors ──────────────────────────────────────────────────────

    def mark_tg_reaction(self, chat_id: int, account_id: int, msg_id: int, emoji: str | None):
        """Mark that the bridge just set this reaction on a TG message."""
        key = (chat_id, account_id, msg_id, emoji or "")
        self._tg_reactions[key] = True
        if len(self._tg_reactions) > MAX_SIZE:
            for _ in range(MAX_SIZE // 10):
                self._tg_reactions.popitem(last=False)

    def mark_max_reaction(self, chat_id: int, account_id: int, msg_id: str, emoji: str | None):
        """Mark that the bridge just set this reaction on a MAX message."""
        key = (chat_id, account_id, msg_id, emoji or "")
        self._max_reactions[key] = True
        if len(self._max_reactions) > MAX_SIZE:
            for _ in range(MAX_SIZE // 10):
                self._max_reactions.popitem(last=False)

    def is_tg_reaction_mirror(self, chat_id: int, account_id: int, msg_id: int, emoji: str | None) -> bool:
        """Returns True if this TG reaction was set by the bridge (suppress echo)."""
        key = (chat_id, account_id, msg_id, emoji or "")
        result = key in self._tg_reactions
        if result:
            # Consume — reaction echoes fire once, then we stop suppressing
            del self._tg_reactions[key]
        return result

    def is_max_reaction_mirror(self, chat_id: int, account_id: int, msg_id: str, emoji: str | None) -> bool:
        """Returns True if this MAX reaction was set by the bridge (suppress echo)."""
        key = (chat_id, account_id, msg_id, emoji or "")
        result = key in self._max_reactions
        if result:
            del self._max_reactions[key]
        return result
