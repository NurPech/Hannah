"""Short chime that announces a proactive question (#587)."""

from __future__ import annotations

import logging
import time
from typing import Callable

log = logging.getLogger(__name__)

ASSET_ID = "ask"
_PLAYBACK_TIMEOUT_S = 3.0


class AskChime:
    def __init__(
        self,
        play_asset_fn: Callable[[str, str], None],
        reset_playback_done_fn: Callable[[str], None],
        wait_playback_done_fn: Callable[[str, float], bool],
        end_wait_fn: Callable[[str], None],
        is_busy_fn: Callable[[str], bool],
        mark_busy_fn: Callable[[str], None],
        clear_busy_fn: Callable[[str], None],
        is_dnd_fn: Callable[[str], bool],
    ):
        self._play_asset = play_asset_fn
        self._reset_playback_done = reset_playback_done_fn
        self._wait_playback_done = wait_playback_done_fn
        self._end_wait = end_wait_fn
        self._is_busy = is_busy_fn
        self._mark_busy = mark_busy_fn
        self._clear_busy = clear_busy_fn
        self._is_dnd = is_dnd_fn

    def play(self, targets: list[str]) -> None:
        """Plays the chime on all targets and blocks until it has finished.

        Satellites that would not speak the question anyway (busy or DND) are
        left out. The question has to follow in any case, so a missing
        acknowledgement only costs the timeout.
        """
        chiming = [t for t in targets if not self._is_busy(t) and not self._is_dnd(t)]
        for target in chiming:
            self._mark_busy(target)
            self._reset_playback_done(target)
            self._play_asset(target, ASSET_ID)
        deadline = time.monotonic() + _PLAYBACK_TIMEOUT_S
        for target in chiming:
            if not self._wait_playback_done(target, max(0.0, deadline - time.monotonic())):
                log.warning(f"[ask] Kein playback_done für den Gong von '{target}' erhalten.")
            self._clear_busy(target)

    def on_play_result(self, device: str, asset_id: str, ok: bool) -> None:
        """A satellite that cannot play the chime will never send playback_done."""
        if asset_id == ASSET_ID and not ok:
            self._end_wait(device)
