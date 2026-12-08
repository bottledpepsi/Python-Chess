"""Static typing stays clean, and the strict modules stay strict."""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _strict_modules() -> list[str]:
    tomllib = pytest.importorskip("tomllib")   # Python 3.11+; the project supports 3.10
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    modules: list[str] = []
    for override in config["tool"]["mypy"].get("overrides", []):
        if override.get("disallow_untyped_defs"):
            modules += override["module"]
    return modules


def test_strict_override_covers_a_meaningful_set_of_modules():
    modules = _strict_modules()
    assert len(modules) >= 20
    for name in ("chess_game.io", "chess_game.clock", "chess_game.review", "chess_game.render.trays"):
        assert name in modules


def test_every_strict_module_exists():
    for name in _strict_modules():
        path = ROOT / (name.replace(".", "/") + ".py")
        package = ROOT / name.replace(".", "/") / "__init__.py"
        assert path.exists() or package.exists(), name


@pytest.mark.slow
@pytest.mark.skipif(shutil.which("mypy") is None and not __import__("importlib").util.find_spec("mypy"),
                    reason="mypy not installed")
def test_mypy_passes_on_the_package():
    result = subprocess.run(
        [sys.executable, "-m", "mypy", "chess_game"], cwd=ROOT,
        capture_output=True, text=True, timeout=240,
    )
    assert result.returncode == 0, result.stdout + result.stderr
