"""
Rich-based logging setup for the CitiForge server.

Usage (anywhere in the server package):

    from server.logger import get_logger
    log = get_logger(__name__)

    log.info("Server started on port %s", port)
    log.warning("LLM not available – using rule-based fallback")
    log.error("Unhandled exception", exc_info=True)

A module-level convenience logger ``log`` is also exported so callers
can simply do ``from server.logger import log``.
"""

from __future__ import annotations

import logging

from rich.console import Console
from rich.logging import RichHandler
from rich.theme import Theme

# ── Custom theme for log levels ───────────────────────────────────────────────
_theme = Theme(
    {
        "logging.level.debug": "dim cyan",
        "logging.level.info": "bold cyan",
        "logging.level.warning": "bold yellow",
        "logging.level.error": "bold red",
        "logging.level.critical": "bold white on red",
        "repr.str": "green",
        "repr.number": "bold magenta",
    }
)

# Shared console so all loggers write to the same stream
_console = Console(theme=_theme, highlight=True)


def get_logger(name: str = "citiforge") -> logging.Logger:
    """Return a named logger wired to a Rich handler (idempotent).

    Calling this multiple times with the same *name* always returns the
    same logger instance without duplicating handlers.
    """
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = RichHandler(
            console=_console,
            rich_tracebacks=True,
            tracebacks_show_locals=False,
            show_path=True,
            markup=True,
            log_time_format="[%Y-%m-%d %H:%M:%S]",
        )
        handler.setFormatter(logging.Formatter("%(message)s", datefmt="[%X]"))
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        logger.propagate = False  # prevent double-logging via root logger
    return logger


# ── Root application logger (import directly for convenience) ─────────────────
log = get_logger("citiforge")
