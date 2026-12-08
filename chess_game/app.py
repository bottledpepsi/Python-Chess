"""Bootstrap and main loop.

Every pygame.init()/display/font/image/sound/save-dir/bot-construction
side effect lives inside bootstrap()/main(), never at module import time.
Importing this module is now side-effect free.
"""
from __future__ import annotations

import os
import sys
import traceback
from typing import Any

import chess
import chess.pgn
import pygame

from chess_game import io as save_io
from chess_game import theme
from chess_game.analysis import AnalysisWorker
from chess_game.anim import ANIM_MS, FLIP_MIN_SCALE, ease_out
from chess_game.assets import load_images
from chess_game.bot_worker import BotWorker
from chess_game.clock import TIME_CONTROL_PRESETS, Clock
from chess_game.engine.bot import ChessBot
from chess_game.game import Game
from chess_game.input_handler import InputHandler
from chess_game.log import configure_logging, get_logger
from chess_game.render import arrows as render_arrows
from chess_game.render import board as render_board
from chess_game.render import clocks as render_clocks
from chess_game.render import history as render_history
from chess_game.render import menus as render_menus
from chess_game.render import overlays as render_overlays
from chess_game.render import trays as render_trays
from chess_game.render.aa import aa_rounded_rect, blit_button_backdrop
from chess_game.sound import SoundManager
from chess_game.state import GameState
from chess_game.stockfish_bot_worker import MAX_ELO, MIN_ELO, StockfishBotWorker
from chess_game.stockfish_download import StockfishDownloader
from chess_game.widgets import FOCUS_RING, FocusableRect, FocusGroup


def resource_path(relative: str) -> str:
    base = getattr(sys, '_MEIPASS', os.path.dirname(os.path.abspath(__file__ + '/..')))
    return os.path.join(base, relative)


# Minimum mouse movement (in pixels) before a mousedown is promoted to a drag.
# Below this, a press+release is treated as a pure click (preserving the
# existing click-to-select / click-to-move behaviour unchanged).
DRAG_THRESHOLD_PX = 5


class App:
    """Owns everything bootstrap() creates: screen, fonts, assets, sounds,
    the Game instance, and per-screen UI state that doesn't belong on Game
    (menu buttons, transient slider/picker rects)."""

    def __init__(self) -> None:
        self.logger = configure_logging()
        pygame.init()

        prefs = save_io.read_preferences()
        board_theme = prefs.get('board_theme') or 'white_green'
        arrow_theme = prefs.get('arrow_theme') or 'blue'
        reduced_motion = bool(prefs.get('reduced_motion', False))
        sound_enabled = bool(prefs.get('sound_enabled', True))
        stockfish_path = prefs.get('stockfish_path') or ''
        bot_engine_pref = prefs.get('bot_engine_pref') or 'native'
        if bot_engine_pref not in ('native', 'stockfish'):
            bot_engine_pref = 'native'
        bot_elo = int(prefs.get('bot_elo') or 1500)
        self._fullscreen = bool(prefs.get('fullscreen', False))
        if board_theme not in theme.BOARD_THEMES:
            board_theme = 'white_green'
        if arrow_theme not in theme.ARROW_THEMES:
            arrow_theme = 'blue'

        flags = pygame.SCALED
        if self._fullscreen:
            flags |= pygame.FULLSCREEN
        self.screen = pygame.display.set_mode(
            (theme.WIN_W, theme.WIN_H), flags, vsync=1
        )
        pygame.display.set_caption('Python Chess')
        self.board_surf = pygame.Surface((theme.BOARD_PX, theme.BOARD_PX), pygame.SRCALPHA)
        self._board_surf_dirty = True
        # P5: signature of the inputs last used to paint board_surf, so the
        # 64-square board can be skipped when nothing affecting its pixels
        # has changed. None forces a repaint on the first render.
        self._board_surf_signature: tuple | None = None
        # P3: a single reusable darkening veil for the board-flip animation,
        # refilled each frame instead of allocating a fresh SRCALPHA surface
        # for the ~600 ms flip duration.
        self._flip_veil_surf = pygame.Surface((theme.BOARD_PX, theme.BOARD_PX), pygame.SRCALPHA)

        self.fonts = theme.load_fonts()
        self.assets = load_images(resource_path)
        self.sounds = SoundManager(resource_path)
        self.sounds.set_muted(not sound_enabled)

        bot = ChessBot(max_depth=3, book_path=resource_path('data/book/gm2001.bin'))
        worker = BotWorker(bot)
        self.analysis_worker = AnalysisWorker(stockfish_path)
        stockfish_worker = StockfishBotWorker(stockfish_path)
        bot_elo = max(MIN_ELO, min(MAX_ELO, bot_elo))
        # Engine-vs-engine match: two more independent native bots (same
        # opening book as the BOT-mode bot above) and two more Stockfish
        # workers pointed at the same configured stockfish_path — kept
        # entirely separate from bot/worker/stockfish_worker above so a
        # BOT-mode game and an ENGINE_MATCH game can never share TT state
        # or a subprocess.
        em_white_bot = ChessBot(max_depth=3, book_path=resource_path('data/book/gm2001.bin'))
        em_black_bot = ChessBot(max_depth=3, book_path=resource_path('data/book/gm2001.bin'))
        em_white_stockfish_worker = StockfishBotWorker(stockfish_path)
        em_black_stockfish_worker = StockfishBotWorker(stockfish_path)
        self.game = Game(
            bot=bot, bot_worker=worker, stockfish_bot_worker=stockfish_worker,
            em_white_bot=em_white_bot, em_black_bot=em_black_bot,
            em_white_stockfish_worker=em_white_stockfish_worker,
            em_black_stockfish_worker=em_black_stockfish_worker,
            board_theme=board_theme,
            arrow_theme=arrow_theme, reduced_motion=reduced_motion,
            sound_enabled=sound_enabled,
            stockfish_path=stockfish_path,
            bot_engine_pref=bot_engine_pref, bot_elo=bot_elo,
        )
        self.game.piece_imgs = self.assets.piece_imgs

        self.menu_buttons = render_menus.make_menu_buttons()
        self.menu_focus = FocusGroup(self.menu_buttons)
        self.clock = pygame.time.Clock()
        self.input = InputHandler(self)

        # Transient per-screen UI rects (not part of Game; rebuilt every frame).
        self.picker_rects: dict = {}
        self.picker_back: pygame.Rect | None = None
        self.picker_focus = FocusGroup([])
        self.diff_back: pygame.Rect | None = None
        self.diff_confirm_rect: pygame.Rect | None = None
        self.diff_slider_rect: pygame.Rect | None = None
        self.diff_slider_info: tuple | None = None
        self.diff_slider_dragging = False
        self.diff_level = 5
        self.diff_focus = FocusGroup([])
        # History-panel per-ply rects and the "live" eval button rect,
        # rebuilt each frame in _render_game. Instance-level (not class-level)
        # so concurrent App instances in tests can't share one list.
        self._history_ply_rects: list = []
        self._live_btn_rect: pygame.Rect | None = None

        # Time-control preset picker (GameState.TIME_CONTROL_PICK), reached
        # from the home screen's Play a Friend card for a fresh PvP game. tc_choice
        # is initialised from the saved preference so re-opening the screen
        # remembers the last pick; it only ever changes via this screen.
        default_time_control = prefs.get('default_time_control') or 'none'
        if default_time_control not in render_menus.TIME_CONTROL_CHOICES:
            default_time_control = 'none'
        self.tc_choice = default_time_control
        # The value last confirmed on that screen; this, not the live picker
        # selection, is what gets persisted as the default.
        self.default_time_control = default_time_control
        self.tc_back: pygame.Rect | None = None
        self.tc_confirm_rect: pygame.Rect | None = None
        self.tc_choice_rects: dict = {}
        self.tc_focus = FocusGroup([])

        # Stockfish ELO sub-menu (GameState.STOCKFISH_DIFFICULTY) — same
        # shape as the diff_* block above, kept separate rather than
        # reusing it so switching engine preference mid-session can never
        # leave one screen's drag state bleeding into the other's.
        self.sf_diff_back: pygame.Rect | None = None
        self.sf_diff_confirm_rect: pygame.Rect | None = None
        self.sf_diff_slider_rect: pygame.Rect | None = None
        self.sf_diff_slider_info: tuple | None = None
        self.sf_diff_slider_dragging = False
        self.sf_diff_focus = FocusGroup([])

        # Engine Match setup screen (GameState.ENGINE_SETUP). Its custom
        # controls are rebuilt each frame, so their focus wrappers are too;
        # this keeps the two-column setup usable without a mouse just like
        # the other setup screens.
        self.em_setup_rects: dict = {}
        self.em_setup_slider_info: dict = {}
        self.em_setup_dragging_side: str | None = None  # None | "white" | "black"
        self.em_setup_focus = FocusGroup([])


        self.pref_back_rect: pygame.Rect | None = None
        self.pref_board_rects: dict = {}
        self.pref_arrow_rects: dict = {}
        self.pref_motion_rect: pygame.Rect | None = None
        self.pref_sound_rect: pygame.Rect | None = None
        self.pref_download_rect: pygame.Rect | None = None
        self.pref_engine_rects: dict = {}
        self.pref_focus = FocusGroup([])

        # Tab-cycling for the in-game action button row (Resign/Offer
        # Draw/Export PGN/Analysis toggle/Menu) in PVP and BOT — see
        # _render_game for where this is rebuilt each frame and
        # InputHandler._handle_game_event for where Enter/Space on a
        # focused button is read back. Not used in ENGINE_MATCH, which
        # has no human player to resign/offer a draw and keeps its own
        # separate (mouse-only, for now) Pause/Step controls.
        self.game_focus = FocusGroup([])

        # Stockfish auto-download status: 'idle'/'downloading'/'done'/'error'.
        # The downloader is polled each frame like the other worker threads.
        self.stockfish_downloader = StockfishDownloader()
        self.stockfish_download_status = 'idle'
        self.stockfish_download_error: str | None = None
        self.stockfish_download_verified = True

        self.menu_btn_ingame_rect: pygame.Rect | None = None
        self.gameover_btn_rects: dict | None = None
        self.overlay_cont_btn: pygame.Rect | None = None
        self.overlay_new_btn: pygame.Rect | None = None
        self.overlay_save_btn: pygame.Rect | None = None
        self.overlay_preferences_btn: pygame.Rect | None = None
        # Reduced 2-button variant of the overlay above, used only for
        # GameState.ENGINE_MATCH (see draw_engine_match_menu_overlay).
        self.em_overlay_export_btn: pygame.Rect | None = None
        self.em_overlay_quit_btn: pygame.Rect | None = None
        # The exact box rect drawn by draw_main_menu_overlay /
        # draw_engine_match_menu_overlay, used by InputHandler's
        # click-outside-to-close check so it can't drift from the drawn box
        # (the previous hardcoded 320x180 mismatched the drawn 320x220 box,
        # letting clicks in the bottom 40px close the overlay).
        self.main_menu_overlay_box: pygame.Rect | None = None
        self.em_menu_overlay_box: pygame.Rect | None = None
        self.confirm_yes_btn: pygame.Rect | None = None
        self.confirm_cancel_btn: pygame.Rect | None = None
        self._last_cursor = pygame.SYSTEM_CURSOR_ARROW
        self.pending_pgn_export_path: str | None = None

        self.pending_corrupt_error: str | None = None

        # In-game analysis toggle button rect (rebuilt every frame, like
        # menu_btn_ingame_rect) and the one-time "Stockfish not found"
        # modal's OK button rect.
        self.analysis_toggle_rect: pygame.Rect | None = None
        # Persistent top-right row buttons for Resign / Offer Draw / Export
        # PGN — rebuilt every frame like menu_btn_ingame_rect and
        # analysis_toggle_rect, but only in PVP/BOT (see _render_game):
        # there's no human to resign as or offer a draw to in ENGINE_MATCH,
        # and engine-vs-engine games have their own Export PGN button in
        # the reduced match-menu overlay instead. Reset to None outside
        # PVP/BOT so a stale rect from a previous game can't be clicked
        # after switching modes (mirrors em_pause_btn_rect/em_step_btn_rect's
        # own reset-when-not-applicable pattern).
        self.resign_btn_ingame_rect: pygame.Rect | None = None
        self.draw_btn_ingame_rect: pygame.Rect | None = None
        self.export_btn_ingame_rect: pygame.Rect | None = None
        # Pause/Resume and Step controls — only drawn/clickable in
        # GameState.ENGINE_MATCH (see the docstring on the drawing code
        # in _render_game for why: neither has meaning in PVP/BOT, where
        # a human is always the one deciding when to move).
        self.em_pause_btn_rect: pygame.Rect | None = None
        self.em_step_btn_rect: pygame.Rect | None = None
        self.pending_analysis_missing_modal: bool = False
        # Message for the "Stockfish unavailable" notice raised when a
        # Stockfish game falls back to the built-in engine, plus its OK rect.
        self.pending_engine_notice: str | None = None
        # (key, surface, rects) of the last preferences frame; see
        # _draw_preferences_cached.
        self._pref_screen_cache: (
            tuple[tuple[Any, ...], pygame.Surface, tuple[Any, ...]] | None
        ) = None
        self.engine_notice_ok_rect: pygame.Rect | None = None
        self.analysis_missing_ok_rect: pygame.Rect | None = None

        # Drag-and-drop state for moving pieces. drag_pending becomes
        # drag_active once the cursor moves past DRAG_THRESHOLD_PX.
        # A click remains a normal select/move if the threshold is not crossed.
        self.drag_pending: bool = False
        self.drag_active: bool = False
        self.drag_sq: int | None = None
        self.drag_pos: tuple[int, int] = (0, 0)
        self.drag_start_pos: tuple[int, int] = (0, 0)

    # ── Lifecycle helpers ───────────────────────────────────────────────────

    def start_game(self) -> None:
        self.game.start_game()
        self._board_surf_dirty = True
        self.game.launch_analysis(self.analysis_worker)

    def launch_bot_move(self) -> None:
        self.game.launch_bot_move()

    def _restart_analysis_if_enabled(self) -> None:
        """Restart engine analysis on the post-move position. Called after
        every move-application path (click-move, drag-move, promotion,
        bot-move) so the eval bar and PV arrows always reflect the
        current position, not a stale one."""
        self.game.launch_analysis(self.analysis_worker)

    def _toggle_analysis(self) -> None:
        """Toggle analysis mode and restart or cancel the worker as needed."""
        g = self.game
        g.analysis_enabled = not g.analysis_enabled
        if g.analysis_enabled:
            g.launch_analysis(self.analysis_worker)
            if not self.analysis_worker.engine_available and not g.analysis_missing_modal_shown:
                g.analysis_missing_modal_shown = True
                self.pending_analysis_missing_modal = True
        else:
            self.analysis_worker.cancel()
            g.analysis_epoch = None
            g.eval_bar_display_ratio = None
            g.clear_analysis_display()

    def _start_stockfish_download(self) -> None:
        """Kick off (or retry) downloading Stockfish into the same
        directory preferences.json and saved games already live in.
        No-op while a download is already in flight."""
        if self.stockfish_downloader.busy:
            return
        self.stockfish_download_status = 'downloading'
        self.stockfish_download_error = None
        install_dir = save_io.get_save_dir() / 'stockfish'
        self.stockfish_downloader.start(install_dir)

    def _poll_stockfish_download(self) -> None:
        """Poll the downloader and apply its result when finished."""
        result = self.stockfish_downloader.take_result()
        if result is None:
            return
        path, error = result
        g = self.game
        if error is not None:
            self.stockfish_download_status = 'error'
            self.stockfish_download_error = error
            return

        self.stockfish_download_status = 'done'
        self.stockfish_download_error = None
        self.stockfish_download_verified = self.stockfish_downloader.verified
        assert path is not None
        g.stockfish_path = path
        # The old engine (if any) may be pointed at a different, possibly
        # now-broken path; close it so the next analysis start re-opens
        # fresh against the new binary rather than continuing to use a
        # stale process or a worker that's permanently given up after an
        # earlier failed popen_uci attempt.
        self.analysis_worker.stop_engine()
        self.analysis_worker.set_engine_path(path)
        # The bot and engine-match workers have their own UCI subprocesses;
        # point them at the freshly downloaded binary too. Preload only the
        # active bot engine, so download completion itself remains responsive.
        for worker in (
            g.stockfish_bot_worker,
            g.em_white_stockfish_worker,
            g.em_black_stockfish_worker,
        ):
            worker.stop_engine()
            worker.set_engine_path(path)
        if g.bot_engine_pref == 'stockfish':
            g.stockfish_bot_worker.preload()
        g.analysis_missing_modal_shown = False
        self._persist_window_prefs()
        if g.analysis_enabled:
            g.launch_analysis(self.analysis_worker)

    def write_save(self) -> None:
        if self.game.adapter is None:
            return
        g = self.game
        assert g.adapter is not None
        # Engine-vs-engine games are intentionally never persisted as
        # resumable saves (see Game's em_* fields docstring and
        # _apply_engine_match_move's own "deliberately does not call
        # write_save" note). Without this guard the crash handler
        # (_handle_crash) would classify ENGINE_MATCH as 'pvp' below and
        # clobber the player's real PvP save with engine-match moves.
        if g.state == GameState.ENGINE_MATCH:
            return
        mode = 'bot' if g.state == GameState.BOT else 'pvp'
        if mode == 'bot':
            save_io.write_save(mode, list(g.adapter.board.move_stack), g.player_color, g.bot_level)
            return
        time_control = None
        white_ms = black_ms = active_side = None
        if g.clock is not None:
            time_control = g.time_control
            white_ms = g.clock.remaining(chess.WHITE)
            black_ms = g.clock.remaining(chess.BLACK)
            active_side = 'black' if g.clock.active == chess.BLACK else 'white'
        save_io.write_save(
            mode, list(g.adapter.board.move_stack), g.player_color, g.bot_level,
            time_control=time_control, white_time_ms=white_ms,
            black_time_ms=black_ms, active_side=active_side,
        )

    def export_pgn(self) -> None:
        """Export the current game's move history to a PGN file.

        Fire-and-forget, same as write_save(): on failure the error is
        logged but not surfaced as a blocking modal, since losing a PGN
        export (the JSON save still exists) isn't as consequential as
        losing the save itself.
        """
        if self.game.adapter is None:
            return
        mode = 'bot' if self.game.state == GameState.BOT else 'pvp'
        path = save_io.pgn_export_path()
        try:
            save_io.export_pgn(
                self.game.adapter, path,
                mode, self.game.player_color, self.game.bot_level,
            )
        except OSError:
            self.logger.exception('Failed to export PGN')

    def export_engine_match_pgn(self) -> None:
        """Export the current engine-vs-engine game's move history to a
        PGN file, labelling both sides with their actual engine
        configuration (e.g. "Native (depth 5)" / "Stockfish (ELO 1800)")
        rather than routing through save_io.export_pgn, which always
        labels both PVP/BOT sides "Player"/"Bot" — neither is correct
        here since there's no human player on either side. Uses
        chess.pgn directly, the same library save_io.export_pgn itself
        wraps, just with headers this mode actually needs.
        """
        g = self.game
        if g.adapter is None:
            return

        game = chess.pgn.Game()
        game.headers['White'] = g.engine_match_label('white')
        game.headers['Black'] = g.engine_match_label('black')
        game.headers['Event'] = 'Engine Match'
        game.headers['Result'] = g.adapter.board.result(claim_draw=True)
        node: chess.pgn.GameNode = game
        for move in g.adapter.board.move_stack:
            node = node.add_variation(move)

        path = save_io.pgn_export_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                print(game, file=f)
        except OSError:
            self.logger.exception('Failed to export engine-match PGN')

    def stop_engine_match(self) -> None:
        """Cancel both sides' engine-match workers. Called when quitting
        an in-progress match back to the menu — there's no save to
        write first (see Game's em_* fields docstring), so this is just
        cleanup, unlike write_save()-then-quit on the PVP/BOT path.

        Also stops the two engine-match Stockfish subprocesses so they
        don't linger (consuming memory) while the user is back at the
        menu; they're reopened lazily on the next match's first move."""
        g = self.game
        g.em_white_native_worker.cancel()
        g.em_white_native_worker.join(timeout=2.0)
        g.em_black_native_worker.cancel()
        g.em_black_native_worker.join(timeout=2.0)
        # stop_engine() also cancels + joins the worker's search thread.
        g.em_white_stockfish_worker.stop_engine()
        g.em_black_stockfish_worker.stop_engine()

    def safe_read_save(self, mode: str):
        """Returns SaveData, or None, or sets pending_corrupt_error and
        returns None if the save is corrupt (never silently treated
        as 'no save')."""
        try:
            return save_io.read_save(mode)
        except save_io.CorruptSaveError:
            self.pending_corrupt_error = 'Your saved game could not be read.'
            return None
        except Exception:
            # read_save converts every failure it knows about into
            # CorruptSaveError. Anything else is an oversight in the reader;
            # it must still end in a notice for the player, never in the
            # crash handler, because the save file is the player's data and
            # nothing about reading it justifies taking the app down.
            get_logger().exception('Unexpected error reading the %s save', mode)
            self.pending_corrupt_error = 'Your saved game could not be read.'
            return None

    def continue_saved_game(self, save_data: save_io.SaveData, mode: GameState) -> None:
        if mode == GameState.BOT:
            self.game.player_color = save_data.color
            self.game.board_flipped = (save_data.color == 'black')
            self.game.bot_level = save_data.level
            self.diff_level = save_data.level
        else:
            # PvP auto-flip: orient the board so the player whose turn it is
            # sits at the bottom. White to move = not flipped; Black to move
            # = flipped. The turn is determined after replaying the moves
            # below, so set a placeholder here and correct it afterwards.
            self.game.board_flipped = False
        self.game.state = mode
        self.start_game()
        assert self.game.adapter is not None  # guaranteed by start_game() above
        for move in save_data.moves:
            if move in self.game.adapter.board.legal_moves:
                self.game.adapter.apply_move(move)
        if mode == GameState.PVP and not self.game.adapter.is_game_over:
            # Orient for the side to move (Black to move = flipped).
            self.game.board_flipped = (self.game.adapter.turn == 'black')
        if mode == GameState.PVP:
            self._restore_clock_from_save(save_data)
        if mode == GameState.BOT and not self.game.adapter.is_game_over:
            if self.game.adapter.turn != self.game.player_color:
                self.launch_bot_move()
        self.write_save()

    def _restore_clock_from_save(self, save_data: save_io.SaveData) -> None:
        """Reconstruct g.clock from a resumed PvP save's persisted clock
        fields, or leave it untimed if the save predates time controls
        (version-1 saves, or a version-2 save written with time_control
        = None for an untimed game).

        _last_tick_ms is left at its post-construction default of None
        (see Clock.__init__/.switch), so the very next tick() call treats
        "now" as the baseline instead of subtracting the real-world gap
        between when the game was saved and when it's being resumed.
        """
        g = self.game
        if save_data.time_control is None:
            g.time_control = None
            g.clock = None
            return
        if save_data.time_control not in TIME_CONTROL_PRESETS:
            g.time_control = None
            g.clock = None
            return
        _initial_s, increment_s = TIME_CONTROL_PRESETS[save_data.time_control]
        white_ms = save_data.white_time_ms
        black_ms = save_data.black_time_ms
        if white_ms is None or black_ms is None:
            g.time_control = None
            g.clock = None
            return
        clock = Clock(initial_ms=white_ms, increment_ms=increment_s * 1000)
        clock.times[chess.WHITE] = white_ms
        clock.times[chess.BLACK] = black_ms
        clock.active = chess.BLACK if save_data.active_side == 'black' else chess.WHITE
        g.time_control = save_data.time_control
        g.clock = clock


    def _maybe_arm_pvp_flip(self, now_ms: int) -> None:
        """Arm a board-flip animation once the move-slide finishes.

        The target orientation is derived from the current turn.
        """
        g = self.game
        if not g.pending_pvp_flip:
            return
        # Wait until the move slide has finished so the piece lands before
        # the board starts rotating.
        if g.anim is not None and g.anim.is_animating(now_ms):
            return
        # If a previous flip is still in-flight, cancel it and arm a fresh
        # one with the correct target. The old flip's midpoint swap may or
        # may not have fired — it doesn't matter, because the new flip will
        # SET the board to the correct absolute orientation at its midpoint
        # (and at completion as a safety net).
        if g.flip is not None and g.flip.is_active(now_ms):
            g.flip = None
            g.flip_swapped = False
        g.pending_pvp_flip = False
        # Absolute target: Black to move → board flipped so Black sits at
        # the bottom. This is computed at flip-arm time from the live turn,
        # so it's always correct regardless of how many flips queued up.
        assert g.adapter is not None
        target_flipped = (g.adapter.turn == 'black')
        g.start_flip(now_ms, target_flipped)

    def _enforce_pvp_orientation(self, now_ms: int) -> None:
        """Force the board orientation to match the current PVP turn.

        Only runs when no flip or move animation is active.
        """
        g = self.game
        if g.state != GameState.PVP or g.adapter is None:
            return
        # Don't interfere while a flip is in-flight or pending — those will
        # set the correct orientation themselves.
        if g.flip is not None and g.flip.is_active(now_ms):
            return
        if g.pending_pvp_flip:
            return
        # Don't interfere while a move slide is animating — the flip will
        # arm after it finishes.
        if g.anim is not None and g.anim.is_animating(now_ms):
            return
        # Don't interfere during review mode or game-over.
        if g.review.active or g.game_over:
            return
        correct = (g.adapter.turn == 'black')
        if g.board_flipped != correct:
            g.board_flipped = correct

    # ── Fullscreen toggle ──────────────────────────────────────────────────

    def _toggle_fullscreen(self) -> None:
        """Toggle between windowed and fullscreen via F11.

        Uses pygame.display.toggle_fullscreen() which flips the mode
        in-place without recreating the display surface — no renderer
        teardown, no flashing. Falls back to set_mode with the new flags
        if the in-place toggle fails (rare).
        """
        self._fullscreen = not self._fullscreen
        try:
            result = pygame.display.toggle_fullscreen()
            if result == 1:
                self._persist_window_prefs()
                return
        except pygame.error:
            pass

        # Fallback: recreate the display with the new flags. We must
        # quit/init the display to avoid the "failed to create renderer"
        # error on Windows when reusing SCALED.
        flags = pygame.SCALED
        if self._fullscreen:
            flags |= pygame.FULLSCREEN
        pygame.display.quit()
        pygame.display.init()
        self.screen = pygame.display.set_mode(
            (theme.WIN_W, theme.WIN_H), flags, vsync=1
        )
        pygame.display.set_caption('Python Chess')
        # Re-convert piece images to the new display's pixel format.
        self.assets = load_images(resource_path)
        self.game.piece_imgs = self.assets.piece_imgs
        # The new piece images have a different identity (and pixel format),
        # so force the cached board surface to repaint on the next frame.
        self._board_surf_dirty = True
        self._board_surf_signature = None
        self._persist_window_prefs()

    def _persist_window_prefs(self) -> None:
        """Save the fullscreen state to preferences."""
        self.persist_preferences()

    def persist_preferences(self) -> None:
        """Write every preference from its single source of truth.

        All preference writers go through here. The file is rewritten whole
        on every save, so a writer that forgot one field (as two of them once
        did with the default time control) silently reset it to its default.
        """
        g = self.game
        save_io.write_preferences(
            g.board_theme, g.arrow_theme, g.reduced_motion, self._fullscreen,
            g.stockfish_path, g.bot_engine_pref, g.bot_elo,
            default_time_control=self.default_time_control, sound_enabled=g.sound_enabled,
        )

    def _shutdown_workers(self) -> None:
        """Full best-effort shutdown of every background worker, UCI
        subprocess, and Polyglot book reader. Idempotent — safe to call
        twice (e.g. from the QUIT handler and again from run()'s finally).
        Each step is independently guarded so one failure can't prevent
        the rest from running.

        Before this, app exit cancelled/joined the native search workers
        but leaked: the BOT-mode Stockfish subprocess (never stop_engine'd),
        the two engine-match Stockfish subprocesses (only cancel'd, never
        quit), and all three ChessBots' Polyglot memory-mapped book readers
        (never closed)."""
        g = self.game
        # Native search workers: cancel + join.
        for worker in (g.bot_worker, g.em_white_native_worker, g.em_black_native_worker):
            try:
                worker.cancel()
                worker.join(timeout=2.0)
            except Exception:
                self.logger.exception("Error shutting down native worker")
        # Stockfish subprocess workers: cancel + join + quit the process.
        for sf_worker in (g.stockfish_bot_worker, g.em_white_stockfish_worker,
                          g.em_black_stockfish_worker):
            try:
                sf_worker.stop_engine()
            except Exception:
                self.logger.exception("Error shutting down Stockfish worker")
        # Analysis worker (closes its own UCI subprocess).
        try:
            self.analysis_worker.stop_engine()
        except Exception:
            self.logger.exception("Error shutting down analysis worker")
        # Close the Polyglot memory-mapped book readers on the three
        # ChessBot instances (close_book closes without reopening).
        for bot in (g.bot, g.em_white_bot, g.em_black_bot):
            try:
                bot.close_book()
            except Exception:
                self.logger.exception("Error closing opening book")

    # ── Bootstrap entry point ───────────────────────────────────────────────

    def run(self) -> None:
        try:
            try:
                while True:
                    self._frame()
            except SystemExit:
                raise
            except Exception as exc:
                self._handle_crash(exc)
        finally:
            self._shutdown_workers()

    def _handle_crash(self, exc: BaseException) -> None:
        """Last-resort handler for an exception that escaped the frame
        loop. Never lets a *second* unhandled exception replace the
        original one — every step here is best-effort and independently
        guarded, since we have no idea what state the app is in.

        Order of operations, each independent of the last succeeding:
          1. Print the full traceback to stderr (CLI debug output) so a
             developer running the app from a terminal sees the crash
             immediately, alongside the file logger's own record.
          2. Log the full traceback (the file logger from log.py) for
             durable, on-disk diagnostics.
          3. Try to save the game one more time. write_save() is already
             called after every completed move, so this is a belt-and-
             braces attempt, not the only thing standing between the
             player and a lost game.
          4. Show a plain-pygame error screen (no render/ module calls —
             those are exactly what might have just crashed) so the
             player sees *something* other than the window silently
             disappearing, and knows their progress up to the last move
             is safe on disk.
          5. Exit with a nonzero status so a wrapping process/launcher
             (or a test) can tell this wasn't a normal quit.
        """
        # Print the crash to the CLI (stderr) for immediate debug visibility.
        tb_lines = traceback.format_exception(type(exc), exc, exc.__traceback__)
        sys.stderr.write(
            "\n===== Python Chess crashed =====\n"
            + "".join(tb_lines)
            + "================================\n\n"
        )
        try:
            sys.stderr.flush()
        except Exception:
            pass

        self.logger.exception("Unhandled exception escaped the main loop")

        try:
            self.write_save()
        except Exception:
            self.logger.exception("Final save attempt during crash handling also failed")

        try:
            self._show_crash_screen()
        except Exception:
            self.logger.exception("Crash screen itself failed to display")

        sys.exit(1)

    def _show_crash_screen(self) -> None:
        """Plain pygame.font/pygame.draw only — deliberately independent
        of every chess_game.render module, since draw_board/draw_menus/
        etc. are exactly the code that might have just thrown. Stays on
        screen until the player closes the window or presses a key/
        clicks, rather than flashing for one frame before the process
        exits.
        """
        screen = self.screen
        w, h = screen.get_size()
        title_font = pygame.font.SysFont('Arial', 28, bold=True)
        body_font = pygame.font.SysFont('Arial', 16)

        lines = [
            "Something went wrong and Python Chess needs to close.",
            "",
            "Your game was saved through your last completed move —",
            "reopening the app will offer to resume it.",
            "",
            "Press any key, click, or close this window to exit.",
        ]

        screen.fill((22, 22, 22))
        title = title_font.render("Unexpected error", True, (230, 120, 120))
        screen.blit(title, title.get_rect(center=(w // 2, h // 2 - 90)))
        for i, line in enumerate(lines):
            surf = body_font.render(line, True, (210, 210, 210))
            screen.blit(surf, surf.get_rect(center=(w // 2, h // 2 - 20 + i * 26)))
        pygame.display.flip()

        waiting = True
        while waiting:
            for event in pygame.event.get():
                if event.type in (pygame.QUIT, pygame.KEYDOWN, pygame.MOUSEBUTTONDOWN):
                    waiting = False
            pygame.time.wait(50)

    def _frame(self) -> None:
        dt = self.clock.tick(60)
        mx, my = pygame.mouse.get_pos()

        # Safety net: if a drag is armed or active but the left mouse button
        # is no longer held, the mouseup was swallowed by an overlay or
        # state transition. Clear the stale drag state so the next press
        # starts cleanly and no piece is left "stuck" to the cursor.
        if (self.drag_pending or self.drag_active) and not pygame.mouse.get_pressed()[0]:
            self.input._reset_drag()

        self.game.think_timer += dt
        if self.game.think_timer >= 500:
            self.game.think_dots += 1
            self.game.think_timer = 0

        for event in pygame.event.get():
            # Refresh the mouse position from the event itself for mouse
            # events, rather than reusing the frame-start position captured
            # once above. At 60 fps the frame-start pos can be ~16 ms stale,
            # so a fast click could otherwise land on the wrong button. Non
            # -mouse events (keyboard) keep the last known position, which
            # they only use for hover-style checks. Tests that drive
            # _handle_event directly already pass a matching (x, y), so this
            # only changes the real main-loop path for the better.
            if event.type in (pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP,
                              pygame.MOUSEMOTION):
                mx, my = event.pos
            self._handle_event(event, mx, my)

        self._apply_bot_move()
        self._apply_engine_match_move()
        self._tick_chess_clock()
        self.game.poll_analysis(self.analysis_worker)
        self._poll_stockfish_download()
        # Arm any pending board flip once the move slide has finished, then
        # advance any in-flight flip animation. The board rotates between
        # turns so each player sits at the bottom on their move.
        now = pygame.time.get_ticks()
        self._maybe_arm_pvp_flip(now)
        self.game.update_flip(now)
        # Final safety net: if no flip is in-flight or pending and no move
        # slide is animating in PvP mode, force the board orientation to
        # match the current turn. This catches any edge case where rapid
        # moves left the board in the wrong orientation — the player will
        # see a one-frame snap to the correct view rather than a stale view.
        self._enforce_pvp_orientation(now)
        self._render(dt)
        self._update_cursor(*pygame.mouse.get_pos())
        pygame.display.flip()

    # ── Event dispatch ──────────────────────────────────────────────────────
    # Full per-screen handler tree lives in InputHandler (chess_game/input_handler.py).

    def _handle_event(self, event: pygame.event.Event, mx: int, my: int) -> None:
        self.input.handle_event(event, mx, my)

    # ── Bot move application ────────────────────────────────────────────────

    def _apply_bot_move(self) -> None:
        g = self.game
        if g.state != GameState.BOT:
            return
        assert g.adapter is not None
        is_animating = g.anim is not None and g.anim.is_animating(pygame.time.get_ticks())
        if is_animating or g.review.active:
            return
        if self._fall_back_if_stockfish_unavailable():
            return
        move = g.poll_bot_move()
        if move and move in g.adapter.board.legal_moves:
            piece = g.adapter.board.piece_at(move.from_square)
            img = g.piece_imgs.get((piece.piece_type, piece.color)) if piece else None
            result = g.adapter.apply_move(move)
            g.start_anim(g.adapter.anim_from, g.adapter.anim_to, img)
            is_check = g.adapter.check_square is not None
            is_over = g.adapter.is_game_over
            self.sounds.play_for_move_result(result, is_check=is_check, is_game_over=is_over)
            self.write_save()
            self._restart_analysis_if_enabled()

    def _fall_back_if_stockfish_unavailable(self) -> bool:
        """If the Stockfish worker could not start, finish this game with the
        built-in engine and tell the player why. Returns True when it did,
        so the caller skips polling this frame.

        Without this the worker reports "no move, not thinking" forever and
        the player is left waiting on a board that never answers.
        """
        g = self.game
        worker = g.stockfish_bot_worker
        if (not g.uses_stockfish or g.bot_epoch is None or worker.thinking
                or worker.engine_available):
            return False
        assert g.adapter is not None
        reason = worker.missing_reason or 'The Stockfish engine could not be started.'
        self.logger.warning('Stockfish unavailable, using the built-in engine: %s', reason)
        g.bot_engine_fallback = True
        self.pending_engine_notice = (
            f'{reason} This game continues with the built-in engine.'
        )
        if not g.adapter.is_game_over and g.adapter.turn != g.player_color:
            g.launch_bot_move()
        return True

    def _apply_engine_match_move(self) -> None:
        """Per-frame poll for GameState.ENGINE_MATCH — mirrors
        _apply_bot_move's animation/review guard and move-application
        shape, but polls whichever of the two sides is actually on move
        (both are engines; there's no human turn to wait for). Once a
        move lands, the *other* side's think is launched on a later
        frame (not launched directly from here — see the "does not
        launch" note below), keeping the match running on its own with
        no further input needed, unless paused.

        Respects Game.em_paused / em_step_requested: pausing lets any
        currently in-flight search finish and applies that move
        (interrupting a live search mid-computation wastes the work for
        no benefit), but withholds launching the *next* side's think
        until Resume (em_paused cleared) or Step (one-shot
        em_step_requested) — see the "nothing in flight" branch below,
        which is the single place that decision is made.

        Deliberately does not call write_save(): engine-vs-engine games
        are not persisted as resumable saves (see Game's em_* fields
        docstring) — only "Export PGN" from the in-game menu is available,
        matching chess_game.engine.match's own fire-and-forget philosophy
        rather than adding a third save-schema slot for a mode with no
        "continue where I left off" need.
        """
        g = self.game
        if g.state != GameState.ENGINE_MATCH:
            return
        assert g.adapter is not None
        if g.game_over:
            return
        # g.game_over is set during _render_game, which runs *after* this in
        # the frame loop. Also guard on the adapter's own terminal-state
        # check so the first frame after a game-ending move doesn't launch a
        # search on a checkmated/stalemated position (a useless worker that
        # returns None and is discarded next frame anyway).
        if g.adapter.is_game_over:
            g.game_over = True
            return
        is_animating = g.anim is not None and g.anim.is_animating(pygame.time.get_ticks())
        if is_animating or g.review.active:
            return

        if g.em_forfeit is not None:
            self._end_engine_match_as_forfeit()
            return

        to_move = "white" if g.adapter.board.turn == chess.WHITE else "black"
        to_move_epoch = g.em_white_epoch if to_move == "white" else g.em_black_epoch

        if to_move_epoch is None:
            # Nothing in flight for the side to move — this happens right
            # after Start Match (nobody has been launched yet outside of
            # _confirm_engine_match_setup's own initial launch), and after
            # a paused match sat still with no pending search. Only start
            # thinking if we're not paused, or if paused a Step was
            # explicitly requested (consumed immediately so holding the
            # button or a stray extra click doesn't queue multiple steps).
            if g.em_paused and not g.em_step_requested:
                return
            g.em_step_requested = False
            g.launch_engine_match_move(to_move)
            return

        move = g.poll_engine_match_move(to_move)
        if g.em_forfeit is not None:
            self._end_engine_match_as_forfeit()
            return
        if move is None:
            return  # still thinking
        if move not in g.adapter.board.legal_moves:
            # Defensive: never trust an external process (Stockfish) or
            # even the native engine blindly — an illegal move must end
            # the match cleanly rather than corrupt adapter/board state,
            # exactly like chess_game.engine.match.play_game's own
            # illegal-move guard.
            self.logger.error(
                "Engine match: %s side returned illegal move %s in position %s",
                to_move, move.uci(), g.adapter.board.fen(),
            )
            g.em_forfeit = to_move
            self._end_engine_match_as_forfeit()
            return

        piece = g.adapter.board.piece_at(move.from_square)
        img = g.piece_imgs.get((piece.piece_type, piece.color)) if piece else None
        result = g.adapter.apply_move(move)
        g.start_anim(g.adapter.anim_from, g.adapter.anim_to, img)
        is_check = g.adapter.check_square is not None
        is_over = g.adapter.is_game_over
        self.sounds.play_for_move_result(result, is_check=is_check, is_game_over=is_over)
        self._restart_analysis_if_enabled()
        g.clear_engine_match_epoch(to_move)
        # Deliberately does not launch the next side's think here: the
        # top-of-function check above (to_move_epoch is None) runs again
        # next frame for whichever side is now to move, and decides
        # whether to launch it — respecting em_paused/em_step_requested
        # in exactly one place instead of duplicating that decision here
        # as well. A step that was just consumed to produce this move
        # does not carry over to trigger a second move.

    def _end_engine_match_as_forfeit(self) -> None:
        """End the match when a side's engine turned out to be
        unavailable (Stockfish failed to launch) or returned an illegal
        move — same shape as Game.resign()'s bookkeeping, but there's no
        "resigning player" to attribute it to in the same sense, so the
        message names the engine's color directly."""
        g = self.game
        if g.game_over or g.em_forfeit is None:
            return
        winner = "Black" if g.em_forfeit == "white" else "White"
        g.winner_result = (f"{winner} Wins!", "by Forfeit")
        g.game_over = True

    def _tick_chess_clock(self) -> None:
        """Advance the PvP chess clock once per frame and handle flag-fall.

        Gated like _apply_bot_move's animation guard, plus the PVP-only and
        game-over checks: the clock must not run during animation or once
        the game has already ended (either by a normal result or by an
        earlier flag-fall on a previous frame).

        Review mode does not pause it. Looking at earlier moves is not a
        pause in a real game, and freezing the display only to charge all
        the elapsed time in one jump when review closes misleads the player
        about how much time remains.

        No-op whenever g.clock is None, which covers both untimed PvP
        games and every bot game (bot games never have a clock at all -
        see Game.maybe_create_clock / App._confirm_time_control).
        """
        g = self.game
        if g.state != GameState.PVP or g.clock is None:
            return
        if g.game_over:
            return
        is_animating = g.anim is not None and g.anim.is_animating(pygame.time.get_ticks())
        if is_animating:
            return
        g.tick_clock(pygame.time.get_ticks())
        if g.game_over:
            # Flag-fall just ended the game this frame - persist it like
            # any other game-ending move, and stop ticking further (tick_clock
            # already no-ops once Clock itself is flagged, but write_save
            # here keeps the saved clock state consistent with game_over).
            self.write_save()

    # ── Rendering ────────────────────────────────────────────────────────────

    # NOTE: _history_ply_rects / _live_btn_rect used to be class-level
    # attributes (shared across all App instances until the first render
    # shadowed them with an instance attribute). They are now initialised
    # per-instance in __init__ — see the assignment block there.

    def _popup_active(self) -> bool:
        """True if any modal popup/overlay is currently on screen.

        When this returns True, hover highlighting on the base screen layer
        is suppressed (the mouse position is reported as off-screen to the
        draw functions) so elements behind the popup don't light up as the
        cursor moves over them.
        """
        g = self.game
        return (self.pending_corrupt_error is not None
                or self.pending_analysis_missing_modal
                or self.pending_engine_notice is not None
                or g.continue_new_overlay
                or g.main_menu_overlay
                or g.confirm_dialog is not None)

    def _draw_focus_ring(self, focus_group: FocusGroup) -> None:
        """Draw a visible focus ring around the currently focused widget for
        screens that draw their own custom rects (not Button.draw())."""
        if 0 <= focus_group.index < len(focus_group.widgets):
            focused = focus_group.widgets[focus_group.index]
            aa_rounded_rect(self.screen, FOCUS_RING, focused.rect, 8, width=3)

    def _update_cursor(self, mx: int, my: int) -> None:
        """Show a hand cursor over anything clickable, an arrow otherwise.

        Reuses the same rect collections already assembled this frame for
        click handling and focus rings (the *_focus FocusGroups for the
        picker/menu screens, and the individual rect attributes for
        popups and the in-game HUD/history panel), so this can't drift
        out of sync with what's actually clickable.
        """
        g = self.game
        rects: list[pygame.Rect | None] = []

        if g.confirm_dialog is not None:
            rects += [self.confirm_yes_btn, self.confirm_cancel_btn]
        elif g.continue_new_overlay:
            rects += [self.overlay_cont_btn, self.overlay_new_btn]
        elif g.main_menu_overlay and g.state == GameState.ENGINE_MATCH:
            rects += [self.em_overlay_export_btn, self.em_overlay_quit_btn]
        elif g.main_menu_overlay:
            rects += [self.overlay_save_btn, self.overlay_preferences_btn]
        elif self.pending_analysis_missing_modal:
            rects.append(self.analysis_missing_ok_rect)
        elif self.pending_engine_notice is not None:
            rects.append(self.engine_notice_ok_rect)
        elif self.pending_corrupt_error is None:
            focus_group = self.input._focus_group_for_state(g.state)
            if focus_group is not None:
                rects += [w.rect for w in focus_group.widgets]
            if g.state in (GameState.PVP, GameState.BOT, GameState.ENGINE_MATCH):
                rects += [self.menu_btn_ingame_rect, self.analysis_toggle_rect]
                if g.state == GameState.ENGINE_MATCH:
                    rects.append(self.em_pause_btn_rect)
                    if g.em_paused:
                        rects.append(self.em_step_btn_rect)
                else:
                    rects += [self.resign_btn_ingame_rect, self.draw_btn_ingame_rect,
                              self.export_btn_ingame_rect]
                if g.review.active:
                    rects.append(self._live_btn_rect)
                rects += [rect for rect, _ply in self._history_ply_rects]
                if g.adapter is not None and g.adapter.promotion_pending:
                    rects += [rect for rect, _pt in g.promo_rects]
                if g.game_over and self.gameover_btn_rects:
                    rects += list(self.gameover_btn_rects.values())

        hovering = any(r is not None and r.collidepoint(mx, my) for r in rects)
        cursor = pygame.SYSTEM_CURSOR_HAND if hovering else pygame.SYSTEM_CURSOR_ARROW
        if cursor != self._last_cursor:
            pygame.mouse.set_cursor(pygame.SYSTEM_CURSOR_HAND if hovering else pygame.SYSTEM_CURSOR_ARROW)
            self._last_cursor = cursor

    def _render(self, dt: int) -> None:
        # When a popup is active, suppress hover highlighting on the base
        # screen by temporarily making the mouse position read as off-screen.
        # The draw functions all call pygame.mouse.get_pos() for hover
        # detection, so this cleanly disables hover without changing any
        # signatures. The real mouse position is restored before drawing
        # the popup layer itself (so the popup's own buttons still hover).
        popup_before = self._popup_active()
        real_get_pos = pygame.mouse.get_pos
        if popup_before:
            pygame.mouse.get_pos = lambda: (-9999, -9999)
        try:
            self._render_base(dt)
        finally:
            pygame.mouse.get_pos = real_get_pos
        # Now draw the popup layer (if any) with the real mouse position.
        self._render_popups(dt)

    def _render_base(self, dt: int) -> None:
        g = self.game
        if g.state == GameState.MENU:
            render_menus.draw_menu(self.screen, self.menu_buttons, self.fonts)
        elif g.state == GameState.TIME_CONTROL_PICK:
            self.tc_back, self.tc_confirm_rect, self.tc_choice_rects = (
                render_menus.draw_time_control_picker(self.screen, self.tc_choice, self.fonts)
            )
            tc_focusables = [FocusableRect(self.tc_back, 'back')] + [
                FocusableRect(rect, ('choice', key)) for key, rect in self.tc_choice_rects.items()
            ] + [FocusableRect(self.tc_confirm_rect, 'confirm')]
            self.tc_focus.rebuild(tc_focusables)
            self._draw_focus_ring(self.tc_focus)
        elif g.state == GameState.COLOR_PICK:
            self.picker_rects, self.picker_back = render_menus.draw_color_picker(
                self.screen, self.fonts, self.assets.king_imgs
            )
            picker_focusables = [FocusableRect(self.picker_back, 'back')] + [
                FocusableRect(rect, color) for color, rect in self.picker_rects.items()
            ]
            self.picker_focus.rebuild(picker_focusables)
            self._draw_focus_ring(self.picker_focus)
        elif g.state == GameState.DIFFICULTY:
            (self.diff_back, self.diff_confirm_rect,
             self.diff_slider_rect, self.diff_slider_info) = render_menus.draw_difficulty(
                self.screen, self.diff_level, self.fonts
            )
            self.diff_focus.rebuild([
                FocusableRect(self.diff_back, 'back'),
                FocusableRect(self.diff_confirm_rect, 'confirm'),
            ])
            self._draw_focus_ring(self.diff_focus)
        elif g.state == GameState.STOCKFISH_DIFFICULTY:
            (self.sf_diff_back, self.sf_diff_confirm_rect,
             self.sf_diff_slider_rect, self.sf_diff_slider_info) = render_menus.draw_stockfish_difficulty(
                self.screen, g.bot_elo, self.fonts
            )
            self.sf_diff_focus.rebuild([
                FocusableRect(self.sf_diff_back, 'back'),
                FocusableRect(self.sf_diff_confirm_rect, 'confirm'),
            ])
            self._draw_focus_ring(self.sf_diff_focus)
        elif g.state == GameState.ENGINE_SETUP:
            self.em_setup_rects, self.em_setup_slider_info = render_menus.draw_engine_match_setup(
                self.screen, g.em_white_kind, g.em_white_level, g.em_white_elo,
                g.em_black_kind, g.em_black_level, g.em_black_elo, self.fonts,
            )
            setup_focusables = [FocusableRect(self.em_setup_rects['back'], ('back',))]
            for side in ('white', 'black'):
                setup_focusables += [
                    FocusableRect(self.em_setup_rects[f'{side}_engine']['native'], ('engine', side, 'native')),
                    FocusableRect(self.em_setup_rects[f'{side}_engine']['stockfish'], ('engine', side, 'stockfish')),
                    FocusableRect(self.em_setup_rects[f'{side}_slider'], ('slider', side)),
                ]
            setup_focusables.append(FocusableRect(self.em_setup_rects['confirm'], ('confirm',)))
            self.em_setup_focus.rebuild(setup_focusables)
            self._draw_focus_ring(self.em_setup_focus)
        elif g.state == GameState.PREFERENCES:
            (self.pref_back_rect, self.pref_board_rects,
             self.pref_arrow_rects, self.pref_motion_rect,
             self.pref_download_rect, self.pref_engine_rects,
             self.pref_sound_rect) = self._draw_preferences_cached()
            pref_focusables = [FocusableRect(self.pref_back_rect, ('back', None))]
            pref_focusables += [
                FocusableRect(rect, ('board', name)) for name, rect in self.pref_board_rects.items()
            ]
            pref_focusables += [
                FocusableRect(rect, ('arrow', name)) for name, rect in self.pref_arrow_rects.items()
            ]
            pref_focusables.append(FocusableRect(self.pref_motion_rect, ('motion', None)))
            pref_focusables.append(FocusableRect(self.pref_sound_rect, ('sound', None)))
            pref_focusables += [
                FocusableRect(rect, ('engine', name)) for name, rect in self.pref_engine_rects.items()
            ]
            self.pref_focus.rebuild(pref_focusables)
            self._draw_focus_ring(self.pref_focus)
        elif g.state in (GameState.PVP, GameState.BOT, GameState.ENGINE_MATCH):
            self._render_game(dt)

    def _draw_preferences_cached(self) -> tuple[Any, ...]:
        """Draw the preferences screen, reusing the last frame when nothing
        it shows has changed.

        The screen is a stack of rounded cards, anti-aliased swatches and
        pill switches, and it is static until the player acts. The cache key
        holds every value the drawing reads, the mouse position (hover
        highlights) and the download progress, so any visible change misses
        the cache and redraws.
        """
        g = self.game
        progress = self.stockfish_downloader.progress()
        key = (
            g.board_theme, g.arrow_theme, g.reduced_motion, g.stockfish_path,
            self.stockfish_download_status, progress, self.stockfish_download_error,
            self.stockfish_download_verified, g.bot_engine_pref, g.sound_enabled,
            pygame.mouse.get_pos(), self.screen.get_size(), id(self.fonts),
        )
        cache = self._pref_screen_cache
        if cache is not None and cache[0] == key:
            self.screen.blit(cache[1], (0, 0))
            return cache[2]
        rects: tuple[Any, ...] = render_menus.draw_preferences(
            self.screen, g.board_theme, g.arrow_theme, g.reduced_motion,
            g.stockfish_path, self.fonts,
            download_status=self.stockfish_download_status,
            download_progress=progress,
            download_error=self.stockfish_download_error,
            download_verified=self.stockfish_download_verified,
            bot_engine_pref=g.bot_engine_pref,
            sound_enabled=g.sound_enabled,
        )
        self._pref_screen_cache = (key, self.screen.copy(), rects)
        return rects

    def _render_popups(self, dt: int) -> None:
        """Draw modal popups/overlays on top of the base screen. Called
        after _render_base with the real mouse position restored, so the
        popup's own buttons get hover highlighting."""
        g = self.game
        if g.continue_new_overlay and g.state == GameState.MENU:
            self.overlay_cont_btn, self.overlay_new_btn = render_overlays.draw_continue_new_overlay(
                self.screen, theme.WIN_W, theme.WIN_H, self.fonts
            )
        if g.main_menu_overlay and g.state in (GameState.PVP, GameState.BOT):
            (
                self.overlay_save_btn, self.overlay_preferences_btn,
                self.main_menu_overlay_box,
            ) = render_menus.draw_main_menu_overlay(
                self.screen, self.fonts, theme.PANEL_X
            )
        else:
            # Clear the stale box outside PVP/BOT so a click-outside test
            # can't match a rect from a previous game/mode.
            self.main_menu_overlay_box = None
        if g.main_menu_overlay and g.state == GameState.ENGINE_MATCH:
            (
                self.em_overlay_export_btn, self.em_overlay_quit_btn,
                self.em_menu_overlay_box,
            ) = render_menus.draw_engine_match_menu_overlay(
                self.screen, self.fonts, theme.PANEL_X
            )
        else:
            self.em_menu_overlay_box = None
        # Resign/Offer Draw now raise this directly from their persistent
        # row buttons (see App._render_game / InputHandler._handle_game_event)
        # without opening the Game Menu overlay first, so this can't stay
        # nested under the `g.main_menu_overlay` branch above — it must be
        # drawable on its own, on top of the live board.
        if g.confirm_dialog is not None:
            self.confirm_yes_btn, self.confirm_cancel_btn = render_overlays.draw_confirm_modal(
                self.screen, theme.WIN_W, theme.WIN_H, g.confirm_dialog['message'], self.fonts,
            )
        if self.pending_corrupt_error is not None:
            render_overlays.draw_error_modal(
                self.screen, theme.WIN_W, theme.WIN_H, self.pending_corrupt_error, self.fonts
            )
        if self.pending_engine_notice is not None:
            self.engine_notice_ok_rect = render_overlays.draw_info_modal(
                self.screen, theme.WIN_W, theme.WIN_H, 'Stockfish Unavailable',
                self.pending_engine_notice, self.fonts,
            )
        if self.pending_analysis_missing_modal:
            self.analysis_missing_ok_rect = render_overlays.draw_info_modal(
                self.screen, theme.WIN_W, theme.WIN_H, 'Stockfish Not Found',
                'Install Stockfish or set its path in Preferences to use analysis mode.',
                self.fonts,
            )

    def _draw_anim_items(self, anim, now_ms: int) -> None:
        """Blit each in-flight piece slide at its eased, interpolated
        position. AnimItem coordinates are absolute screen-pixel positions
        (see layout.sq_to_screen), so these are blitted onto self.screen
        directly rather than onto the cached board_surf."""
        t = (now_ms - anim.start_ms) / ANIM_MS
        eased = ease_out(t)
        for item in anim.items:
            if item.img is None:
                continue
            x = item.sx + (item.ex - item.sx) * eased
            y = item.sy + (item.ey - item.sy) * eased
            rect = item.img.get_rect(center=(x, y))
            self.screen.blit(item.img, rect)

    def _render_game(self, dt: int) -> None:
        g = self.game
        assert g.adapter is not None  # guaranteed by g.state in (PVP, BOT, ENGINE_MATCH)
        now_ms = pygame.time.get_ticks()
        is_bot_mode = (g.state == GameState.BOT)

        # Only repaint the cached board surface when something that
        # affects its pixels has actually changed, instead of every frame.
        board, check_sq, last_move, sel_sq, targets = g.resolve_board_view()
        suppress = g.animation_suppress_set(now_ms)
        # While a drag is in flight, lift the dragged piece off its origin
        # square so it isn't drawn twice (once statically on the board, and
        # once at the cursor below). The selection highlight and valid-target
        # indicators are independent of `suppress` and remain visible.
        if self.drag_active and self.drag_sq is not None:
            suppress = {self.drag_sq} if suppress is None else suppress | {self.drag_sq}

        render_board.draw_labels(self.screen, g.board_flipped, self.fonts)

        kb_cursor_sq = g.kb_cursor_sq if not g.review.active else None
        # P5: only repaint the cached board surface when one of its visual
        # inputs changed since the last frame (piece placement, theme,
        # orientation, check/last-move/selection highlights, legal-target
        # indicators, drag-suppressed square, or the keyboard cursor). The
        # _board_surf_dirty flag is an additional explicit "force redraw"
        # signal set by start_game / fullscreen toggle / input handlers.
        sig = (
            board.board_fen(),
            id(g.piece_imgs),
            g.board_theme,
            g.board_flipped,
            check_sq,
            last_move,
            sel_sq,
            frozenset(targets) if targets else None,
            frozenset(suppress) if suppress else None,
            kb_cursor_sq,
        )
        if self._board_surf_dirty or sig != self._board_surf_signature:
            render_board.draw_board(
                self.board_surf, board, g.piece_imgs, g.board_theme, g.board_flipped,
                check_sq, last_move, sel_sq, targets, suppress, kb_cursor_sq,
            )
            self._board_surf_signature = sig
            self._board_surf_dirty = False

        is_engine_match = (g.state == GameState.ENGINE_MATCH)
        if is_engine_match:
            # Both sides are engines and either (or neither) may be
            # thinking at once — unlike BOT mode's single bot_thinking
            # flag, read each side's own worker state directly. Board
            # orientation is always the standard White-at-bottom view
            # (g.board_flipped is never set True for this mode — see
            # _confirm_engine_match_setup), so top = Black, bottom = White.
            top_thinking = g.engine_match_thinking('black')
            bottom_thinking = g.engine_match_thinking('white')
        else:
            bot_color = 'black' if g.player_color == 'white' else 'white'
            top_thinking = is_bot_mode and g.bot_thinking and bot_color == ('black' if not g.board_flipped else 'white')
            bottom_thinking = is_bot_mode and g.bot_thinking and not top_thinking

        engine_notes = None
        if is_engine_match:
            engine_notes = {
                'white': g.engine_match_label('white'),
                'black': g.engine_match_label('black'),
            }
        render_trays.draw_trays(
            self.screen, theme.PANEL_X, theme.WIN_H - theme.TRAY_H, g.adapter, g.board_flipped,
            self.fonts, self.assets.tray_imgs, top_thinking, bottom_thinking, g.think_dots,
            engine_notes=engine_notes,
        )
        # PvP-only; no-op for bot games and untimed PvP games (g.clock is
        # None in both cases). Drawn inside the same tray bars draw_trays
        # just painted, on the right-hand side - see render/clocks.py.
        render_clocks.draw_clocks(
            self.screen, theme.PANEL_X, theme.WIN_H - theme.TRAY_H, g, self.fonts, g.board_flipped,
        )

        menu_btn_w, menu_btn_h = 76, 18
        self.menu_btn_ingame_rect = pygame.Rect(
            theme.PANEL_X - menu_btn_w - 6, 2, menu_btn_w, menu_btn_h
        )

        # If a board-flip animation is in flight, scale the board and add a
        # darkening overlay so the orientation swap feels smooth.
        flip = g.flip
        if flip is not None and flip.is_active(now_ms):
            scale_x = flip.progress(now_ms)
            board_w = self.board_surf.get_width()
            board_h = self.board_surf.get_height()
            new_w = max(1, int(board_w * scale_x))
            squashed = pygame.transform.smoothscale(self.board_surf, (new_w, board_h))
            # Centre the scaled board horizontally.
            offset_x = (board_w - new_w) // 2
            self.screen.blit(squashed, (theme.BOARD_X + offset_x, theme.BOARD_Y))
            # Add a darkening overlay during the flip for a smoother feel.
            darkness = (1.0 - (scale_x - FLIP_MIN_SCALE) / (1.0 - FLIP_MIN_SCALE)) * 90
            if darkness > 1:
                # P3: reuse one pre-allocated veil surface (refilled each
                # frame) instead of allocating a fresh SRCALPHA surface for
                # every frame of the ~600 ms flip animation.
                self._flip_veil_surf.fill((0, 0, 0, int(min(90, darkness))))
                self.screen.blit(
                    self._flip_veil_surf, (theme.BOARD_X + offset_x, theme.BOARD_Y),
                    area=pygame.Rect(0, 0, new_w, board_h),
                )
            # Suppress the move-slide animation and drag-piece overlay during
            # the flip — their absolute screen coordinates are in the pre-flip
            # orientation and would visually drift as the board scales.
        else:
            self.screen.blit(self.board_surf, (theme.BOARD_X, theme.BOARD_Y))
            if g.anim is not None and g.anim.is_animating(now_ms):
                self._draw_anim_items(g.anim, now_ms)

            # Draw menu and analysis buttons before the dragged piece so they
            # appear below (behind) the dragged piece in the z-order.
            mx_, my_ = pygame.mouse.get_pos()
            mm_hov = self.menu_btn_ingame_rect.collidepoint(mx_, my_)
            blit_button_backdrop(self.screen, self.menu_btn_ingame_rect, 6,
                                  (52, 52, 52) if mm_hov else (42, 42, 42),
                                  (90, 90, 90) if mm_hov else (62, 62, 62))
            mm_s = self.fonts.igmenu.render('\u2261  Menu', True, (210, 210, 210) if mm_hov else (140, 140, 140))
            self.screen.blit(mm_s, mm_s.get_rect(center=self.menu_btn_ingame_rect.center))

            # Analysis toggle, immediately to the left of the Menu button.
            an_btn_w, an_btn_h = 28, 18
            self.analysis_toggle_rect = pygame.Rect(
                self.menu_btn_ingame_rect.x - an_btn_w - 6, 2, an_btn_w, an_btn_h
            )
            an_hov = self.analysis_toggle_rect.collidepoint(mx_, my_)
            if g.analysis_enabled:
                an_bg = (58, 96, 58) if an_hov else (48, 82, 48)
                an_brd = (110, 170, 100)
                an_fg = (210, 240, 200)
            else:
                an_bg = (52, 52, 52) if an_hov else (42, 42, 42)
                an_brd = (90, 90, 90) if an_hov else (62, 62, 62)
                an_fg = (210, 210, 210) if an_hov else (140, 140, 140)
            blit_button_backdrop(self.screen, self.analysis_toggle_rect, 6, an_bg, an_brd)
            an_s = self.fonts.igmenu.render('A', True, an_fg)
            self.screen.blit(an_s, an_s.get_rect(center=self.analysis_toggle_rect.center))

            # Pause/Resume + Step controls, only meaningful in
            # ENGINE_MATCH — placed immediately to the left of the
            # analysis toggle, same 18px-tall row as Menu/A. Reset to
            # None outside this mode so a stale rect from a previous
            # ENGINE_MATCH game can't be clicked after leaving it (cursor
            # hover / click routing both check "is not None" before
            # using these).
            if is_engine_match:
                step_w, pause_w, btn_h = 46, 68, 18
                self.em_step_btn_rect = pygame.Rect(
                    self.analysis_toggle_rect.x - step_w - 6, 2, step_w, btn_h
                )
                self.em_pause_btn_rect = pygame.Rect(
                    self.em_step_btn_rect.x - pause_w - 6, 2, pause_w, btn_h
                )

                pause_hov = self.em_pause_btn_rect.collidepoint(mx_, my_)
                if g.em_paused:
                    pause_bg = (96, 80, 40) if pause_hov else (82, 68, 32)
                    pause_brd = (170, 140, 90)
                    pause_fg = (240, 220, 190)
                    pause_label = '\u25b6 Resume'
                else:
                    pause_bg = (52, 52, 52) if pause_hov else (42, 42, 42)
                    pause_brd = (90, 90, 90) if pause_hov else (62, 62, 62)
                    pause_fg = (210, 210, 210) if pause_hov else (140, 140, 140)
                    pause_label = '\u23f8 Pause'
                blit_button_backdrop(self.screen, self.em_pause_btn_rect, 6, pause_bg, pause_brd)
                pause_s = self.fonts.igmenu.render(pause_label, True, pause_fg)
                self.screen.blit(pause_s, pause_s.get_rect(center=self.em_pause_btn_rect.center))

                # Step only does anything while paused — dim it and make
                # it non-interactive otherwise so it doesn't look like a
                # working button that silently does nothing (see
                # InputHandler._handle_engine_match_event's matching
                # guard, which also only acts on it while g.em_paused).
                step_hov = g.em_paused and self.em_step_btn_rect.collidepoint(mx_, my_)
                if g.em_paused:
                    step_bg = (52, 52, 52) if step_hov else (42, 42, 42)
                    step_brd = (90, 90, 90) if step_hov else (62, 62, 62)
                    step_fg = (210, 210, 210) if step_hov else (140, 140, 140)
                else:
                    step_bg = (32, 32, 32)
                    step_brd = (46, 46, 46)
                    step_fg = (78, 78, 78)
                blit_button_backdrop(self.screen, self.em_step_btn_rect, 6, step_bg, step_brd)
                step_s = self.fonts.igmenu.render('Step', True, step_fg)
                self.screen.blit(step_s, step_s.get_rect(center=self.em_step_btn_rect.center))
            else:
                self.em_pause_btn_rect = None
                self.em_step_btn_rect = None

            # Resign / Offer Draw / Export PGN, only in PVP/BOT — placed
            # immediately to the left of the analysis toggle, same 18px-tall
            # row as Menu/A. There's no human to resign as or offer a draw
            # to in ENGINE_MATCH, and engine-vs-engine games have their own
            # Export PGN button in the reduced match-menu overlay instead
            # (see draw_engine_match_menu_overlay), so none of these three
            # are drawn for that mode. Reset to None outside PVP/BOT so a
            # stale rect from a previous game can't be clicked after
            # switching modes (mirrors em_pause_btn_rect/em_step_btn_rect's
            # own reset-when-not-applicable pattern above).
            if not is_engine_match:
                export_w, draw_w, resign_w, btn_h = 76, 92, 62, 18
                self.export_btn_ingame_rect = pygame.Rect(
                    self.analysis_toggle_rect.x - export_w - 6, 2, export_w, btn_h
                )
                self.draw_btn_ingame_rect = pygame.Rect(
                    self.export_btn_ingame_rect.x - draw_w - 6, 2, draw_w, btn_h
                )
                self.resign_btn_ingame_rect = pygame.Rect(
                    self.draw_btn_ingame_rect.x - resign_w - 6, 2, resign_w, btn_h
                )

                export_hov = self.export_btn_ingame_rect.collidepoint(mx_, my_)
                exp_bg = (52, 52, 52) if export_hov else (42, 42, 42)
                exp_brd = (90, 90, 90) if export_hov else (62, 62, 62)
                exp_fg = (210, 210, 210) if export_hov else (140, 140, 140)
                blit_button_backdrop(self.screen, self.export_btn_ingame_rect, 6, exp_bg, exp_brd)
                exp_s = self.fonts.igmenu.render('Export PGN', True, exp_fg)
                self.screen.blit(exp_s, exp_s.get_rect(center=self.export_btn_ingame_rect.center))

                draw_hov = self.draw_btn_ingame_rect.collidepoint(mx_, my_)
                dr_accent = (110, 100, 55)
                dr_r, dr_g, dr_b = dr_accent
                dr_mul = 0.48 if draw_hov else 0.28
                dr_bg = (min(255, int(dr_r * dr_mul)), min(255, int(dr_g * dr_mul)),
                          min(255, int(dr_b * dr_mul)))
                dr_brd = dr_accent if draw_hov else (int(dr_r * 0.58), int(dr_g * 0.58), int(dr_b * 0.58))
                blit_button_backdrop(self.screen, self.draw_btn_ingame_rect, 6, dr_bg, dr_brd)
                dr_s = self.fonts.igmenu.render('Offer Draw', True, (210, 210, 210) if draw_hov else (170, 170, 160))
                self.screen.blit(dr_s, dr_s.get_rect(center=self.draw_btn_ingame_rect.center))

                resign_hov = self.resign_btn_ingame_rect.collidepoint(mx_, my_)
                rs_accent = (140, 85, 45)
                rs_r, rs_g, rs_b = rs_accent
                rs_mul = 0.48 if resign_hov else 0.28
                rs_bg = (min(255, int(rs_r * rs_mul)), min(255, int(rs_g * rs_mul)),
                          min(255, int(rs_b * rs_mul)))
                rs_brd = rs_accent if resign_hov else (int(rs_r * 0.58), int(rs_g * 0.58), int(rs_b * 0.58))
                blit_button_backdrop(self.screen, self.resign_btn_ingame_rect, 6, rs_bg, rs_brd)
                rs_s = self.fonts.igmenu.render('Resign', True, (230, 210, 200) if resign_hov else (190, 160, 140))
                self.screen.blit(rs_s, rs_s.get_rect(center=self.resign_btn_ingame_rect.center))

                # Tab-cycling for this row, left to right matching the
                # on-screen layout, so Tab order is predictable without
                # needing to look at the screen. Rebuilt every frame like
                # pref_focus above, since the rects themselves are
                # recomputed every frame too.
                self.game_focus.rebuild([
                    FocusableRect(self.resign_btn_ingame_rect, 'resign'),
                    FocusableRect(self.draw_btn_ingame_rect, 'draw'),
                    FocusableRect(self.export_btn_ingame_rect, 'export'),
                    FocusableRect(self.analysis_toggle_rect, 'analysis'),
                    FocusableRect(self.menu_btn_ingame_rect, 'menu'),
                ])
                self._draw_focus_ring(self.game_focus)
            else:
                self.export_btn_ingame_rect = None
                self.draw_btn_ingame_rect = None
                self.resign_btn_ingame_rect = None
                # No Resign/Draw/Export to focus in ENGINE_MATCH (no human
                # player) — clear rather than leave a stale group so a
                # leftover Tab-focused rect from a previous PVP/BOT game
                # can't still show a ring or respond to Enter here.
                self.game_focus.clear()
                self.game_focus.widgets = []

            # Draw eval bar before the dragged piece so the dragged piece
            # renders on top of the eval bar.
            if g.analysis_enabled:
                g.update_eval_bar_smoothing(dt)
                render_board.draw_eval_bar(
                    self.screen, g.analysis_eval, g.board_flipped,
                    g.analysis_is_mate, g.analysis_mate_in, self.fonts,
                    display_ratio=g.eval_bar_display_ratio,
                )

            # While a drag is in flight, draw the lifted piece at the cursor on
            # top of the board (and any in-flight slide animation) but below the
            # labels, arrows, and any modal overlays that follow.
            if self.drag_active and self.drag_sq is not None:
                piece = board.piece_at(self.drag_sq)
                if piece is not None:
                    img = g.piece_imgs.get((piece.piece_type, piece.color))
                    if img is not None:
                        rect = img.get_rect(center=self.drag_pos)
                        self.screen.blit(img, rect)
        render_arrows.draw_board_arrow_overlay(self.screen, g.all_arrows, g.arrow_theme, g.board_flipped)

        self._history_ply_rects, self._live_btn_rect, g.panel_scroll = render_history.draw_history_panel(
            self.screen, theme.PANEL_X, theme.PANEL_W, theme.WIN_W, theme.WIN_H,
            g.adapter.san_history if g.adapter else None, g.review.ply, g.panel_scroll, self.fonts,
        )

        is_animating = g.anim is not None and g.anim.is_animating(now_ms)
        if g.adapter.promotion_pending and not is_animating:
            g.promo_rects = render_overlays.draw_promotion_overlay(
                self.screen, theme.BOARD_X, theme.BOARD_Y, g.adapter.turn,
                self.fonts, self.assets.promo_imgs_small,
            )
        else:
            g.promo_rects = []

        if g.review.ply is None:
            if not g.game_over and not g.adapter.promotion_pending and not is_animating:
                if g.adapter.is_game_over:
                    g.winner_result = g.adapter.game_result_text
                    g.game_over = True
            if g.game_over:
                if g.reduced_motion:
                    g.winner_alpha = 255
                else:
                    # Dt-scaled fade, not a flat per-frame increment
                    # (was `winner_alpha = min(winner_alpha + 3, 255)`, which
                    # took 1.4s at 60fps but 2.8s at 30fps).
                    g.winner_alpha = min(g.winner_alpha + dt * 0.18, 255)
                self.gameover_btn_rects = render_overlays.draw_winner(
                    self.screen, theme.WIN_W, theme.WIN_H, theme.PANEL_X,
                    g.winner_result, g.winner_alpha, self.fonts,
                )
            else:
                self.gameover_btn_rects = None
        else:
            # In review mode the winner overlay isn't drawn (see above),
            # so its buttons must not stay clickable underneath the board.
            self.gameover_btn_rects = None


def bootstrap() -> App:
    """Construct the App (and everything it owns). Safe to call multiple
    times in tests; each call produces an independent App/Game pair."""
    return App()


def main() -> None:
    app = bootstrap()
    app.run()
