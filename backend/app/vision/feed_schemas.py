# backend/app/vision/feed_schemas.py
"""Single lazy loader for ``app.services.feed_adapter.schemas``.

Phase 44 Batch C: this loader was copied in vision/runtime.py,
vision/multi_feed_monitor.py and vision/detectors/hud.py. In the
file-path fallback each copy registered schemas.py under a different
sys.modules name, so one process could hold three distinct
NormalizedEvent classes. One loader, one module identity.

Lazy because importing ``app.services`` at module top drags SQLAlchemy
(via its __init__ -> match_service); schemas.py itself only needs
pydantic. Canonical package import first, file-path fallback for
minimal/repo-layout environments. Thread-safe: the first import is
serialized so detector worker threads cannot deadlock on the import
lock.
"""

from __future__ import annotations

import threading
from typing import Any

_schemas: Any = None
_schemas_lock = threading.Lock()


def feed_schemas() -> Any:
    """Return the feed_adapter.schemas module (loaded once)."""
    global _schemas
    if _schemas is not None:
        return _schemas
    with _schemas_lock:
        if _schemas is not None:
            return _schemas
        _schemas = _load_schemas()
        return _schemas


def _load_schemas() -> Any:
    try:
        from app.services.feed_adapter import schemas as mod
    except ImportError:  # pragma: no cover - repo-layout guard
        import importlib.util
        import pathlib
        import sys

        path = (
            pathlib.Path(__file__).resolve().parent.parent
            / "services"
            / "feed_adapter"
            / "schemas.py"
        )
        name = "aegis_feed_adapter_schemas"
        spec = importlib.util.spec_from_file_location(name, str(path))
        if spec is None or spec.loader is None:  # pragma: no cover
            raise
        mod = importlib.util.module_from_spec(spec)
        # Required: pydantic resolves annotations via sys.modules.
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return mod


__all__ = ["feed_schemas"]
