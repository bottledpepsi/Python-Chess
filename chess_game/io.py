"""Atomic, versioned save/load and preferences persistence.

Covers:
  - saves live in platformdirs.user_data_dir, not the OS temp dir.
  - corrupt saves raise CorruptSaveError instead of being swallowed.
  - writes are atomic (tempfile + os.replace) and carry a schema version.
  - user_data_dir gets 0700 perms on POSIX "for free".
  - export_pgn() writes a standalone .pgn for sharing/analysis elsewhere,
    independent of the JSON save format above.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

import chess
import chess.pgn
import platformdirs

from chess_game.log import get_logger

if TYPE_CHECKING:
    from chess_game.adapter import ChessAdapter

SCHEMA_VERSION = 2
# Oldest save-file version this build can still read. Version 1 predates
# time controls entirely; such saves load as untimed (time_control=None).
MIN_SUPPORTED_SCHEMA_VERSION = 1

SAVE_FILENAMES = {
    "pvp": "python-chess_pvp_game.json",
    "bot": "python-chess_bot_game.json",
}
# Old hand-rolled CSV save filenames, kept for one-time migration.
_LEGACY_SAVE_FILENAMES = {
    "pvp": "python-chess_pvp_game.txt",
    "bot": "python-chess_bot_game.txt",
}
PREF_FILENAME = "python-chess_preferences.json"
_LEGACY_PREF_FILENAME = "python-chess_preferences.txt"

# PGN exports live in their own subdirectory of the save dir, since unlike
# saves/preferences there can be many of them (one per exported game) and
# they're meant to be found and opened by the user, not just round-tripped
# by this app.
PGN_SUBDIR = "pgn"

# Upper bound on the number of moves accepted when validating a save file.
# A real game essentially never exceeds a few thousand plies; capping here
# prevents a maliciously huge save from driving an unbounded replay loop
# (every move is pushed onto a fresh board) before any move is rejected.
MAX_SAVE_MOVES = 1000

# Bot difficulty levels accepted in a save file (matches DIFFICULTY_CONFIG).
MIN_BOT_LEVEL = 1
MAX_BOT_LEVEL = 10
SIDES = ("white", "black")


class CorruptSaveError(Exception):
    """Raised when a save file exists but cannot be parsed/validated."""


class UserFacingError(Exception):
    """An error whose message is safe and meaningful to show in the UI."""


@dataclass
class SaveData:
    mode: str                       # "pvp" or "bot"
    moves: list[chess.Move] = field(default_factory=list)
    color: str = "white"            # player's colour, bot mode only
    level: int = 5                  # bot difficulty 1-10, bot mode only
    # PvP-only clock fields. time_control is the preset name (e.g. "3+2"),
    # or None for an untimed PvP game and always for bot games. The two
    # *_time_ms fields are the remaining time at save time; active_side is
    # whichever side's clock should resume ticking.
    time_control: str | None = None
    white_time_ms: int | None = None
    black_time_ms: int | None = None
    active_side: str | None = None


@lru_cache(maxsize=1)
def get_save_dir() -> Path:
    """Return (creating if needed) the per-user save directory.

    Uses platformdirs.user_data_dir, which on POSIX creates the directory
    with 0700 permissions — fixing the world-readable /tmp issue for free.

    Memoized: the directory location never moves during a process lifetime,
    and platformdirs.user_data_dir / mkdir / chmod are syscalls that
    render/menus.draw_preferences used to incur every frame while the
    Preferences screen was open.
    """
    path = Path(platformdirs.user_data_dir("python-chess", appauthor=False))
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass  # best-effort on platforms without POSIX perms (e.g. Windows)
    return path


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write JSON atomically via tempfile + os.replace."""
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f)
            # Flush + fsync before the atomic replace so a crash between
            # writing and the rename can't leave a truncated file in place
            # of the previous good save. fsync durability is best-effort on
            # some filesystems but is the standard pattern here.
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.remove(tmp_name)
        except OSError:
            pass
        raise


def write_preferences(board_theme: str, arrow_theme: str, reduced_motion: bool = False,
                      fullscreen: bool = False, stockfish_path: str = "",
                      bot_engine_pref: str = "native", bot_elo: int = 1500,
                      default_time_control: str = "none",
                      sound_enabled: bool = True) -> None:
    """Persist preferences atomically."""
    logger = get_logger()
    path = get_save_dir() / PREF_FILENAME
    payload = {
        "version": SCHEMA_VERSION,
        "board_theme": board_theme,
        "arrow_theme": arrow_theme,
        "reduced_motion": reduced_motion,
        "fullscreen": fullscreen,
        "stockfish_path": stockfish_path,
        # Which engine backs "Vs Bot": "native" (chess_game.engine.bot)
        # or "stockfish" (external UCI binary, strength-limited by ELO).
        "bot_engine_pref": bot_engine_pref,
        "bot_elo": bot_elo,
        # The user's preferred PvP time control, e.g. "3+2", or "none" for
        # untimed. PvP-only: never read when starting a bot game.
        "default_time_control": default_time_control,
        # Preferences → Sound Effects toggle. True (the historical
        # behaviour, before this toggle existed) unless the user has
        # explicitly muted.
        "sound_enabled": sound_enabled,
    }
    try:
        _atomic_write_json(path, payload)
        logger.info("Preferences saved -> %s", path)
    except OSError:
        logger.exception("Failed to save preferences")


_BOT_ENGINE_PREFS = ("native", "stockfish")


def _pref_str(payload: dict[str, Any], key: str, default: str) -> str:
    value = payload.get(key, default)
    return value if isinstance(value, str) else default


def _pref_bool(payload: dict[str, Any], key: str, default: bool) -> bool:
    # bool() would turn the string "false" into True, so only real booleans
    # are accepted; anything else falls back to the default.
    value = payload.get(key, default)
    return value if isinstance(value, bool) else default


def _parse_preferences(payload: Any) -> dict[str, Any]:
    """Validate a decoded preferences document field by field.

    One bad value falls back to that field's default instead of discarding
    the player's other settings. A document that is not a JSON object yields
    no preferences at all.
    """
    if not isinstance(payload, dict):
        get_logger().warning("Preferences file is not a JSON object; ignoring it")
        return {}
    elo = payload.get("bot_elo", 1500)
    if isinstance(elo, bool) or not isinstance(elo, int):
        elo = 1500
    engine_pref = _pref_str(payload, "bot_engine_pref", "native")
    if engine_pref not in _BOT_ENGINE_PREFS:
        engine_pref = "native"
    return {
        "board_theme": _pref_str(payload, "board_theme", ""),
        "arrow_theme": _pref_str(payload, "arrow_theme", ""),
        # Old preference files predate several of these fields; the defaults
        # reproduce the app's behaviour from before each one existed.
        "reduced_motion": _pref_bool(payload, "reduced_motion", False),
        "fullscreen": _pref_bool(payload, "fullscreen", False),
        # "" means "use PATH / default" (see AnalysisWorker).
        "stockfish_path": _pref_str(payload, "stockfish_path", ""),
        "bot_engine_pref": engine_pref,
        "bot_elo": elo,
        # "none" means untimed.
        "default_time_control": _pref_str(payload, "default_time_control", "none"),
        "sound_enabled": _pref_bool(payload, "sound_enabled", True),
    }


def read_preferences() -> dict[str, Any]:
    """Read preferences, migrating the legacy key=value text format if present."""
    logger = get_logger()
    save_dir = get_save_dir()
    path = save_dir / PREF_FILENAME
    legacy_path = save_dir / _LEGACY_PREF_FILENAME

    if path.exists():
        try:
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
            prefs = _parse_preferences(payload)
            logger.info("Preferences loaded <- %s | %s", path, prefs)
            return prefs
        except (OSError, ValueError):
            # ValueError covers undecodable JSON and non-UTF-8 bytes.
            logger.exception("Failed to load preferences from %s", path)
            return {}

    if legacy_path.exists():
        legacy_prefs: dict[str, str] = {}
        try:
            with open(legacy_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if "=" not in line:
                        continue
                    key, value = line.split("=", 1)
                    legacy_prefs[key.strip()] = value.strip()
            logger.info("Legacy preferences migrated <- %s | %s", legacy_path, legacy_prefs)
            write_preferences(
                legacy_prefs.get("board_theme", "white_green"),
                legacy_prefs.get("arrow_theme", "blue"),
            )
            try:
                legacy_path.unlink()
            except OSError:
                pass
            return legacy_prefs
        except OSError:
            logger.exception("Failed to migrate legacy preferences from %s", legacy_path)
            return {}

    logger.info("No preferences file found at %s", path)
    return {}


def write_save(mode: str, moves: list[chess.Move], color: str = "white", level: int = 5,
               time_control: str | None = None, white_time_ms: int | None = None,
               black_time_ms: int | None = None, active_side: str | None = None) -> None:
    """Persist a game atomically as versioned JSON.

    The four clock parameters are PvP-only; bot saves never carry clock
    state regardless of what's passed (mirrors the `mode == "bot"` guard
    already used for color/level below).
    """
    logger = get_logger()
    filename = SAVE_FILENAMES.get(mode)
    if filename is None:
        logger.warning("write_save: unknown mode %r", mode)
        return
    path = get_save_dir() / filename
    payload: dict[str, Any] = {
        "version": SCHEMA_VERSION,
        "mode": mode,
        "moves": [m.uci() for m in moves],
    }
    if mode == "bot":
        payload["color"] = color
        payload["level"] = level
    else:
        payload["time_control"] = time_control
        payload["white_time_ms"] = white_time_ms
        payload["black_time_ms"] = black_time_ms
        payload["active_side"] = active_side
    try:
        _atomic_write_json(path, payload)
    except OSError:
        logger.exception("Failed to save game (%s)", mode)


def pgn_export_path() -> Path:
    """Return a fresh, timestamped path for the next PGN export.

    Lives in get_save_dir()/PGN_SUBDIR so exports don't clutter the same
    directory as the JSON saves, and each export gets its own filename
    (unlike write_save, which always overwrites the one save slot for a
    given mode) since the user may want to keep more than one.
    """
    save_dir = get_save_dir() / PGN_SUBDIR
    save_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return save_dir / f"python-chess_{stamp}.pgn"


def export_pgn(
    adapter: ChessAdapter,
    path: Path,
    mode: str = "pvp",
    color: str = "white",
    level: int = 5,
) -> None:
    """Write *adapter*'s move history to *path* as a standard PGN file.

    Moves are taken from adapter.board.move_stack (not adapter.san_history)
    and re-rendered to SAN by chess.pgn's own writer, so the export doesn't
    depend on two independent SAN implementations staying in agreement.

    `mode`/`color`/`level` mirror write_save()'s parameters: for bot games
    the side the human isn't playing gets "Bot" in White/Black, and a
    non-standard "Difficulty" tag records the level — PGN readers that
    don't recognise an extra tag pair simply ignore it.

    Raises
    ------
    OSError
        Propagated from the write itself; callers should catch this the
        same way write_save()'s callers do (see app.py).
    """
    white = "Bot" if mode == "bot" and color != "white" else "Player"
    black = "Bot" if mode == "bot" and color == "white" else "Player"

    game = chess.pgn.Game()
    game.headers["White"] = white
    game.headers["Black"] = black
    game.headers["Date"] = date.today().strftime("%Y.%m.%d")
    game.headers["Result"] = adapter.board.result(claim_draw=True)
    if mode == "bot":
        game.headers["Difficulty"] = str(level)

    node: chess.pgn.GameNode = game
    for move in adapter.board.move_stack:
        node = node.add_variation(move)

    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        print(game, file=f)


def _validate_moves(raw_moves: Any) -> list[chess.Move]:
    """Replay UCI moves against a fresh board, raising CorruptSaveError on
    any parse failure or illegal move — never silently truncate."""
    if not isinstance(raw_moves, list):
        raise CorruptSaveError(f"Save file 'moves' must be a list, got {type(raw_moves).__name__}")
    if len(raw_moves) > MAX_SAVE_MOVES:
        raise CorruptSaveError(
            f"Save file has {len(raw_moves)} moves, exceeding the {MAX_SAVE_MOVES} limit"
        )
    board = chess.Board()
    moves: list[chess.Move] = []
    for uci in raw_moves:
        if not isinstance(uci, str):
            raise CorruptSaveError(f"Move must be a string, got {uci!r}")
        try:
            move = chess.Move.from_uci(uci)
        except ValueError as exc:
            raise CorruptSaveError(f"Invalid move notation: {uci!r}") from exc
        if move not in board.legal_moves:
            raise CorruptSaveError(f"Illegal move in saved game: {uci!r}")
        board.push(move)
        moves.append(move)
    return moves


def _check_int(value: Any, name: str, minimum: int, maximum: int | None = None) -> int:
    """Return *value* if it is a real integer within bounds, else raise
    CorruptSaveError. bool is rejected explicitly: it is an int subclass, so
    ``true`` in a hand-edited file would otherwise pass as 1."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise CorruptSaveError(f"Save field {name!r} must be an integer, got {value!r}")
    if value < minimum or (maximum is not None and value > maximum):
        bound = f"at least {minimum}" if maximum is None else f"between {minimum} and {maximum}"
        raise CorruptSaveError(f"Save field {name!r} must be {bound}, got {value!r}")
    return value


def _check_optional_int(value: Any, name: str) -> int | None:
    return None if value is None else _check_int(value, name, 0)


def _check_optional_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise CorruptSaveError(f"Save field {name!r} must be a string, got {value!r}")
    return value


def _check_side(value: Any, name: str) -> str:
    """Return *value* if it names a side, else raise CorruptSaveError."""
    if not isinstance(value, str) or value not in SIDES:
        raise CorruptSaveError(f"Save field {name!r} must be one of {SIDES}, got {value!r}")
    return value


def _check_active_side(value: Any) -> str | None:
    return None if value is None else _check_side(value, "active_side")


def _parse_save_payload(mode: str, payload: Any) -> SaveData:
    """Validate a decoded JSON save document and turn it into SaveData.

    Every malformed field -- wrong type, out of range, unknown value --
    surfaces as CorruptSaveError, the one exception the application knows how
    to present to the player. Nothing here may leak AttributeError,
    TypeError or ValueError.
    """
    if not isinstance(payload, dict):
        raise CorruptSaveError(
            f"Save file must contain a JSON object, got {type(payload).__name__}"
        )

    version = payload.get("version")
    if (
        isinstance(version, bool)
        or not isinstance(version, int)
        or not (MIN_SUPPORTED_SCHEMA_VERSION <= version <= SCHEMA_VERSION)
    ):
        raise CorruptSaveError(f"Unsupported save schema version: {version!r}")

    saved_mode = payload.get("mode", mode)
    if saved_mode != mode:
        raise CorruptSaveError(f"Save file is for mode {saved_mode!r}, expected {mode!r}")

    moves = _validate_moves(payload.get("moves", []))

    if mode == "bot":
        level = _check_int(payload.get("level", 5), "level", MIN_BOT_LEVEL, MAX_BOT_LEVEL)
        color = _check_side(payload.get("color", "white"), "color")
        return SaveData(mode=mode, moves=moves, color=color, level=level)

    # version 1 predates time controls entirely, so payload.get() naturally
    # yields None for all four fields -> untimed PvP, exactly like a v2 save
    # written with time_control=None.
    return SaveData(
        mode=mode, moves=moves,
        time_control=_check_optional_str(payload.get("time_control"), "time_control"),
        white_time_ms=_check_optional_int(payload.get("white_time_ms"), "white_time_ms"),
        black_time_ms=_check_optional_int(payload.get("black_time_ms"), "black_time_ms"),
        active_side=_check_active_side(payload.get("active_side")),
    )


def _read_legacy_save(path: Path) -> SaveData:
    """Parse the old hand-rolled CSV save format, validating fully."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().strip().split("\n")
    except (OSError, UnicodeDecodeError) as exc:
        raise CorruptSaveError(f"Could not read legacy save file: {exc}") from exc
    if not lines or not lines[0]:
        raise CorruptSaveError("Empty legacy save file")

    meta: dict[str, str] = {}
    for part in lines[0].split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            meta[k.strip()] = v.strip()

    raw_mode = meta.get("mode", "pvp")
    raw_moves = lines[1].split(",") if len(lines) > 1 else []
    raw_moves = [m for m in raw_moves if m.strip()]
    moves = _validate_moves(raw_moves)

    if raw_mode == "bot":
        raw_level = meta.get("level", meta.get("difficulty", "5"))
        try:
            level = int(raw_level)
        except ValueError as exc:
            raise CorruptSaveError(f"Invalid bot level: {raw_level!r}") from exc
        level = _check_int(level, "level", MIN_BOT_LEVEL, MAX_BOT_LEVEL)
        color = _check_side(meta.get("color", "white"), "color")
        return SaveData(mode="bot", moves=moves, color=color, level=level)
    return SaveData(mode="pvp", moves=moves)


def read_save(mode: str) -> SaveData | None:
    """Read and fully validate a save file.

    Returns None only if no save exists. Raises CorruptSaveError (and logs
    via logger.exception) if a save exists but is malformed — this is never
    silently treated as "no save".
    """
    logger = get_logger()
    save_dir = get_save_dir()
    filename = SAVE_FILENAMES.get(mode)
    legacy_filename = _LEGACY_SAVE_FILENAMES.get(mode)
    if filename is None:
        return None
    path = save_dir / filename
    legacy_path = save_dir / legacy_filename if legacy_filename else None

    if path.exists():
        try:
            with open(path, encoding="utf-8") as f:
                payload = json.load(f)
        except (OSError, ValueError) as exc:
            # ValueError covers json.JSONDecodeError and UnicodeDecodeError
            # (a binary or truncated file that is not UTF-8 at all).
            logger.exception("Failed to read save (%s) at %s", mode, path)
            raise CorruptSaveError(f"Could not read save file: {exc}") from exc

        try:
            data = _parse_save_payload(mode, payload)
        except CorruptSaveError:
            logger.exception("Corrupt save (%s) at %s", mode, path)
            raise
        logger.info("Game loaded (%s) <- %s | %d moves", mode, path, len(data.moves))
        return data

    if legacy_path is not None and legacy_path.exists():
        try:
            data = _read_legacy_save(legacy_path)
        except CorruptSaveError:
            logger.exception("Corrupt legacy save (%s) at %s", mode, legacy_path)
            raise
        logger.info("Legacy game migrated (%s) <- %s", mode, legacy_path)
        write_save(mode, data.moves, data.color, data.level)
        try:
            legacy_path.unlink()
        except OSError:
            pass
        return data

    logger.info("No save file found for (%s) at %s", mode, path)
    return None


def delete_save(mode: str) -> None:
    logger = get_logger()
    save_dir = get_save_dir()
    for filename in (SAVE_FILENAMES.get(mode), _LEGACY_SAVE_FILENAMES.get(mode)):
        if not filename:
            continue
        path = save_dir / filename
        try:
            path.unlink()
            logger.info("Save deleted (%s) - %s", mode, path)
        except FileNotFoundError:
            pass
        except OSError:
            logger.exception("Failed to delete save (%s)", mode)
