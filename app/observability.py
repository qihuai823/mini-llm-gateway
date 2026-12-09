from __future__ import annotations

import json
import logging
import time
from contextvars import ContextVar
from typing import Any

request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

_LOGGER = logging.getLogger("mini_gw")


def configure_logging(level: str) -> None:
    logging.basicConfig(level=level, format="%(message)s")


def log_event(event: str, **fields: Any) -> None:
    payload = {"ts": round(time.time(), 6), "event": event, "request_id": request_id_var.get(), **fields}
    _LOGGER.info(json.dumps(payload, separators=(",", ":"), default=str))
