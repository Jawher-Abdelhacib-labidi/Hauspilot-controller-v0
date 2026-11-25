"""Entry point: ``uvicorn hauspilot_controller.main:app``. App wiring only; all behaviour
lives in the modules (the starter's main.py also held the routes and the door simulation)."""
from __future__ import annotations

import logging

from .api.app import create_app
from .config import get_settings

_settings = get_settings()
logging.basicConfig(
    level=_settings.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s: %(message)s"
)
app = create_app(_settings)
