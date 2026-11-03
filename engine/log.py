"""structlog setup: console renderer locally, JSON when LOG_JSON=1 (server)."""

from __future__ import annotations

import logging
import os

import structlog

_configured = False


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    global _configured
    if not _configured:
        json_out = os.environ.get("LOG_JSON") == "1"
        structlog.configure(
            processors=[
                structlog.processors.add_log_level,
                structlog.processors.TimeStamper(fmt="iso"),
                structlog.processors.JSONRenderer()
                if json_out
                else structlog.dev.ConsoleRenderer(),
            ],
            wrapper_class=structlog.make_filtering_bound_logger(logging.INFO),
        )
        _configured = True
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(name)
    return logger
