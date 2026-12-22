"""Safe ``HTTPException.detail`` construction (Phase 43, Batch A).

Routers used to surface the raw exception text as the detail. Even a domain
error message can echo caller-supplied ids, and an internal error can
embed a connection URL, a bearer token, or other credential material
in its text — none of that may reach a client.

Three explicit choices at every call site:

* :func:`client_error_detail` — the exception is a known domain /
  validation / not-found error whose message is *intended* for the
  client (e.g. ``RundownError``, ``InvalidZoneStateError``, the
  services' ``ValueError``/``KeyError`` validation messages). The
  useful message is preserved, but only after credential scrubbing
  via :func:`app.db.error_scrub.scrub_db_error_text`, length-capped,
  with a generic *fallback* when the message is empty.
* :func:`scrubbed_client_text` — same treatment for a raw error
  *string* that is not an exception (e.g. a subprocess stderr tail a
  service returned in an ``{"error": ...}`` dict). Operator-useful
  text survives; credential shapes are redacted and the result is
  length-capped, with *fallback* for empty/missing text.
* :func:`internal_error_detail` — the exception is unexpected /
  internal (e.g. a feed adapter ``RuntimeError`` from the event bus
  or the vision stack, or a missing signing-key configuration). The
  client gets only the generic *fallback*; the scrubbed exception
  text is logged server-side for operators.

Import cost, honestly (Phase 43 QA): the scrubber module itself is
stdlib-only, but importing it as ``app.db.error_scrub`` first executes
``app/db/__init__.py``, which imports ``.base`` / ``.session`` /
``.models`` and therefore SQLAlchemy. That is pre-existing, not new:
every current adopter of this module already imports
``app.api.deps`` (which imports ``app.db.base`` / ``app.db.models``)
and/or ``app.db.session`` directly, so no router newly pulls in the
DB layer by adopting these helpers, and there is no import cycle
(this module imports nothing else from ``app``). A future adopter
that imports neither ``app.api.deps`` nor ``app.db`` would newly
pull in ``app.db`` — weigh that before adopting it there, or move
the scrubber to a neutral package first.
"""

from __future__ import annotations

import logging

from app.db.error_scrub import scrub_db_error_text

__all__ = [
    "client_error_detail",
    "internal_error_detail",
    "scrubbed_client_text",
]

logger = logging.getLogger(__name__)

# Domain messages are short; anything longer is echoed caller input or
# an internal dump and is truncated rather than shipped whole.
_MAX_DETAIL_LEN = 512


def _capped(text: str) -> str:
    if len(text) > _MAX_DETAIL_LEN:
        return text[:_MAX_DETAIL_LEN] + "…[truncated]"
    return text


def scrubbed_client_text(text: object, *, fallback: str) -> str:
    """Client-safe detail for a raw error string (not an exception).

    Preserves the (scrubbed) operator-useful text; *fallback* is
    returned when *text* is ``None``/empty/blank. Non-string input is
    stringified by the scrubber, which never raises.
    """
    cleaned = scrub_db_error_text(text).strip()
    if not cleaned:
        return fallback
    return _capped(cleaned)


def client_error_detail(exc: BaseException, *, fallback: str) -> str:
    """Client-safe detail for a domain/validation error.

    Preserves the (scrubbed) domain message; *fallback* is returned
    when the exception carries no usable message.
    """
    return scrubbed_client_text(exc, fallback=fallback)


def internal_error_detail(
    exc: BaseException, *, fallback: str, context: str
) -> str:
    """Generic detail for an internal/unexpected error.

    The scrubbed exception is logged server-side (operators keep the
    diagnostic); the client receives only *fallback*.
    """
    logger.warning(
        "%s failed: %s: %s",
        context,
        type(exc).__name__,
        _capped(scrub_db_error_text(exc)),
    )
    return fallback
