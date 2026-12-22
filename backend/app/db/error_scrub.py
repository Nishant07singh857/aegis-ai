# backend/app/db/error_scrub.py
"""Credential scrubbing for database error strings (Phase 35, W4 / M-5).

A database driver error can embed the connection URL — and with it the
database username/password — in its message (SQLAlchemy URL-parse errors
and asyncpg/psycopg connection errors both do this in some shapes). The
Phase 33 boot gate logged the raw exception, so a credential *could*
reach a log line or a raised ``RuntimeError``. The verification report
found zero occurrences in probes but no structural guarantee.

This module is that guarantee's choke point: it is stdlib-only (no app
imports, so ``app.db.base`` can adopt it without an import cycle) and
every boundary that logs or raises a database error MUST pass the error
through :func:`scrub_db_error_text` (or raise via
:func:`scrubbed_exception`) first. Formatting a raw DB exception into a
log call, an HTTP/WS payload, or an exception message anywhere is a bug,
even when today's driver message happens not to contain a secret.

What is redacted (patterns, not one string-replace):

* a ``*_URL`` assignment (``DATABASE_URL=postgresql://...``) — the whole
  value, because the URL itself embeds the password (and, via
  :func:`is_credential_key`, a ``*_URL`` dict key's value wholesale);
* the userinfo of any ``scheme://user:password@host`` URL, including
  URLs quoted inside a longer driver message;
* ``key=value`` / ``key: value`` credential assignments (``password``,
  ``passwd``, ``pwd``, ``secret``, ``api_key``, ``*_token``,
  ``client_secret``, ``secret_key`` / ``private_key`` /
  ``password_hash`` compounds, ``<prefix>_password`` /
  ``<prefix>_secret`` spellings and digit-suffixed keys such as
  ``password2`` / ``api_key2``), quoted or bare — a quoted value is
  consumed whole, spaces included (Phase 42 tail-leak fix), and so is
  a container-wrapped value (``password=['alpha beta']``,
  ``{'password': ('alpha beta',)}``);
* JWT-shaped tokens, ``Bearer <token>`` values, and known secret-token
  shapes (``sk-…``, ``ghp_…``, ``xoxb-…``, ``AKIA…``);
* any verbatim *known secret* passed in via ``secrets=`` (callers pass
  the configured URL itself, so even a driver message that echoes the
  URL in a shape no pattern above recognises is still redacted).

Everything else is preserved verbatim — driver detail such as
"connection refused" survives scrubbing, because operators need it.
Scrubbing is idempotent, and the scrubber itself never raises: if the
input cannot even be stringified, the fail-closed fallback replaces the
whole text rather than leaking it.
"""

from __future__ import annotations

import re
from typing import Iterable

__all__ = [
    "scrub_db_error_text",
    "scrub_exception",
    "scrubbed_exception",
    "is_credential_key",
]

_REDACTED = "<redacted>"
_REDACTED_TOKEN = "<redacted-token>"
_FALLBACK = "<redacted db error>"
_MAX_TEXT_LEN = 100_000

# --- Patterns (compiled once; order of application matters, see below) ---

# DATABASE_URL=postgresql://... / REDIS_URL=... — whole value redacted.
# Phase 41 (3F): every unbounded ``*`` before a required literal below
# is BOUNDED. Unbounded, a long alphanumeric token (a base64 blob in a
# driver message) made these patterns quadratic — measured 16k chars
# = 7.6s, so the 100k input cap still allowed ~5 minutes of CPU in a
# log path. Real keys/schemes are far shorter than these bounds.
# A credential VALUE: a quoted string (consumed WHOLE, spaces and all —
# Phase 42: ``password="alpha beta"`` previously redacted only up to
# the first space and leaked the ``beta"`` tail; same for single
# quotes and quoted ``*_URL`` values), or a bare token. Escaped quotes
# inside the quoted form do not end it. An UNTERMINATED quote consumes
# to end-of-text: fail closed, because the tail is exactly the part
# that leaked. The alternatives partition deterministically (no
# ambiguous backtracking), so scanning stays linear in the value.
_QUOTED_VALUE = (
    r"(?:\"(?:\\[\s\S]|[^\"\\])*(?:\"|$)"
    r"|'(?:\\[\s\S]|[^'\\])*(?:'|$))"
)
# Phase 42 re-QA: a container-wrapped value — ``password=['alpha
# beta']``, ``password=("alpha beta")``, ``password={"alpha beta"}``,
# ``{'password': ('alpha beta',)}`` — previously matched only the
# opener as a bare token and leaked the quoted tail whole. The
# container form consumes from the opener to the first UNQUOTED
# closer (quoted segments are consumed whole, so a closer inside
# quotes does not end it), which also covers multi-element and
# one-level-nested containers (``[('alpha'), ('beta')]``) and dict
# values. An unterminated container consumes to end-of-text, fail
# closed like an unterminated quote. The alternatives partition by
# first character (quote / opener / anything else), so scanning
# stays linear; the container branch is only reached after a
# credential key + separator has already matched.
_CONTAINER_INNER = (
    r"[\(\[\{](?:" + _QUOTED_VALUE + r"|[^'\"\)\]\}])*[\)\]\}]?"
)
_CONTAINER_VALUE = (
    r"[\(\[\{](?:" + _QUOTED_VALUE + r"|" + _CONTAINER_INNER
    + r"|[^'\"\(\)\[\]\{\}])*[\)\]\}]?"
)
_VALUE = (
    "(?:" + _CONTAINER_VALUE + "|" + _QUOTED_VALUE
    + r"|[^\s'\",;)\]]+)"
)

# The ``*_URL`` key family, shared by the text assignment pattern
# below and ``is_credential_key`` (structured params) so the two
# channels can never drift. Phase 42 re-QA: ``is_credential_key``
# did not know this family at all, so ``{"DATABASE_URL2": value}``
# (likewise ``DATABASE_URL`` / ``REDIS_URL3``) passed structured
# scrubbing verbatim while the text form redacted whole — the
# structured channel was weaker than the text channel for exactly
# the keys whose values embed passwords.
# Scope decision: EXACTLY the text pattern's scope, deliberately NOT
# restricted to credential-bearing service names (DATABASE/REDIS/...).
# Any key of >=1 prefix char + ``URL`` + optional digit suffix
# (``[_-]?\d{1,16}``) matches, so ``base_url`` / ``callback_url`` /
# ``image_url`` (even ``curl``) are credential keys and their
# structured values redact wholesale, exactly as ``base_url=...``
# already did in text. That over-redaction is accepted: a ``*_url``
# value can embed userinfo or a signed query whatever its name, bind
# params surface only in error diagnostics (losing a URL there costs
# little), and a service-name allowlist would drift and miss the
# next ``AMQP_URL`` / ``MONGODB_URL`` / .... Conversely bare
# ``url`` / ``URL`` / ``url2`` (no prefix char), ``database-url``
# (hyphen is not in the key charset) and ``DATABASE_URL_PATH`` /
# ``DATABASE_URL2_count`` (a suffix after URL/its digits) do NOT
# match, in either channel.
_URL_KEY = r"[A-Za-z_][A-Za-z0-9_]{0,63}URL(?:[_-]?\d{1,16})?"

_URL_ASSIGNMENT_RE = re.compile(
    r"(?P<key>" + _URL_KEY + r")"
    r"(?P<kq>['\"])?\s*(?P<sep>[:=])\s*" + _VALUE,
    re.IGNORECASE,
)

# scheme://userinfo@host — the userinfo (user and/or password) is
# redacted; scheme, host, port, path and query survive.
_URL_USERINFO_RE = re.compile(
    r"(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]{0,31})://[^/\s?#]+@"
)

# password=... / secret: '...' / db_password "..." — key (with any
# prefix, e.g. DB_PASSWORD) plus separator, value redacted.
# Phase 41 QA note: the start alternative MUST include a mid-token
# start, not only a word boundary. Underscore is a word character, so
# a credential key whose underscore prefix exceeds the 32-char bound
# (VERY_LONG_..._PASSWORD=...) has no word boundary within reach of
# the keyword and the value leaked verbatim. Starting mid-token
# (previous char is a key character) lets the match begin inside the
# prefix, within the bound of the keyword. Cost stays bounded: every
# start position scans at most 32 prefix chars before the keyword
# must match, so the pattern is O(32n), never quadratic.
# One pattern, two separator shapes: ``key=value`` / ``key: value``
# (optional closing quote on the key — dict/JSON renderings quote it,
# ``"password": "alpha beta"``, and previously matched nothing) and
# the space-separated quoted driver phrasing ``password 'value'``
# (Phase 42: full credential-key alternation there too, not only
# password/passwd — ``api_key "alpha beta"`` leaked whole). A single
# scan, not two: the mid-token start makes each scan O(32n) with a
# real constant, and two scans of a 50k token broke the Phase 41
# bounded-cost budget.
# Credential-key keyword alternation, shared by the KV pattern and
# is_credential_key so the two can never drift. Phase 42 QA: compound
# shapes where the keyword is the STEM, not the end of the key —
# ``secret_key`` / ``private_key`` / ``password_hash`` (and kin:
# signing/encryption/master/session/auth/access/client/fernet/jwt/ssh
# ``*_key``, secret/token ``*_hash``) — leaked whole because the
# separator/word-boundary had to follow the keyword immediately. A
# password hash is credential material (offline cracking), so it
# redacts like the password. The stems are an explicit list, NOT a
# bare ``key``/``hash`` suffix: ``sort_key`` / ``primary_key`` /
# ``monkey`` and non-credential suffixes (``token_count``,
# ``password_policy``) stay untouched.
# Phase 42 re-QA: an optional digit suffix after the keyword —
# ``password2`` / ``password1`` / ``token2`` / ``api_key2`` /
# ``passwd2`` / ``secret2`` (also ``password_2``) — leaked whole
# because the separator/word-boundary had to follow the keyword
# immediately. The suffix is bounded (1-16 digits) so scanning stays
# linear, and it must be digits only: ``token_count`` /
# ``password_policy`` / ``password2_count`` still do not match,
# because ``_count``/``_policy`` after the keyword (or its digits)
# is neither a separator nor a word boundary.
_CREDENTIAL_KEYWORD = (
    r"(?:(?:password|passwd|pwd|secret|token|bearer"
    r"|api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret"
    r"|(?:secret|private|access|auth|encryption|signing|master"
    r"|session|client|fernet|jwt|ssh)[_-]?key"
    r"|(?:password|passwd|pwd|secret|token)[_-]?hash)"
    r"(?:[_-]?\d{1,16})?)"
)

_CREDENTIAL_KV_RE = re.compile(
    r"(?P<key>(?:\b|(?<=[A-Za-z0-9_.\-]))[A-Za-z0-9_.\-]{0,32}?"
    + _CREDENTIAL_KEYWORD + r")"
    r"(?:(?P<kq>['\"])?\s*(?P<sep>[:=])\s*" + _VALUE
    + r"|(?P<spaceq>\s+)(?:" + _CONTAINER_VALUE + r"|"
    + _QUOTED_VALUE + r"))",
    re.IGNORECASE,
)

# Bare credential key (no ``=value`` attached): ``pwd`` / ``DB_PASSWORD``
# / ``api_key`` / ``secret_key`` / ``password_hash`` / ``password2`` /
# ... — the SAME alternation as _CREDENTIAL_KV_RE (digit suffix
# included), for structured values (dict keys) where the key alone
# is the context. The trailing ``\b`` mirrors the KV pattern's
# separator requirement: ``token_count`` / ``password_policy`` /
# ``password2_count`` are NOT credential keys (``_count``/``_policy``
# is neither a separator nor a credential suffix), while
# ``my_password`` / ``DB_PWD`` / ``client_secret`` / ``token2`` are.
_CREDENTIAL_KEY_RE = re.compile(_CREDENTIAL_KEYWORD + r"\b", re.IGNORECASE)

# Bare ``*_URL`` key (no ``=value`` attached): the SAME family as
# ``_URL_ASSIGNMENT_RE`` (shared ``_URL_KEY`` fragment above, digit
# suffix included), for structured values where the key alone is
# the context. The trailing ``\b`` mirrors the assignment pattern's
# separator requirement, as with ``_CREDENTIAL_KEY_RE``:
# ``DATABASE_URL_PATH`` / ``DATABASE_URL2_count`` are NOT credential
# keys, while ``DATABASE_URL`` / ``DATABASE_URL2`` / ``base_url``
# are (scope decision documented at ``_URL_KEY``). Deliberately NOT
# folded into ``_CREDENTIAL_KEYWORD``: that would also widen the
# text KV pattern (e.g. its space-separated quoted form) beyond
# the assignment scope the text channel has always had.
_URL_KEY_RE = re.compile(_URL_KEY + r"\b", re.IGNORECASE)

# JWT: eyJ... . ... . ...
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\b")

# Bearer <token value>
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]+")

# Known secret-token shapes (see the verification secret scan).
_SECRET_SHAPE_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{8,}|ghp_[A-Za-z0-9]{8,}"
    r"|xox[baprs]-[A-Za-z0-9\-]{8,}|AKIA[A-Z0-9]{16})\b"
)


def _as_text(value: object) -> str:
    """Stringify *value* without ever raising."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return str(value)
    except Exception:  # noqa: BLE001 - stringification itself failed
        return _FALLBACK


def _assignment_repl(match: re.Match) -> str:
    """Redacted assignment, preserving the rendering's shape.

    A quoted key (dict/JSON rendering, ``'pwd': 'x'``) keeps its
    ``'pwd': '<redacted>'`` shape — the structured-params scrubber
    emits exactly that form and it must survive a second pass
    unchanged (idempotence). The space-separated quoted form keeps
    ``password '<redacted>'``. Everything else is ``key=<redacted>``.
    """
    key = match.group("key")
    if match.groupdict().get("spaceq"):
        return f"{key} '{_REDACTED}'"
    if match.group("kq"):
        return f"{key}{match.group('kq')}{match.group('sep')} '{_REDACTED}'"
    return f"{key}={_REDACTED}"


def scrub_db_error_text(value: object, *, secrets: Iterable[str] = ()) -> str:
    """Return *value* (an exception or a string) with credentials redacted.

    ``secrets`` is an optional iterable of known secret strings (e.g. the
    configured ``DATABASE_URL``) redacted verbatim wherever they occur.
    Short/blank entries are ignored so a caller can pass a possibly-empty
    configured value safely. The result is safe to log or embed in a
    raised exception; the input object is never mutated.
    """
    try:
        text = _as_text(value)
        if len(text) > _MAX_TEXT_LEN:
            text = text[:_MAX_TEXT_LEN] + "…[truncated]"
        # 1. Whole-URL assignments first: a DATABASE_URL value must go
        #    entirely, not just its userinfo.
        text = _URL_ASSIGNMENT_RE.sub(_assignment_repl, text)
        # 2. Any remaining URL with embedded credentials: redact userinfo.
        text = _URL_USERINFO_RE.sub(
            lambda m: f"{m.group('scheme')}://{_REDACTED}@", text
        )
        # 3. Credential key/value assignments (incl. quoted forms).
        text = _CREDENTIAL_KV_RE.sub(_assignment_repl, text)
        # 4. Token shapes.
        text = _JWT_RE.sub(_REDACTED_TOKEN, text)
        text = _BEARER_RE.sub(f"Bearer {_REDACTED_TOKEN}", text)
        text = _SECRET_SHAPE_RE.sub(_REDACTED, text)
        # 5. Verbatim known secrets, longest first so a URL containing a
        #    password is redacted as a whole before its parts.
        known = sorted(
            {s for s in secrets if isinstance(s, str) and len(s.strip()) >= 8},
            key=len,
            reverse=True,
        )
        for secret in known:
            if secret in text:
                text = text.replace(secret, _REDACTED)
        return text
    except Exception:  # noqa: BLE001 - scrubber must never raise
        return _FALLBACK


def scrub_exception(exc: BaseException, *, secrets: Iterable[str] = ()) -> str:
    """Scrubbed ``str(exc)``; the exception class name is kept when the
    message itself is empty, so the scrubbed text is never blank."""
    text = scrub_db_error_text(exc, secrets=secrets)
    if not text.strip():
        return f"{type(exc).__name__} (no detail)"
    return text


def is_credential_key(key: object) -> bool:
    """True when *key* names a credential (dict-key context).

    Used for structured values (DBAPI bind params) where the key
    alone is the context a bare value cannot carry: ``{"pwd":
    "<password>"}`` must be redacted wholesale, because no string
    pattern can recognise the bare password itself. The ``*_URL``
    family counts too (``{"DATABASE_URL2": "postgresql://..."}``),
    with exactly the text assignment pattern's scope — see the
    scope decision at ``_URL_KEY``. Non-str keys never match.
    """
    if not isinstance(key, str):
        return False
    return (
        _CREDENTIAL_KEY_RE.search(key) is not None
        or _URL_KEY_RE.search(key) is not None
    )


def scrubbed_exception(
    exc: BaseException, *, secrets: Iterable[str] = ()
) -> Exception:
    """A NEW exception carrying only the scrubbed message of *exc*.

    Use as the ``__cause__`` when re-raising (``raise RuntimeError(...)
    from scrubbed_exception(e)``): chaining to the ORIGINAL exception
    would leak its raw message into any traceback that prints the chain,
    defeating the scrub. The original exception is never mutated.
    """
    return Exception(scrub_exception(exc, secrets=secrets))
