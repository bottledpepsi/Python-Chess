"""Piece image loading (image cache)."""
from __future__ import annotations

import os
from collections import Counter

import chess
import pygame
import pytest

from chess_game import assets as assets_mod
from chess_game.assets import PIECE_SIZE, load_images

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _resource_path(rel: str) -> str:
    return os.path.join(ROOT, rel)


@pytest.fixture(autouse=True)
def _display():
    pygame.init()
    pygame.display.set_mode((64, 64))
    yield


def _count_loads(monkeypatch):
    loads: Counter[str] = Counter()
    real = pygame.image.load

    def counting(path, *args, **kwargs):
        loads[os.path.basename(str(path))] += 1
        return real(path, *args, **kwargs)

    monkeypatch.setattr(assets_mod.pygame.image, "load", counting)
    return loads


def test_each_png_is_read_from_disk_once(monkeypatch):
    loads = _count_loads(monkeypatch)
    load_images(_resource_path)
    assert len(loads) == 12                      # 6 piece types x 2 colours
    assert set(loads.values()) == {1}, dict(loads)


def test_every_required_size_is_still_produced():
    a = load_images(_resource_path)
    assert a.piece_imgs[(chess.KNIGHT, chess.WHITE)].get_size() == (PIECE_SIZE, PIECE_SIZE)
    assert a.tray_imgs["b_queen"].get_size() == (30, 30)
    assert a.promo_imgs["w_rook"].get_size() == (78, 78)
    assert a.promo_imgs_small["w_rook"].get_size() == (54, 54)
    assert a.king_imgs["white"].get_size() == (100, 100)
    assert len(a.piece_imgs) == 12


def test_a_missing_image_is_logged_once_and_replaced_everywhere(monkeypatch, tmp_path):
    messages = []
    monkeypatch.setattr(
        assets_mod.get_logger(), "exception", lambda msg, *args, **kw: messages.append(args)
    )

    def resource_path(rel):
        if rel.endswith("b_bishop.png"):
            return str(tmp_path / "missing.png")
        return _resource_path(rel)

    a = load_images(resource_path)
    assert len([m for m in messages if m and m[0] == "bishop"]) == 1
    # Placeholder at every size the bishop is needed in.
    assert a.piece_imgs[(chess.BISHOP, chess.BLACK)].get_size() == (PIECE_SIZE, PIECE_SIZE)
    assert a.tray_imgs["b_bishop"].get_size() == (30, 30)
    assert a.promo_imgs["b_bishop"].get_size() == (78, 78)
