"""ChessBot move selection with opening book, alpha-beta search, and difficulty-based blunders."""

import heapq
import os
import random
import time

import chess
import chess.polyglot

from chess_game.engine.piece_tables import PIECE_DATA as _RAW
from chess_game.log import get_logger

_LOGGER = get_logger()


class SearchAborted(Exception):
    """Raised internally when an in-flight search's abort event is set."""


# How many is_set() calls pass between reads of the real clock. Reading
# time.monotonic() at every node would cost more than the node itself.
_CLOCK_POLL_INTERVAL = 1024


class _SearchClock:
    """Drop-in replacement for the search's ``abort`` event that also expires
    at a deadline.

    The search nodes only ever call ``is_set()``. This object answers True
    when the caller's own abort event is set *or* the time budget has run
    out, so a deadline unwinds through the same SearchAborted path as a
    cancellation. ``timed_out`` tells the two apart afterwards.

    The deadline is inactive until ``arm()`` is called, which lets the first,
    shallow iteration always finish and guarantee a move.
    """

    def __init__(self, abort=None, time_limit_s=None, now=time.monotonic):
        self._abort = abort
        self._now = now
        self._deadline = None if time_limit_s is None else now() + time_limit_s
        self._armed = False
        self._countdown = _CLOCK_POLL_INTERVAL
        self.timed_out = False

    def arm(self):
        """Start enforcing the deadline (no-op without a time limit)."""
        self._armed = self._deadline is not None

    @property
    def aborted_by_caller(self):
        return self._abort is not None and self._abort.is_set()

    def is_set(self):
        if self.aborted_by_caller:
            return True
        if not self._armed:
            return False
        if self.timed_out:
            return True
        self._countdown -= 1
        if self._countdown <= 0:
            self._countdown = _CLOCK_POLL_INTERVAL
            if self._now() >= self._deadline:
                self.timed_out = True
        return self.timed_out

# ── Constants ─────────────────────────────────────────────────────────────────

INF = 10_000_000

# Transposition table entry flags
_EXACT      = 0
_LOWERBOUND = 1
_UPPERBOUND = 2

# Measured at about 217 bytes per entry (key tuple, value tuple, ints), so
# 250 000 entries is roughly the intended 50 MB.
_MAX_TT_SIZE = 250_000

# ── Unified difficulty configuration ─────────────────────────────────────────

# Each entry maps a 1–10 difficulty level to:
#   depth        – maximum search depth fed to the alpha-beta engine
#   blunder_prob – probability (0.0–1.0) of NOT playing the best move
#   time_limit   – wall-clock budget in seconds for one search. The search
#                  deepens iteratively and returns the best move of the last
#                  completed depth once the budget is spent, so a move never
#                  takes unpredictably long however many captures a position
#                  offers.
DIFFICULTY_CONFIG = {
    1:  {'depth': 1, 'blunder_prob': 0.80, 'time_limit': 2.0},
    2:  {'depth': 1, 'blunder_prob': 0.70, 'time_limit': 2.0},
    3:  {'depth': 2, 'blunder_prob': 0.60, 'time_limit': 3.0},
    4:  {'depth': 2, 'blunder_prob': 0.50, 'time_limit': 3.0},
    5:  {'depth': 3, 'blunder_prob': 0.40, 'time_limit': 5.0},
    6:  {'depth': 3, 'blunder_prob': 0.30, 'time_limit': 5.0},
    7:  {'depth': 4, 'blunder_prob': 0.20, 'time_limit': 8.0},
    8:  {'depth': 4, 'blunder_prob': 0.10, 'time_limit': 8.0},
    9:  {'depth': 5, 'blunder_prob': 0.05, 'time_limit': 12.0},
    10: {'depth': 6, 'blunder_prob': 0.00, 'time_limit': 15.0},  # perfect play, no blunders
}

# Weights for the blunder pool (2nd through 5th best move)
_BLUNDER_WEIGHTS = [50, 30, 15, 5]

# ── Piece table lookup ────────────────────────────────────────────────────────
# Each value in _RAW is now (material, midgame_pst, endgame_pst) — see
# piece_tables.PIECE_DATA. _PT_MAP keeps that full three-tuple so _evaluate
# can taper between the two PSTs; _MATERIAL only ever needs index 0.

_PT_MAP = {
    chess.PAWN:   _RAW[' '],
    chess.KNIGHT: _RAW['N'],
    chess.BISHOP: _RAW['B'],
    chess.ROOK:   _RAW['R'],
    chess.QUEEN:  _RAW['Q'],
    chess.KING:   _RAW['K'],
}

_MATERIAL = [0] * 7
_MATERIAL[chess.PAWN]   = _RAW[' '][0]
_MATERIAL[chess.KNIGHT] = _RAW['N'][0]
_MATERIAL[chess.BISHOP] = _RAW['B'][0]
_MATERIAL[chess.ROOK]   = _RAW['R'][0]
_MATERIAL[chess.QUEEN]  = _RAW['Q'][0]
_MATERIAL[chess.KING]   = _RAW['K'][0]

_PST_INDEX = {
    chess.WHITE: [0] * 64,
    chess.BLACK: [0] * 64,
}
for sq in range(64):
    file = chess.square_file(sq)
    rank = chess.square_rank(sq)
    _PST_INDEX[chess.WHITE][sq] = (7 - rank) * 8 + file
    _PST_INDEX[chess.BLACK][sq] = rank * 8 + file

# Game phase is based on non-pawn material and ranges from 0
# (kings-and-pawns) to 24 (full opening material).
_PHASE_MAX = 24
_PHASE_WEIGHTS = {
    chess.KNIGHT: 1,
    chess.BISHOP: 1,
    chess.ROOK:   2,
    chess.QUEEN:  4,
}


def _phase(board):
    """Estimate game phase from non-pawn material: 0 = endgame, 24 = opening."""
    raw = (
        _PHASE_WEIGHTS[chess.KNIGHT] * chess.popcount(board.knights)
        + _PHASE_WEIGHTS[chess.BISHOP] * chess.popcount(board.bishops)
        + _PHASE_WEIGHTS[chess.ROOK] * chess.popcount(board.rooks)
        + _PHASE_WEIGHTS[chess.QUEEN] * chess.popcount(board.queens)
    )
    return max(0, min(_PHASE_MAX, raw))


# Non-pawn material total (in centipawn units) below which null-move
# pruning is skipped, to avoid zugzwang-prone king-and-pawn endgames where
# "passing" is illegally optimistic. Roughly one minor piece per side.
_NULL_MOVE_MATERIAL_FLOOR = 2 * _MATERIAL[chess.KNIGHT]

# Minimum depth before null-move pruning is attempted — at low depth the
# reduced sub-search (depth - 3) would go negative or be too shallow to
# trust, so this stage is skipped entirely below it.
_NULL_MOVE_MIN_DEPTH = 3


def _pst_index(sq, color):
    """
    Map a square to the correct PST index.
    Row 0 of each PST = rank 8 (top from White's perspective).
    """
    file = chess.square_file(sq)
    rank = chess.square_rank(sq)
    return (7 - rank) * 8 + file if color == chess.WHITE else rank * 8 + file


# ── Transposition keys ────────────────────────────────────────────────────────

if hasattr(chess.Board, '_transposition_key'):
    def _position_key(board):
        """Hash key identifying a position for the transposition table.

        Uses the key python-chess maintains for its own repetition tracking
        (pieces, side to move, castling rights, en-passant file), folded to a
        single 64-bit integer. That costs about 1 microsecond, against 15 for
        a fresh Polyglot Zobrist hash, and a plain int keeps each table entry
        small; the tuple itself would add several hundred bytes per entry.
        The Polyglot key buys nothing here: the opening book is queried
        through its own reader, never through this table.
        """
        return hash(board._transposition_key())
else:   # pragma: no cover - python-chess without the private helper
    def _position_key(board):
        return chess.polyglot.zobrist_hash(board)


# ── Static evaluation ─────────────────────────────────────────────────────────

def _evaluate(board, bot_color):
    """Evaluate board material and phase-weighted positional value.

    Walks the piece bitboards directly. Building ``board.piece_map()`` (a
    dict of every piece) and iterating it cost roughly two thirds of each
    call; this scan allocates nothing per piece.
    """
    pt_map = _PT_MAP
    phase = _phase(board)
    inv_phase = _PHASE_MAX - phase
    score = 0
    for color in (chess.WHITE, chess.BLACK):
        own = board.occupied_co[color]
        idx_of = _PST_INDEX[color]
        side_total = 0
        for piece_type, bitboard in (
            (chess.PAWN, board.pawns), (chess.KNIGHT, board.knights),
            (chess.BISHOP, board.bishops), (chess.ROOK, board.rooks),
            (chess.QUEEN, board.queens), (chess.KING, board.kings),
        ):
            material, mid_pst, end_pst = pt_map[piece_type]
            for sq in chess.scan_forward(bitboard & own):
                idx = idx_of[sq]
                side_total += material + (
                    mid_pst[idx] * phase + end_pst[idx] * inv_phase
                ) // _PHASE_MAX
        score += side_total if color == bot_color else -side_total
    return score


def _non_pawn_material(board, color):
    """Count non-pawn material for null-move pruning safety."""
    total = 0
    for piece_type in (chess.KNIGHT, chess.BISHOP, chess.ROOK, chess.QUEEN):
        total += len(board.pieces(piece_type, color)) * _MATERIAL[piece_type]
    return total


# ── Move ordering ─────────────────────────────────────────────────────────────

def _mvv_lva_score(board, move):
    """Most-Valuable-Victim / Least-Valuable-Attacker heuristic for captures."""
    victim_type = board.piece_type_at(move.to_square)
    attacker_type = board.piece_type_at(move.from_square)
    if victim_type and attacker_type:
        return _MATERIAL[victim_type] - _MATERIAL[attacker_type]
    return 0


def _history_key(move):
    """Integer key for the history table: from-square, to-square and
    promotion piece packed into one int. Building move.uci() for every
    lookup allocated a string per quiet move at every node."""
    return (move.promotion or 0) << 12 | move.from_square << 6 | move.to_square


def _order_moves(board, moves, killers, tt_move, history):
    """Order moves using TT best move, captures, killers, then history."""
    tt_list     = []
    captures    = []
    killer_list = []
    quiet       = []
    for move in moves:
        if tt_move and move == tt_move:
            tt_list.append(move)
            continue
        if board.is_capture(move):
            captures.append((move, _mvv_lva_score(board, move)))
            continue
        if move in killers:
            killer_list.append(move)
            continue
        quiet.append((move, history.get(_history_key(move), 0)))
    captures.sort(key=lambda x: x[1], reverse=True)
    quiet.sort(key=lambda x: x[1], reverse=True)
    return tt_list + [m for m, _ in captures] + killer_list + [m for m, _ in quiet]


# ── Terminal positions ────────────────────────────────────────────────────────

def _terminal_score(board, bot_color):
    """Score of a finished game from *bot_color*'s side (0 for a draw, ±INF
    for a decisive result), or None if the game is still going."""
    outcome = board.outcome()
    if outcome is None:
        return None
    if outcome.winner is None:
        return 0
    return INF if outcome.winner == bot_color else -INF


# ── Quiescence search ─────────────────────────────────────────────────────────

def _ordered_captures(board):
    """Legal captures, best first (most valuable victim, least valuable
    attacker). Trying the strongest capture first lets the alpha-beta
    cut-off discard the remaining captures after the first good reply."""
    captures = list(board.generate_legal_captures())
    if len(captures) > 1:
        captures.sort(key=lambda move: _mvv_lva_score(board, move), reverse=True)
    return captures


# Delta pruning: a capture is skipped when even winning the victim for free,
# plus this safety margin, cannot lift the stand-pat score back inside the
# alpha-beta window. The margin covers positional swings and promotions that
# the plain material gain does not account for.
_DELTA_MARGIN = 200

# Hard cap on consecutive captures followed inside one quiescence call. Long
# exchange sequences are rarely decisive past this point, and the cap bounds
# the size of the tree in capture-rich positions.
_QUIESCE_MAX_DEPTH = 8


def _capture_gain(board, move):
    """Most material the side to move can win with *move* (victim value plus
    any promotion bonus); used as the optimistic bound for delta pruning."""
    victim_type = board.piece_type_at(move.to_square)
    gain = _MATERIAL[victim_type] if victim_type else _MATERIAL[chess.PAWN]  # en passant
    if move.promotion:
        gain += _MATERIAL[move.promotion] - _MATERIAL[chess.PAWN]
    return gain


def _quiesce(board, alpha, beta, maximising, bot_color, abort=None, qdepth=0):
    """
    Capture-only search past depth 0 to avoid the horizon effect.
    Stand-pat score acts as a lower bound — the side to move can always
    choose not to capture. *qdepth* counts the captures already followed;
    at _QUIESCE_MAX_DEPTH the static score is returned as is.
    """
    if abort is not None and abort.is_set():
        raise SearchAborted()

    # board.outcome() costs several microseconds and a quiescence node is
    # nearly always quiet. Checkmate is only possible while the side to move
    # is in check, so the full test runs only then. (Quiet draws -- stalemate,
    # insufficient material -- are caught by the main search's terminal check
    # one ply earlier and are not worth a test at every capture node.)
    if board.is_check():
        terminal = _terminal_score(board, bot_color)
        if terminal is not None:
            return terminal

    stand_pat = _evaluate(board, bot_color)
    if qdepth >= _QUIESCE_MAX_DEPTH:
        return stand_pat
    if maximising:
        if stand_pat >= beta:
            return beta
        alpha = max(alpha, stand_pat)
        for move in _ordered_captures(board):
            if stand_pat + _capture_gain(board, move) + _DELTA_MARGIN < alpha:
                continue   # cannot raise the score back to alpha
            board.push(move)
            score = _quiesce(board, alpha, beta, False, bot_color, abort, qdepth + 1)
            board.pop()
            alpha = max(alpha, score)
            if alpha >= beta:
                break
        return alpha
    else:
        if stand_pat <= alpha:
            return alpha
        beta = min(beta, stand_pat)
        for move in _ordered_captures(board):
            if stand_pat - _capture_gain(board, move) - _DELTA_MARGIN > beta:
                continue   # cannot lower the score back to beta
            board.push(move)
            score = _quiesce(board, alpha, beta, True, bot_color, abort, qdepth + 1)
            board.pop()
            beta = min(beta, score)
            if beta <= alpha:
                break
        return beta


# ── Alpha-beta with TT + killers ──────────────────────────────────────────────

def _alphabeta(board, depth, alpha, beta, maximising, bot_color,
               killers, tt, history, root=False, abort=None):
    """Recursive alpha-beta search with TT, killers, history, null-move, and quiescence."""
    if abort is not None and abort.is_set():
        raise SearchAborted()

    orig_alpha = alpha

    # ── TT lookup ─────────────────────────────────────────────────────────────
    # Position key: see _position_key.
    key      = _position_key(board)
    tt_move  = None
    tt_entry = tt.get(key)
    if tt_entry is not None:
        e_depth, e_score, e_flag, e_move = tt_entry
        tt_move = e_move
        if e_depth >= depth:
            if e_flag == _EXACT:
                return e_score, e_move
            elif e_flag == _LOWERBOUND:
                alpha = max(alpha, e_score)
            elif e_flag == _UPPERBOUND:
                beta = min(beta, e_score)
            if alpha >= beta:
                return e_score, e_move

    # ── Terminal checks ────────────────────────────────────────────────────────
    terminal = _terminal_score(board, bot_color)
    if terminal is not None:
        return terminal, None

    if depth == 0:
        return _quiesce(board, alpha, beta, maximising, bot_color, abort), None

    # ── Null-move pruning ────────────────────────────────────────────────────
    # Idea: give the side to move a free "pass" and search at a reduced depth
    # with a null window just outside beta/alpha. If even doing nothing is
    # too good for the opponent to tolerate (maximiser) — or too bad for them
    # to allow (minimiser) — the real move at this node is assumed to also
    # cause a cutoff, so the whole subtree is pruned without expanding it.
    #
    # Not applied at the root (root=True relies on every move being scored),
    # never while in check (a "pass" while in check isn't a legal position to
    # reason about), and never when material is too thin (see
    # _non_pawn_material) since zugzwang positions are exactly where passing
    # is illegally optimistic and the heuristic would prune a winning move.
    if (
        not root
        and depth >= _NULL_MOVE_MIN_DEPTH
        and not board.is_check()
        and _non_pawn_material(board, board.turn) >= _NULL_MOVE_MATERIAL_FLOOR
    ):
        board.push(chess.Move.null())
        if maximising:
            null_score, _ = _alphabeta(
                board, depth - 3, beta - 1, beta,
                False, bot_color, killers, tt, history, abort=abort
            )
            board.pop()
            if null_score >= beta:
                return beta, None
        else:
            null_score, _ = _alphabeta(
                board, depth - 3, alpha, alpha + 1,
                True, bot_color, killers, tt, history, abort=abort
            )
            board.pop()
            if null_score <= alpha:
                return alpha, None

    # ── Move generation + ordering ────────────────────────────────────────────
    depth_killers = killers[depth] if depth < len(killers) else []
    moves = _order_moves(board, list(board.legal_moves), depth_killers, tt_move, history)
    if not moves:
        return 0, None

    best_score = -INF if maximising else INF
    best_move  = None

    for move_index, move in enumerate(moves):
        capture_move = board.is_capture(move)
        board.push(move)
        if move_index == 0:
            score, _ = _alphabeta(
                board, depth - 1, alpha, beta,
                not maximising, bot_color, killers, tt, history, abort=abort
            )
        else:
            # Principal Variation Search: scout with a null window
            # (alpha + 1 / beta - 1) and only re-search with the full window
            # if the scout failed high (maximiser) / low (minimiser). Using
            # the standard ``alpha + 1`` / ``beta - 1`` (rather than the
            # ``min(beta, alpha + 1)`` / ``max(alpha, beta - 1)`` this code
            # used previously) ensures the null window never collapses onto
            # the bound itself when ``beta - alpha <= 1``, which would make
            # the re-search condition unsatisfiable and silently skip
            # warranted re-searches.
            if maximising:
                score, _ = _alphabeta(
                    board, depth - 1, alpha, alpha + 1,
                    not maximising, bot_color, killers, tt, history, abort=abort
                )
                if score > alpha and score < beta:
                    score, _ = _alphabeta(
                        board, depth - 1, alpha, beta,
                        not maximising, bot_color, killers, tt, history, abort=abort
                    )
            else:
                score, _ = _alphabeta(
                    board, depth - 1, beta - 1, beta,
                    not maximising, bot_color, killers, tt, history, abort=abort
                )
                if score > alpha and score < beta:
                    score, _ = _alphabeta(
                        board, depth - 1, alpha, beta,
                        not maximising, bot_color, killers, tt, history, abort=abort
                    )
        board.pop()

        if maximising:
            if score > best_score:
                best_score, best_move = score, move
            alpha = max(alpha, best_score)
        else:
            if score < best_score:
                best_score, best_move = score, move
            beta = min(beta, best_score)

        if beta <= alpha:
            # Update killers (quiet moves only; captures are MVV-LVA ordered)
            if depth < len(killers) and not capture_move:
                k = killers[depth]
                if move != k[0]:
                    k[1] = k[0]
                    k[0] = move
                hkey = _history_key(move)
                history[hkey] = history.get(hkey, 0) + depth * depth
            break

    # ── TT store ──────────────────────────────────────────────────────────────
    if best_score <= orig_alpha:
        flag = _UPPERBOUND
    elif best_score >= beta:
        flag = _LOWERBOUND
    else:
        flag = _EXACT
    if len(tt) >= _MAX_TT_SIZE:
        # Full: make room by dropping the oldest entry (dicts keep insertion
        # order) instead of refusing to store. The table persists across the
        # moves of a game, so its oldest entries describe positions that have
        # already been played past; the newest are the ones worth keeping.
        tt.pop(key, None)            # a re-stored key moves to the newest slot
        if len(tt) >= _MAX_TT_SIZE:
            del tt[next(iter(tt))]
    tt[key] = (depth, best_score, flag, best_move)

    return best_score, best_move


# ── Root ranking (no inter-sibling pruning) ───────────────────────────────────

def _rank_all_moves(board, depth, bot_color, killers, tt, history, abort=None,
                    top_n=None):
    """Rank all root moves independently for top-N scoring.

    The first *top_n* moves are searched with the full window and so get
    exact scores. Each later move is first probed with a one-point window
    just above the current N-th best score: if it cannot beat that score it
    is not in the top N, and the cheap probe's upper bound is all that is
    recorded for it. Only a move that does beat it is searched again with
    the full window. With ``top_n=None`` every move gets the full window.
    """
    scored = []
    key = _position_key(board)
    tt_entry = tt.get(key)
    tt_move = tt_entry[3] if tt_entry is not None else None
    moves = _order_moves(
        board, list(board.legal_moves),
        killers[depth] if depth < len(killers) else [],
        tt_move, history,
    )

    for move in moves:
        if abort is not None and abort.is_set():
            raise SearchAborted()
        board.push(move)
        if top_n is not None and len(scored) >= top_n:
            threshold = heapq.nlargest(top_n, (sc for sc, _ in scored))[-1]
            # Opponent to move (minimising): a score <= threshold fails low.
            score, _ = _alphabeta(
                board, depth - 1, threshold, threshold + 1,
                False, bot_color, killers, tt, history, abort=abort
            )
            if score > threshold:
                score, _ = _alphabeta(
                    board, depth - 1, -INF, INF,
                    False, bot_color, killers, tt, history, abort=abort
                )
        else:
            score, _ = _alphabeta(
                board, depth - 1, -INF, INF,
                False, bot_color, killers, tt, history, abort=abort
            )
        board.pop()
        scored.append((score, move))

    # Highest score = best from bot's perspective
    scored.sort(key=lambda x: x[0], reverse=True)
    return scored


# ── Opening book helper ───────────────────────────────────────────────────────

def _weighted_book_choice(entries):
    """
    Pick one entry from a list of polyglot entries using weight-proportional
    random selection.  Falls back to uniform if all weights are zero.
    """
    total = sum(e.weight for e in entries)
    if total == 0:
        return random.choice(entries)
    roll = random.uniform(0, total)
    cumulative = 0
    for entry in entries:
        cumulative += entry.weight
        if roll < cumulative:
            return entry
    return entries[-1]


# ── Public bot class ──────────────────────────────────────────────────────────

class ChessBot:
    """Chess engine with opening book support and difficulty-based search."""

    def __init__(self, max_depth: int = 3, book_path: str | None = None):
        self.max_depth = max_depth
        self._tt: dict[tuple, tuple[int, int, int, chess.Move | None]] = {}   # transposition table; persists across moves in a game
        # History heuristic table: packed move key (see _history_key) -> cutoff score. Lives on
        # the instance (not a module global) so it never leaks between
        # separate ChessBot instances or across games — see clear_tt().
        self._history: dict[int, int] = {}

        # ── Opening book setup ────────────────────────────────────────────────
        # book_path must be supplied by the caller (e.g. via resource_path in
        # main.py).  If None or the file is absent the bot skips book play.
        self._book_path = book_path
        self._book_active = False   # True once successfully opened
        self._book_in_use = True    # False once the position leaves the book
        self._book_reader = None    # MemoryMappedReader, kept open for the game

        self._open_book()

    # ── Book lifecycle ────────────────────────────────────────────────────────

    def _open_book(self):
        """Try to open the Polyglot book file.  Silently no-ops if None or missing."""
        if not self._book_path or not os.path.isfile(self._book_path):
            if self._book_path:
                _LOGGER.warning('Book not found: %s (will use engine only)', self._book_path)
            self._book_active = False
            self._book_in_use = False
            return
        try:
            self._book_reader = chess.polyglot.open_reader(self._book_path)
            self._book_active = True
            self._book_in_use = True
            _LOGGER.info('Book loaded: %s', self._book_path)
        except OSError:
            _LOGGER.exception('Failed to open book: %s', self._book_path)
            self._book_active = False
            self._book_in_use = False

    def _reset_book(self):
        """Reset the opening book reader for a new game."""
        if self._book_reader is not None:
            try:
                self._book_reader.close()
            except OSError:
                _LOGGER.exception('Failed to close book reader')
            self._book_reader = None
        self._book_active = False
        self._book_in_use = False
        self._open_book()

    def _query_book(self, board):
        """
        Query the book for the current position.

        Returns a chess.Move chosen by weighted random selection, or None if:
          - the book is not active / exhausted, or
          - no entries exist for this position (book phase ends here).
        """
        if not self._book_active or not self._book_in_use:
            return None

        try:
            entries = list(self._book_reader.find_all(board))
        except OSError:
            _LOGGER.exception('Book read error')
            self._book_in_use = False
            return None

        if not entries:
            # Human deviated beyond all book lines — exit book phase
            self._book_in_use = False
            _LOGGER.debug('No book entries for this position — exiting book phase')
            return None

        chosen = _weighted_book_choice(entries)
        move   = chosen.move

        # Normalise promotion piece (polyglot sometimes omits it for queens)
        if move.promotion is None and board.piece_type_at(move.from_square) == chess.PAWN:
            dest_rank = chess.square_rank(move.to_square)
            if dest_rank in (0, 7):
                move = chess.Move(move.from_square, move.to_square,
                                  promotion=chess.QUEEN)

        # Sanity-check: the book move must be legal in this position
        if move not in board.legal_moves:
            _LOGGER.warning('Illegal book move %s — exiting book phase', move.uci())
            self._book_in_use = False
            return None

        _LOGGER.debug('Playing book move: %s (weight %s, %d candidate(s))',
                       move.uci(), chosen.weight, len(entries))
        return move

    # ── Public interface ──────────────────────────────────────────────────────

    def clear_tt(self):
        """
        Clear the transposition table and history heuristic, and reset the
        opening book, for a new game. Call at the start of every new game.

        Clearing _history here (alongside _tt) is what fixes the cross-game
        move-ordering leak: without it, quiet-move scores from a finished
        game would keep influencing ordering decisions in the next one.
        """
        self._tt.clear()
        self._history.clear()
        self._reset_book()

    def close_book(self):
        """Close the Polyglot book reader and release its memory-mapped file
        handle, for good (no reopen). Intended for app shutdown only —
        unlike clear_tt()/_reset_book(), which close-and-reopen the book to
        reset it for a new game. Idempotent; safe to call even if the book
        was never opened or has already been closed."""
        if self._book_reader is not None:
            try:
                self._book_reader.close()
            except OSError:
                _LOGGER.exception('Failed to close book reader')
            self._book_reader = None
        self._book_active = False
        self._book_in_use = False

    def get_move(self, board, color, difficulty_level: int = 10, abort=None,
                 min_think_time_s: float = 1.0, time_limit_s: float | None = None):
        """
        Return the selected move for *color* given the unified difficulty level.
        Guaranteed to take at least min_think_time_s seconds before returning
        (default 1.0s, matched to human-vs-bot play so a move never appears
        to snap in instantly), unless the search is aborted first.

        Callers that don't need this pacing at all — headless batch play,
        or two engines playing each other with nobody watching a human
        pace their own moves against it — can pass min_think_time_s=0.0 to
        return as soon as the search itself finishes, with no artificial
        floor. See Game.launch_engine_match_move for exactly this case.

        Parameters
        ----------
        abort : threading.Event, optional
            If set at any point during the search, raises SearchAborted so
            the caller (BotWorker) can drop the in-flight computation
            instead of blocking on a stale move.
        time_limit_s : float, optional
            Wall-clock budget for the search. Defaults to the level's
            ``time_limit`` in DIFFICULTY_CONFIG. When it runs out, the best
            move of the deepest completed iteration is played.
        """
        start_time = time.time()

        cfg          = DIFFICULTY_CONFIG.get(difficulty_level, DIFFICULTY_CONFIG[10])
        depth        = cfg['depth']
        blunder_prob = cfg['blunder_prob']
        if time_limit_s is None:
            time_limit_s = cfg['time_limit']

        self.max_depth = int(depth)

        _LOGGER.debug(
            'Level %s | depth %s | blunder %.0f%% | TT: %d entries',
            difficulty_level, depth, blunder_prob * 100, len(self._tt)
        )

        def _determine_move():
            if abort is not None and abort.is_set():
                raise SearchAborted()

            book_move = self._query_book(board)
            if book_move is not None:
                return book_move

            if abort is not None and abort.is_set():
                raise SearchAborted()

            mate_move = self._find_immediate_checkmate(board)
            if mate_move:
                bm = (f'{chess.square_name(mate_move.from_square)}'
                      f' -> {chess.square_name(mate_move.to_square)}')
                _LOGGER.debug('Checkmate override! Playing %s', bm)
                return mate_move

            top_moves = self._search_top_n(
                board, color, depth, n=5, abort=abort, time_limit_s=time_limit_s
            )

            if not top_moves:
                fallback = list(board.legal_moves)
                return fallback[0] if fallback else None

            best_move = top_moves[0][1]

            if blunder_prob == 0.0 or random.random() >= blunder_prob:
                bm = (f'{chess.square_name(best_move.from_square)}'
                      f' -> {chess.square_name(best_move.to_square)}')
                _LOGGER.debug('Best move: %s (score %s)', bm, top_moves[0][0])
                return best_move

            pool = top_moves[1:]
            if not pool:
                return best_move

            selected = self._weighted_blunder_select(pool)
            bm = (f'{chess.square_name(selected.from_square)}'
                  f' -> {chess.square_name(selected.to_square)}')
            rank = next(i + 2 for i, (_, m) in enumerate(pool) if m == selected)
            _LOGGER.debug('Blunder! Playing rank-%d move: %s', rank, bm)
            return selected

        final_move = _determine_move()

        elapsed = time.time() - start_time
        remaining = min_think_time_s - elapsed
        if remaining > 0:
            if abort is not None:
                abort.wait(remaining)
            else:
                time.sleep(remaining)

        return final_move

    # ── Private helpers ───────────────────────────────────────────────────────

    def _find_immediate_checkmate(self, board):
        """Return an immediate mate move if one exists; otherwise None."""
        for move in board.legal_moves:
            if not board.gives_check(move):
                continue
            board.push(move)
            is_mate = board.is_checkmate()
            board.pop()
            if is_mate:
                return move
        return None

    def _search_top_n(self, board, color, depth, n=5, abort=None, time_limit_s=None):
        """Iterative deepening plus full root move ranking for top-N choices.

        With *time_limit_s* the search stops once the budget is spent and
        falls back to the best move of the deepest iteration that finished
        (a one-element list, since only that move was scored). The first
        iteration runs without a deadline so there is always a move to
        return.
        """
        bot_color = chess.WHITE if color == 'white' else chess.BLACK
        killers   = [[None, None] for _ in range(depth + 1)]
        clock     = _SearchClock(abort, time_limit_s)
        fallback  = []
        base_len  = len(board.move_stack)

        try:
            # Warm the transposition table with shallower passes
            for d in range(1, depth):
                score, move = _alphabeta(
                    board, d, -INF, INF,
                    True, bot_color, killers, self._tt, self._history,
                    root=True, abort=clock
                )
                if move is not None:
                    fallback = [(score, move)]
                clock.arm()

            # Final full-depth ranking (all root moves scored without inter-sibling pruning)
            ranked = _rank_all_moves(
                board, depth, bot_color, killers, self._tt, self._history,
                abort=clock, top_n=n,
            )
        except SearchAborted:
            # The search unwinds by exception, so the moves it had pushed are
            # still on the board; take them back before anyone else looks.
            while len(board.move_stack) > base_len:
                board.pop()
            if clock.aborted_by_caller or not clock.timed_out:
                raise
            _LOGGER.debug('Search stopped at the %.1fs time limit', time_limit_s)
            return fallback
        return ranked[:n]

    def _weighted_blunder_select(self, pool):
        """Choose a lower-ranked move from the blunder candidate pool."""
        n              = len(pool)
        active_weights = _BLUNDER_WEIGHTS[:n]   # trim to available moves
        total          = sum(active_weights)
        roll           = random.uniform(0.0, total)

        cumulative = 0.0
        for i, weight in enumerate(active_weights):
            cumulative += weight
            if roll < cumulative:
                return pool[i][1]

        # Floating-point safety fallback: return the last available option
        return pool[-1][1]
