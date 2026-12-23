"""Authenticated WebSocket session registry (Phase 41, M-2).

Why this module exists: ``ConnectionManager`` lives in ``app.main`` and the
deactivation paths (``UserService.patch_user`` / ``deactivate_tournament`` /
``delete_user``) live in ``app.api.v1.users.service``, which ``app.main``
imports (via the users router). Neither side can import the other without a
cycle, so the principal→socket registry lives here, in a leaf module both
can import.

What it does:
  * ``register`` / ``unregister`` — ``ConnectionManager`` records which
    authenticated principal (DB user_id, or ``"operator"``) owns each
    socket at accept time. Anonymous sockets (the public read-only
    surface) are registered with ``user_id=None`` and are never revoked
    here — they receive only the same public frames anonymous REST
    callers can read.
  * ``revoke_users`` — deactivation hook: marks the user_id(s) revoked
    AND immediately closes every open socket they own (close code 4403),
    so a deactivated account stops receiving read-only broadcast frames
    at once instead of at token expiry / next control action. The
    revoked mark also makes ``ConnectionManager.broadcast`` skip+close
    any socket that registers later under a revoked id (e.g. a reconnect
    race during deactivation) until ``clear_revocation`` runs on
    reactivation.
  * Fail closed: a socket whose principal is revoked is removed from the
    registry BEFORE ``close()`` is attempted, and close errors/timeouts
    are swallowed — the socket never receives another frame from the
    broadcast fan-out either way.

Honest limits (same class as the API-key revocation cache in deps.py):
this registry is in-process. A deactivation performed by ANOTHER process
is not visible here until that process's sockets are re-validated (WS
control actions already re-check ``is_active`` in the DB per frame; the
read-only fan-out in the other process is not cut). Single-process is the
deployed shape today; multi-process needs a shared revocation channel.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from typing import Dict, Iterable, Optional, Tuple

logger = logging.getLogger("aegis.api.ws_sessions")

#: Application close code for "your account was deactivated / revoked".
WS_CLOSE_REVOKED = 4403

_LOCK = threading.Lock()
#: id(websocket) -> (websocket, user_id or None). Keyed by id() so fake /
#: unhashable socket objects in tests work exactly like real WebSockets;
#: the stored reference keeps the object (and therefore its id) alive
#: for as long as it is registered.
#: id -> (websocket, user_id, owning event loop). The loop is captured
#: at register time: close() must run on the socket's own loop, and a
#: deactivation may be triggered from another thread/loop (TestClient
#: portal, sync admin tooling) — closing cross-loop can leave the
#: server handler parked in receive_text forever.
_SOCKETS: Dict[int, Tuple[object, Optional[str], object]] = {}
_REVOKED_USER_IDS: set = set()


def register(websocket, user_id: Optional[str]) -> None:
    """Record ``websocket`` as owned by principal ``user_id`` (None =
    anonymous public subscriber). Re-registering replaces the owner."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    with _LOCK:
        _SOCKETS[id(websocket)] = (
            websocket, str(user_id) if user_id is not None and user_id != "" else None, loop,
        )


def unregister(websocket) -> None:
    with _LOCK:
        _SOCKETS.pop(id(websocket), None)


def user_id_for(websocket) -> Optional[str]:
    with _LOCK:
        entry = _SOCKETS.get(id(websocket))
    return entry[1] if entry else None


def is_revoked(user_id: Optional[str]) -> bool:
    if user_id is None or user_id == "":
        return False
    with _LOCK:
        return str(user_id) in _REVOKED_USER_IDS


def clear_revocation(user_id: str) -> None:
    """Reactivation hook: allow NEW sockets for this principal again.
    Sockets closed at revocation time stay closed (the client must
    reconnect and re-authenticate)."""
    if user_id is None or user_id == "":
        return
    with _LOCK:
        _REVOKED_USER_IDS.discard(str(user_id))


async def _close_quietly(websocket, loop=None) -> None:
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    try:
        if loop is not None and loop is not running and loop.is_running():
            future = asyncio.run_coroutine_threadsafe(
                websocket.close(code=WS_CLOSE_REVOKED), loop
            )
            try:
                await asyncio.wait_for(asyncio.wrap_future(future), timeout=2.0)
            except Exception:
                future.cancel()
        else:
            await asyncio.wait_for(
                websocket.close(code=WS_CLOSE_REVOKED), timeout=2.0
            )
    except Exception:
        # Already gone / unresponsive: the socket is unregistered and
        # excluded from fan-out regardless — that is the fail-closed part.
        pass


async def revoke_users(user_ids: Iterable[str]) -> int:
    """Revoke principals and immediately close their open sockets.

    Returns the number of sockets closed. Idempotent; unknown / empty
    ids are ignored. The revoked mark persists (blocking fan-out to any
    later socket under the same id) until ``clear_revocation``.
    """
    ids = {str(u) for u in user_ids if u is not None and u != ""}
    if not ids:
        return 0
    with _LOCK:
        _REVOKED_USER_IDS.update(ids)
        victims = [
            (ws, loop) for ws, uid, loop in _SOCKETS.values() if uid in ids
        ]
        for ws, _loop in victims:
            _SOCKETS.pop(id(ws), None)
    if victims:
        logger.warning(
            "WS sessions revoked for %d principal(s); closing %d socket(s)",
            len(ids),
            len(victims),
        )
        await asyncio.gather(
            *(_close_quietly(ws, loop) for ws, loop in victims),
            return_exceptions=True,
        )
    return len(victims)


async def revoke_user(user_id: str) -> int:
    return await revoke_users([user_id])


def reset_for_tests() -> None:
    """TEST SUPPORT ONLY — clear registry + revocations."""
    with _LOCK:
        _SOCKETS.clear()
        _REVOKED_USER_IDS.clear()
