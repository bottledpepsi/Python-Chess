"""Board annotation arrow rendering, ported verbatim from main.py with the
board_flipped global swapped for an explicit parameter.
"""
from __future__ import annotations

import math
from typing import Any

import pygame

from chess_game.layout import arrow_path
from chess_game.render.aa import aa_polygon
from chess_game.theme import (
    ARROW_HEAD_SIZE,
    ARROW_THEMES,
    ARROW_WIDTH,
    BOARD_PX,
    BOARD_X,
    BOARD_Y,
)


def _draw_arrow(surface: pygame.Surface, start: tuple[int, int], end: tuple[int, int],
                color: Any, width: int = ARROW_WIDTH, head_size: int = ARROW_HEAD_SIZE) -> None:
    sx, sy = start
    ex, ey = end
    dx = ex - sx
    dy = ey - sy
    dist = math.hypot(dx, dy)
    if dist < 1:
        return

    nx = dx / dist
    ny = dy / dist
    perp_x = -ny
    perp_y = nx
    head_dx = nx * head_size
    head_dy = ny * head_size
    tip = (ex, ey)
    base = (ex - head_dx, ey - head_dy)

    half_w = width / 2
    p1 = (sx + perp_x * half_w, sy + perp_y * half_w)
    p2 = (base[0] + perp_x * half_w, base[1] + perp_y * half_w)
    p3 = (base[0] - perp_x * half_w, base[1] - perp_y * half_w)
    p4 = (sx - perp_x * half_w, sy - perp_y * half_w)

    wing1 = (base[0] + perp_x * head_size * 0.55,
             base[1] + perp_y * head_size * 0.55)
    wing2 = (base[0] - perp_x * head_size * 0.55,
             base[1] - perp_y * head_size * 0.55)

    aa_polygon(surface, color, [p1, p2, p3, p4])
    aa_polygon(surface, color, [tip, wing1, wing2])


def _draw_polyline_arrow(surface: pygame.Surface, points: list[tuple[int, int]], color: Any,
                         width: int = ARROW_WIDTH, head_size: int = ARROW_HEAD_SIZE) -> None:
    if len(points) < 2:
        return
    for i in range(len(points) - 1):
        segment_start = points[i]
        segment_end = points[i + 1]
        if i == len(points) - 2:
            _draw_arrow(surface, segment_start, segment_end, color, width, head_size)
        else:
            pygame.draw.line(surface, color, segment_start, segment_end, width)


# One-entry cache of the last rendered overlay. Annotation arrows change only
# when the player draws one, flips the board or changes the theme, yet the
# overlay was rebuilt (a board-sized alpha surface plus every polyline) on
# every frame in which any arrow existed.
_overlay_cache: tuple[tuple, pygame.Surface] | None = None


def _arrow_overlay(all_arrows: Any, arrow_theme_name: str,
                   board_flipped: bool) -> pygame.Surface:
    global _overlay_cache
    key = (tuple(all_arrows), arrow_theme_name, bool(board_flipped))
    if _overlay_cache is not None and _overlay_cache[0] == key:
        return _overlay_cache[1]
    arrow_color = ARROW_THEMES[arrow_theme_name]
    arrow_surf = pygame.Surface((BOARD_PX, BOARD_PX), pygame.SRCALPHA)
    for start_sq, end_sq in all_arrows:
        points = arrow_path(start_sq, end_sq, board_flipped)
        _draw_polyline_arrow(arrow_surf, points, arrow_color)
    _overlay_cache = (key, arrow_surf)
    return arrow_surf


def draw_board_arrow_overlay(screen: pygame.Surface, all_arrows: Any, arrow_theme_name: str,
                             board_flipped: bool) -> None:
    """Blit all annotation arrows onto `screen` at the board's position.
    Pure: takes all_arrows explicitly rather than reading a module global.
    The rendered overlay is reused while the arrows, theme and board
    orientation are unchanged."""
    if not all_arrows:
        return
    screen.blit(_arrow_overlay(all_arrows, arrow_theme_name, board_flipped),
                (BOARD_X, BOARD_Y))
