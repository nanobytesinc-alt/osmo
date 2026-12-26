"""Toggleable debug & post-mortem logging for wireless Osmo transfers."""

from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"

_CONSOLE_HANDLER: logging.Handler | None = None
_FILE_HANDLER: logging.Handler | None = None
_LOG_FILE_PATH: Path | None = None


def is_debug_enabled(cli_debug: bool | None = None) -> bool:
    """Resolve debug mode from CLI flag or OSMO_DEBUG environment variable."""
    if cli_debug is not None:
        return cli_debug
    env_val = os.environ.get("OSMO_DEBUG", "1").strip().lower()
    return env_val not in ("0", "false", "no", "off")


def setup_logging(debug: bool = True, console_debug: bool = False) -> Path | None:
    """Configure root 'osmo' logger.

    When debug=True, logs DEBUG-level details to a timestamped file under ./logs/
    for post-mortem inspection. Console output stays at INFO (or WARNING when
    debug=False) unless console_debug=True, so tqdm progress bars stay on one line.
    """
    global _CONSOLE_HANDLER, _FILE_HANDLER, _LOG_FILE_PATH

    root = logging.getLogger("osmo")
    root.setLevel(logging.DEBUG if debug else logging.WARNING)
    root.propagate = False

    for h in list(root.handlers):
        root.removeHandler(h)

    console_fmt = logging.Formatter(
        "[%(asctime)s] [%(name)s] %(levelname)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    _CONSOLE_HANDLER = logging.StreamHandler()
    if console_debug and debug:
        _CONSOLE_HANDLER.setLevel(logging.DEBUG)
    elif console_debug:
        _CONSOLE_HANDLER.setLevel(logging.INFO)
    else:
        _CONSOLE_HANDLER.setLevel(logging.WARNING)
    _CONSOLE_HANDLER.setFormatter(console_fmt)
    root.addHandler(_CONSOLE_HANDLER)

    if debug:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        _LOG_FILE_PATH = LOG_DIR / f"osmo_{stamp}.log"
        file_fmt = logging.Formatter(
            "%(asctime)s.%(msecs)03d [%(name)s] %(levelname)s: %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
        _FILE_HANDLER = logging.FileHandler(_LOG_FILE_PATH, encoding="utf-8")
        _FILE_HANDLER.setLevel(logging.DEBUG)
        _FILE_HANDLER.setFormatter(file_fmt)
        root.addHandler(_FILE_HANDLER)
        root.debug("Debug logging enabled -> %s", _LOG_FILE_PATH)
        return _LOG_FILE_PATH

    _LOG_FILE_PATH = None
    return None


def get_log_file_path() -> Path | None:
    return _LOG_FILE_PATH
