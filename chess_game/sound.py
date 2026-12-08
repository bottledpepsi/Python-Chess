"""Sound effect playback, with structured logging instead of print()."""
from __future__ import annotations

from collections.abc import Callable

import pygame

from chess_game.log import get_logger


class SoundManager:
    # Class-level default so instances created via SoundManager.__new__()
    # (bypassing __init__, as some tests do) still have a sane value.
    muted = False

    def __init__(self, resource_path_fn: Callable[[str], str]) -> None:
        self._sounds: dict[str, pygame.mixer.Sound] = {}
        self.audio_enabled = False
        # User-facing mute toggle (Preferences → Sound Effects), distinct
        # from audio_enabled (whether the mixer/device is actually
        # available at all). Muting is a silent no-op in play(), not a
        # mixer teardown, so toggling it back on doesn't need to reload
        # or reinitialise anything.
        self.muted = False
        logger = get_logger()

        if not pygame.mixer.get_init():
            try:
                pygame.mixer.init()
                self.audio_enabled = True
                logger.info("Pygame mixer initialized successfully.")
            except pygame.error:
                logger.exception("Failed to initialize pygame.mixer; running without audio.")
                return
        else:
            self.audio_enabled = True

        sound_assets = (
            ('move', resource_path_fn('data/sounds/move.ogg')),
            ('capture', resource_path_fn('data/sounds/capture.ogg')),
        )

        for name, path in sound_assets:
            try:
                s = pygame.mixer.Sound(path)
                s.set_volume(0.6)
                self._sounds[name] = s
                logger.info("Loaded sound asset: %r from %s", name, path)
            except (pygame.error, FileNotFoundError):
                logger.exception("Could not load sound file %r at %s", name, path)

        if not self._sounds:
            logger.warning("No sound assets were loaded. System will remain silent.")

    def set_muted(self, muted: bool) -> None:
        self.muted = muted

    def play(self, name: str) -> None:
        if not self.audio_enabled or self.muted:
            return
        s = self._sounds.get(name)
        if s:
            try:
                s.play()
            except pygame.error:
                get_logger().exception("Error playing sound %r", name)

    def play_for_move_result(self, result: str, *, is_check: bool = False,
                              is_game_over: bool = False) -> None:
        """Play the cue for a completed move.

        Audio cues for check, checkmate, and draw should be distinct
        from plain move/capture sounds. No dedicated check/checkmate/draw
        .ogg assets exist in data/sounds/ (only move.ogg and capture.ogg) —
        adding new asset files wasn't authorized by the remediation brief
        ("no new runtime dependencies... flag and ask first"), so this
        approximates the cue by playing the existing capture sound once
        for game-ending moves and for check, which is still audibly
        distinct from a plain quiet move. Replace with dedicated
        check.ogg/checkmate.ogg/draw.ogg assets (and, if desired, a true
        double-strike via a queued channel) when available.
        """
        if is_game_over:
            self.play('capture')
            return
        if is_check:
            self.play('capture')
            return
        if result in ('capture', 'en_passant'):
            self.play('capture')
        elif result == 'move':
            self.play('move')
