from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

_LOGGER_NAME = "tms_agent"
_INITIALIZED = False


def _level_from_env() -> int:
    raw = (os.getenv("TMS_LOG_LEVEL") or "INFO").strip().upper()
    return getattr(logging, raw, logging.INFO)


def _log_dir() -> Path:
    override = os.getenv("TMS_LOG_DIR")
    if override:
        return Path(override)
    return Path(__file__).resolve().parent.parent / "logs"


class _SharedRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler that tolerates a second process holding the log.

    On Windows a file cannot be renamed while another handle is open, so when
    the API and the CLI (or two CLI sessions) both log, whichever one crosses
    maxBytes first fails the rollover with WinError 32. Python then prints a
    "--- Logging error ---" traceback for EVERY subsequent record, which buried
    the chat output in stack traces. Skipping a rollover is harmless - the file
    grows a little past the cap until a process holding it alone can rotate.
    """

    def doRollover(self):  # noqa: N802 - stdlib name
        try:
            super().doRollover()
        except (PermissionError, OSError):
            if self.stream is None:
                self.stream = self._open()


def setup_logging() -> logging.Logger:
    global _INITIALIZED
    logger = logging.getLogger(_LOGGER_NAME)
    if _INITIALIZED:
        return logger

    logger.setLevel(_level_from_env())
    logger.propagate = False

    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-5s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Console handler - only warnings+ by default to keep chat UI clean.
    console_level = os.getenv("TMS_LOG_CONSOLE_LEVEL", "WARNING").strip().upper()
    ch = logging.StreamHandler(stream=sys.stderr)
    ch.setLevel(getattr(logging, console_level, logging.WARNING))
    ch.setFormatter(fmt)
    logger.addHandler(ch)

    # Rotating file handler for forensic debugging.
    try:
        log_dir = _log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        fh = _SharedRotatingFileHandler(
            log_dir / "tms_agent.log",
            maxBytes=2_000_000,
            backupCount=3,
            encoding="utf-8",
        )
        fh.setLevel(logger.level)
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except Exception as exc:  # pragma: no cover - disk/permissions edge
        logger.warning("file logging disabled: %s", exc)

    _INITIALIZED = True
    return logger


def get_logger(suffix: str | None = None) -> logging.Logger:
    setup_logging()
    if suffix:
        return logging.getLogger(f"{_LOGGER_NAME}.{suffix}")
    return logging.getLogger(_LOGGER_NAME)
