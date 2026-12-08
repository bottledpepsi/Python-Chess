"""Search deadline (finding B1): no position or level may exceed its budget."""
from __future__ import annotations

import threading
import time

import chess
import pytest

from chess_game.engine import bot as bot_mod
from chess_game.engine.bot import DIFFICULTY_CONFIG, ChessBot, SearchAborted

# Capture-rich Italian middlegame (White to move). Before the quiescence
# search was ordered and pruned, a level-1 move here took about 14 seconds.
_ITALIAN_MOVES = (
    "e2e4 e7e5 g1f3 b8c6 f1c4 f8c5 c2c3 g8f6 d2d3 d7d6 e1g1 e8g8 f1e1 a7a6"
).split()


def _italian() -> chess.Board:
    board = chess.Board()
    for uci in _ITALIAN_MOVES:
        board.push_uci(uci)
    return board


class _FakeTime:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


# ── _SearchClock ─────────────────────────────────────────────────────────────

def test_clock_without_a_limit_never_expires():
    clock = bot_mod._SearchClock(None, None)
    clock.arm()
    assert not any(clock.is_set() for _ in range(5 * bot_mod._CLOCK_POLL_INTERVAL))
    assert clock.timed_out is False


def test_clock_ignores_the_deadline_until_armed():
    fake = _FakeTime()
    clock = bot_mod._SearchClock(None, 1.0, now=fake)
    fake.t += 10
    assert not any(clock.is_set() for _ in range(3 * bot_mod._CLOCK_POLL_INTERVAL))
    clock.arm()
    assert any(clock.is_set() for _ in range(2 * bot_mod._CLOCK_POLL_INTERVAL))
    assert clock.timed_out is True


def test_clock_stays_expired_once_the_deadline_passes():
    fake = _FakeTime()
    clock = bot_mod._SearchClock(None, 1.0, now=fake)
    clock.arm()
    fake.t += 2
    for _ in range(bot_mod._CLOCK_POLL_INTERVAL):
        clock.is_set()
    assert clock.is_set() is True
    assert clock.is_set() is True


def test_clock_only_reads_the_time_every_poll_interval():
    reads = []
    fake = _FakeTime()

    def counting_now():
        reads.append(1)
        return fake()

    clock = bot_mod._SearchClock(None, 1000.0, now=counting_now)
    clock.arm()
    reads.clear()
    for _ in range(3 * bot_mod._CLOCK_POLL_INTERVAL):
        clock.is_set()
    assert len(reads) == 3


def test_clock_reports_caller_abort_separately_from_timeout():
    abort = threading.Event()
    clock = bot_mod._SearchClock(abort, 1000.0)
    clock.arm()
    assert clock.is_set() is False
    abort.set()
    assert clock.is_set() is True
    assert clock.aborted_by_caller is True
    assert clock.timed_out is False


# ── Search behaviour ─────────────────────────────────────────────────────────

def test_every_difficulty_level_has_a_positive_time_limit():
    for level, cfg in DIFFICULTY_CONFIG.items():
        assert cfg["time_limit"] > 0, level


def test_search_with_an_expired_budget_still_returns_a_legal_move():
    board = _italian()
    bot = ChessBot()
    t0 = time.perf_counter()
    ranked = bot._search_top_n(board, "white", 6, n=5, time_limit_s=0.0)
    elapsed = time.perf_counter() - t0
    assert ranked, "the first iteration is exempt from the deadline"
    assert ranked[0][1] in board.legal_moves
    assert elapsed < 10


def test_deep_search_stops_near_its_time_limit():
    board = _italian()
    bot = ChessBot()
    t0 = time.perf_counter()
    move = bot.get_move(board, "white", 10, min_think_time_s=0.0, time_limit_s=0.5)
    elapsed = time.perf_counter() - t0
    assert move in board.legal_moves
    assert elapsed < 5, f"level 10 ignored its time limit: {elapsed:.1f}s"


def test_get_move_uses_the_level_time_limit_by_default(monkeypatch):
    seen = {}
    real = ChessBot._search_top_n

    def spy(self, board, color, depth, n=5, abort=None, time_limit_s=None):
        seen["limit"] = time_limit_s
        return real(self, board, color, depth, n=n, abort=abort, time_limit_s=time_limit_s)

    monkeypatch.setattr(ChessBot, "_search_top_n", spy)
    ChessBot().get_move(chess.Board(), "white", 3, min_think_time_s=0.0)
    assert seen["limit"] == DIFFICULTY_CONFIG[3]["time_limit"]


def test_caller_abort_still_raises_search_aborted_with_a_time_limit():
    abort = threading.Event()
    abort.set()
    with pytest.raises(SearchAborted):
        ChessBot().get_move(_italian(), "white", 10, abort=abort, min_think_time_s=0.0)


def test_level_one_move_in_a_capture_rich_middlegame_is_fast():
    """Regression for B1: this exact kind of position took 14 s at level 1."""
    bot = ChessBot()
    t0 = time.perf_counter()
    move = bot.get_move(_italian(), "white", 1, min_think_time_s=0.0)
    elapsed = time.perf_counter() - t0
    assert move in _italian().legal_moves
    assert elapsed < 1.0, f"level 1 took {elapsed:.2f}s"


def test_a_timed_out_search_leaves_the_board_unchanged():
    board = _italian()
    before = board.fen(), len(board.move_stack)
    ChessBot()._search_top_n(board, "white", 6, n=5, time_limit_s=0.0)
    assert (board.fen(), len(board.move_stack)) == before


def test_an_aborted_search_leaves_the_board_unchanged():
    board = _italian()
    before = board.fen(), len(board.move_stack)
    abort = threading.Event()
    timer = threading.Timer(0.05, abort.set)
    timer.start()
    try:
        with pytest.raises(SearchAborted):
            ChessBot()._search_top_n(board, "white", 6, n=5, abort=abort)
    finally:
        timer.cancel()
    assert (board.fen(), len(board.move_stack)) == before
