"""Annotation-arrow overlay caching."""
from __future__ import annotations

import chess
import pygame
import pytest

from chess_game.render import arrows
from chess_game.theme import BOARD_PX, BOARD_X, BOARD_Y, WIN_H, WIN_W


@pytest.fixture(autouse=True)
def _fresh_cache():
    pygame.init()
    arrows._overlay_cache = None
    yield
    arrows._overlay_cache = None


def _count_draws(monkeypatch):
    calls = []
    real = arrows._draw_polyline_arrow

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(arrows, "_draw_polyline_arrow", counting)
    return calls


def _screen():
    return pygame.Surface((WIN_W, WIN_H))


def test_unchanged_arrows_are_rendered_once(monkeypatch):
    calls = _count_draws(monkeypatch)
    screen = _screen()
    for _ in range(5):
        arrows.draw_board_arrow_overlay(screen, [(chess.E2, chess.E4)], "blue", False)
    assert len(calls) == 1


@pytest.mark.parametrize("change", ["arrows", "theme", "flip"])
def test_overlay_is_rebuilt_when_its_inputs_change(monkeypatch, change):
    calls = _count_draws(monkeypatch)
    screen = _screen()
    base = ([(chess.E2, chess.E4)], "blue", False)
    arrows.draw_board_arrow_overlay(screen, *base)
    new = {
        "arrows": ([(chess.E2, chess.E4), (chess.G1, chess.F3)], "blue", False),
        "theme": ([(chess.E2, chess.E4)], "green", False),
        "flip": ([(chess.E2, chess.E4)], "blue", True),
    }[change]
    arrows.draw_board_arrow_overlay(screen, *new)
    # One polyline call per arrow drawn: 1 for the first overlay, then a full
    # rebuild of the new one (2 arrows in the "arrows" case, otherwise 1).
    assert len(calls) == (3 if change == "arrows" else 2)


def test_a_list_mutated_in_place_is_noticed():
    screen = _screen()
    lst = [(chess.E2, chess.E4)]
    arrows.draw_board_arrow_overlay(screen, lst, "blue", False)
    first = arrows._overlay_cache[1]
    lst.append((chess.D2, chess.D4))
    arrows.draw_board_arrow_overlay(screen, lst, "blue", False)
    assert arrows._overlay_cache[1] is not first


def test_cached_output_is_pixel_identical_to_a_fresh_render():
    arrow_list = [(chess.E2, chess.E4), (chess.G1, chess.F3)]
    a, b = _screen(), _screen()
    arrows.draw_board_arrow_overlay(a, arrow_list, "blue", False)
    arrows.draw_board_arrow_overlay(b, arrow_list, "blue", False)   # served from cache
    arrows._overlay_cache = None
    c = _screen()
    arrows.draw_board_arrow_overlay(c, arrow_list, "blue", False)
    area = pygame.Rect(BOARD_X, BOARD_Y, BOARD_PX, BOARD_PX)
    assert pygame.image.tobytes(b.subsurface(area), "RGB") == pygame.image.tobytes(c.subsurface(area), "RGB")
    assert pygame.image.tobytes(a.subsurface(area), "RGB") == pygame.image.tobytes(c.subsurface(area), "RGB")


def test_no_arrows_draws_nothing_and_builds_nothing(monkeypatch):
    calls = _count_draws(monkeypatch)
    arrows.draw_board_arrow_overlay(_screen(), [], "blue", False)
    assert calls == [] and arrows._overlay_cache is None
