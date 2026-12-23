# backend/app/overlays/__init__.py
"""
AEGIS AI - Overlay Management Module
Real-time overlay WebSocket server, layout management,
and data pushing for broadcast graphics.

DORMANT (Phase 45 audit): zero production callers outside this package
and its tests; live overlays are served by the frontend/API path.
"""

from .overlay_server import OverlayServer, OverlayClient, OverlayMessage
from .layout_manager import LayoutManager, OverlayLayout, LayoutType
from .data_pusher import DataPusher, PushRate, DataChannel

__all__ = [
    "OverlayServer",
    "OverlayClient", 
    "OverlayMessage",
    "LayoutManager",
    "OverlayLayout",
    "LayoutType",
    "DataPusher",
    "PushRate",
    "DataChannel",
]