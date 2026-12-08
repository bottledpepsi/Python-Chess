"""Tactical regression suite for the built-in engine.

Each position has an unambiguous best move (or a property of the best move)
that a correct alpha-beta + quiescence search must find at a shallow depth.
The suite exists so that changes to the search -- quiescence pruning, move
ordering, deadlines -- can be checked for strength regressions, not only for
speed. It deliberately uses simple positions so it stays fast.
"""
from __future__ import annotations

import chess
import pytest

from chess_game.engine.bot import INF, ChessBot


def _ranked(fen: str, depth: int = 3, n: int = 8) -> list[tuple[int, chess.Move]]:
    board = chess.Board(fen)
    color = "white" if board.turn == chess.WHITE else "black"
    return ChessBot()._search_top_n(board, color, depth, n=n)


def _best(fen: str, depth: int = 3) -> chess.Move:
    return _ranked(fen, depth)[0][1]


def _is_forced_mate_in_2(board: chess.Board, first: chess.Move) -> bool:
    """True if *first* leaves every defence answered by a mating move."""
    board = board.copy()
    board.push(first)
    if board.is_game_over():
        return board.is_checkmate()
    for reply in list(board.legal_moves):
        board.push(reply)
        has_mate = False
        for follow in list(board.legal_moves):
            board.push(follow)
            mated = board.is_checkmate()
            board.pop()
            if mated:
                has_mate = True
                break
        board.pop()
        if not has_mate:
            return False
    return True


def test_takes_the_undefended_queen():
    assert _best("4k3/8/8/3q4/8/8/3R4/4K3 w - - 0 1") == chess.Move.from_uci("d2d5")


def test_knight_fork_wins_the_rook():
    assert _best("r3k3/8/8/3N4/8/8/8/4K3 w - - 0 1") == chess.Move.from_uci("d5c7")


def test_promotes_to_a_queen():
    assert _best("8/P6k/8/8/8/8/8/K7 w - - 0 1") == chess.Move.from_uci("a7a8q")


def test_does_not_take_a_defended_pawn_with_the_queen():
    # Qxd5?? exd5: only quiescence (or depth 2) sees the recapture.
    assert _best("4k3/8/4p3/3p4/8/8/3Q4/4K3 w - - 0 1") != chess.Move.from_uci("d2d5")


def test_rook_trades_itself_for_the_queen():
    assert _best("4k3/8/8/8/3r4/8/8/3QK3 b - - 0 1") == chess.Move.from_uci("d4d1")


@pytest.mark.parametrize("depth", [3, 4])
def test_finds_a_forced_mate_in_two(depth):
    fen = "7k/8/8/8/8/8/R7/1R4K1 w - - 0 1"
    ranked = _ranked(fen, depth=depth)
    score, move = ranked[0]
    assert score == INF
    assert _is_forced_mate_in_2(chess.Board(fen), move)


def test_prefers_mate_over_the_stalemating_queen_move():
    # Qf7?? is stalemate (0); Qf8# wins. A search that mistakes stalemate for
    # a win -- or ignores it -- would rank Qf7 first.
    fen = "7k/8/6K1/8/8/8/8/5Q2 w - - 0 1"
    ranked = _ranked(fen, depth=1, n=40)
    assert ranked[0] == (INF, chess.Move.from_uci("f1f8"))
    scores = {m.uci(): s for s, m in ranked}
    assert scores["f1f7"] == 0
