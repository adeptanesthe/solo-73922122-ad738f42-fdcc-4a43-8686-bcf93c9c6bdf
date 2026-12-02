"""ASGI entry point: ``uvicorn main:app`` or ``uvicorn main:app --port 8000``."""

from __future__ import annotations

import os

from wallet.app import create_app

app = create_app(os.environ.get("WALLET_DB_PATH"))
