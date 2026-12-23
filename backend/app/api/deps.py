# backend/app/api/deps.py
"""
AEGIS AI — shared FastAPI dependencies (authentication / authorization).

Phase 1 auth model (honest and minimal):
  * There is NO User/ApiKey table in the reachable DB models package
    (`app/db/models/`), and we deliberately do NOT invent a DB migration here.
  * The control plane therefore authenticates against a single configured
    operator credential plus an optional static API-key allowlist, both from
    settings (see `app/config.py` Security section):
      - ADMIN_USERNAME / ADMIN_PASSWORD → POST /api/v1/auth/token login,
        returns a JWT (created by SecurityManager.create_access_token,
        HS256, ACCESS_TOKEN_EXPIRE_MINUTES expiry).
      - ADMIN_API_KEYS → headless/service auth via the X-API-Key header
        (settings.API_KEY_HEADER). Phase 41 (L-11): entries are
        ``SecretStr`` (masked in repr/serialization) and SHOULD be stored
        hashed at rest as ``sha256:<hex digest of the raw key>`` — clients
        keep sending the same raw key, so migrating an entry needs no
        reissue (``hash_api_key_for_config`` produces the entry form).
        Legacy plaintext entries still verify (migration-safe, never a
        silent break) but are compared digest-to-digest; malformed
        ``sha256:`` entries never match (fail closed).
  * Phase 36 (N-4): static keys are revoked PERSISTENTLY through
    ``revoke_api_key_persistent`` — the key's SHA-256 digest is
    written to the ``revoked_api_key`` table (migration 018) AND to
    the in-memory registry below, and the lifespan seeds the
    registry from the table at startup, so a revoked key stays
    revoked across restarts. ``_verify_api_key`` — the single choke
    point for the REST and WebSocket API-key paths — consults the
    in-memory registry, which is therefore DB-backed as long as the
    startup seed ran (and as long as revokes go through the
    persistent path; the sync ``revoke_api_key`` remains as the
    in-memory-only primitive for tests and for the degraded case
    where the DB write fails). Revoked keys are stored as SHA-256
    digests only, never as raw keys. Honest limits: the verify
    path is sync so it cannot consult the DB per request — a key
    revoked by another process/instance after this process started
    is not visible until re-seed/restart; and if the DB is
    unreachable at startup the seed loads nothing (logged), so
    pre-restart revocations are not enforced until the DB is back
    and the process restarts. Removing the key from ADMIN_API_KEYS
    remains recommended: a DB reset (table dropped/recreated)
    would otherwise resurrect it.

Dependencies:
  * get_current_user  — accepts a valid JWT (Authorization: Bearer <token>)
    OR a valid X-API-Key. Returns a TokenPayload for JWT auth, or a synthetic
    admin TokenPayload for API-key auth. Raises 401 when neither is valid,
    or when no auth is configured at all (closed by default).
  * require_admin     — currently identical to get_current_user (every
    authenticated principal IS the operator). Kept as a separate dependency
    so future user roles can tighten it without touching every route.
  * get_optional_user — like get_current_user but returns None instead of
    raising; used by the WebSocket control channel where auth travels in the
    `?token=` query param (browsers can't set WS headers).

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
ENDPOINT ACCESS MAP (backend/app/main.py)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
PUBLIC (no auth) — read-only demo surface:
  GET  /                                   welcome payload
  GET  /api/v1/system/status               health (public)
  GET  /api/v1/teams, /api/v1/teams/{id}   match state
  GET  /api/v1/players, /api/v1/players/mvp match state
  GET  /api/v1/matches, /api/v1/matches/live
  GET  /api/v1/tournaments
  GET  /api/v1/analytics/standings, /kill_feed, /kill-feed, /summary
  GET  /api/v1/broadcast/status            director state (read-only)
  GET  /api/v1/commentary/latest
  GET  /api/v1/highlights
  POST /api/v1/auth/token                  login (rate-limited by design)
  WS   /ws/live, /ws/monitor               passive subscription + ping/pong
                                           (receiving state pushes stays open)

PROTECTED (require_admin) — state-mutating, admin, broadcast control:
  POST /api/v1/broadcast/switch            change live POV
  POST /api/v1/broadcast/replay            trigger replay
  POST /api/v1/broadcast/production-mode   change broadcast modes
  GET  /api/v1/admin/system                operator system view
  GET  /api/v1/admin/agents, /api/v1/agents agent inventory
  GET  /api/v1/devices                     GPU node inventory
  GET  /api/v1/agent-assignments
  GET  /api/v1/agent-logs
  POST /api/v1/scrims/start                starts a scrim (mutates state)
  POST /api/v1/content/generate-recap      queues a render job (mutates state)

PROTECTED (require_operator — operator or admin) — broadcast control:
  POST /api/v1/stream/start, /stream/stop  spend CPU, broadcast to the world
  POST /api/v1/director/mode               full_auto<->semi_auto<->manual switching
                                           (legacy "auto" normalised to "full_auto")
  POST /api/v1/director/scene              manual-mode scene select
                                           (409 while director is not in MANUAL)
  POST /api/v1/director/suggestions/{id}/approve   apply an AI suggestion
                                           (409 in FULL_AUTO)
  POST /api/v1/director/suggestions/{id}/reject    drop an AI suggestion
  POST /api/v1/director/overlays           manual-mode overlay toggles
  POST /api/v1/director/lower-third        manual-mode lower third

AUTHENTICATED (get_current_user — viewer included) — read-only:
  GET  /api/v1/director/state              director state snapshot
  GET  /api/v1/stream/status               stream state (no key material)

PROTECTED (WS control channel) — every mutating action dispatched through
/ws/live's handle_action() requires an authenticated ?token= (JWT or API key)
whose role is operator or admin (mirrors the REST require_operator gates —
viewers' tokens only unlock the read-only feeds). The token is re-validated
against the DB user's live is_active flag on EVERY action frame (Phase 32
K-H1 fix), so deactivating an account kills its live control channel on
the next action instead of at token expiry:
  assign_agent, lock_pov, start_scrim, generate_recap, restart_node,
  toggle_node, toggle_autopost, upload_sponsor, revoke_key, stop_training,
  post_now, create_tournament, clip_highlight, generate_all_highlights,
  toggle_broadcaster_seat, test_webhook, test_post.
Unauthenticated or insufficient-role action frames get an
{"status": "unauthorized"} ack and are dropped. Notably `revoke_key` no
longer leaks a fresh key to anonymous callers, and `restart_node` /
`stop_training` can no longer be triggered by anyone who can reach the port.
"""

import hashlib
import logging
import secrets
import threading
import time
from typing import Optional

from fastapi import Depends, Header, HTTPException, WebSocket, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..config import settings
from ..core.security import VALID_ROLES, security_manager, TokenPayload
from ..db.base import AsyncSessionLocal, _scrubbed_traceback
from ..db.error_scrub import scrub_db_error_text
from ..db.models.enums import UserRole
from ..db.models.revoked_api_key import RevokedApiKey
from ..db.models.user import User

logger = logging.getLogger("aegis.api.deps")

_bearer_scheme = HTTPBearer(auto_error=False)
_API_KEY_ALIAS = settings.API_KEY_HEADER  # "X-API-Key" — resolved at import

ADMIN_PRINCIPAL = TokenPayload(
    user_id="operator",
    username="operator",
    is_superuser=True,
    scopes=["admin"],
    role="admin",
)


def _hash_api_key(raw_key: str) -> str:
    """SHA-256 digest of a raw API key (hex). Only digests are ever stored
    in the revocation registry; a raw key value is never retained."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


#: Phase 41 (L-11) — hashed-at-rest config form for ADMIN_API_KEYS.
API_KEY_HASH_PREFIX = "sha256:"


def hash_api_key_for_config(raw_key: str) -> str:
    """Config-entry form of a raw API key: ``sha256:<hex digest>``.

    Migration path (no reissue, no client change): replace each
    plaintext ADMIN_API_KEYS entry with this value; clients keep
    presenting the same raw key and ``_verify_api_key`` hashes it for
    comparison. The raw key then exists only on the client, never in
    server config / settings repr / process memory beyond the request.
    """
    return API_KEY_HASH_PREFIX + _hash_api_key(raw_key)


def _configured_entry_value(entry) -> str:
    """Unwrap a configured ADMIN_API_KEYS entry (SecretStr in production
    settings; plain str tolerated for tests / legacy monkeypatching)."""
    getter = getattr(entry, "get_secret_value", None)
    if callable(getter):
        return getter() or ""
    return entry if isinstance(entry, str) else ""


def _configured_key_matches(raw_key: str) -> bool:
    """True when ``raw_key`` matches a configured ADMIN_API_KEYS entry.

    Digest-to-digest, constant-time per entry, and every entry is
    checked (no early exit) so timing does not reveal which entry
    matched. Hashed entries (``sha256:<64 hex>``) compare against the
    presented key's digest; legacy plaintext entries are hashed first
    and compared the same way. A malformed ``sha256:`` entry (wrong
    length / non-hex) can never match — fail closed, never fall back
    to treating it as a plaintext key.
    """
    if not raw_key:
        return False
    presented = _hash_api_key(raw_key)
    matched = False
    for entry in settings.ADMIN_API_KEYS or []:
        value = _configured_entry_value(entry).strip()
        if not value:
            continue
        if value.lower().startswith(API_KEY_HASH_PREFIX):
            digest = value[len(API_KEY_HASH_PREFIX):].strip().lower()
            if len(digest) != 64 or any(
                c not in "0123456789abcdef" for c in digest
            ):
                continue  # malformed hashed entry: never matches
            matched = secrets.compare_digest(presented, digest) or matched
        else:
            matched = (
                secrets.compare_digest(presented, _hash_api_key(value))
                or matched
            )
    return matched


#: Phase 35 (M-4) — runtime revocation registry for static ADMIN_API_KEYS.
#: Phase 36 (N-4): this set is now the in-memory CACHE of the durable
#: ``revoked_api_key`` table (migration 018), not the store of record.
#: The lifespan seeds it from the DB at startup
#: (``seed_revoked_api_key_cache``) and every persistent revoke writes
#: the DB row first and then updates this set, so ``_verify_api_key``
#: (sync, cache-only by necessity) enforces revocations that survive
#: restarts. Membership is by digest, never by raw key value.
_REVOKED_API_KEY_HASHES: set = set()
_REVOKED_API_KEY_LOCK = threading.Lock()


def revoke_api_key(raw_key: str) -> bool:
    """Revoke a static API key for the running process, no restart needed.

    The key's SHA-256 digest is added to the revocation registry, and
    every subsequent ``_verify_api_key`` check rejects it (401 on REST,
    rejected principal on the WebSocket path). Returns True when the key
    matched a currently configured ADMIN_API_KEYS entry at revocation
    time, False otherwise (the digest is still recorded, so a key added
    to the allowlist later in this process lifetime stays revoked —
    there is deliberately no un-revoke: restoring a key requires a
    restart with the key present in ADMIN_API_KEYS and no revocation
    recorded in the fresh process).

    HONEST LIMIT: this sync primitive is in-memory only. Prefer
    ``revoke_api_key_persistent`` (DB row + this set) for every
    operator revoke — it is what the REST/WS endpoints call. A
    restart resurrects a key revoked ONLY through this function
    unless it was also removed from ADMIN_API_KEYS. The raw key is
    never stored or logged; only its digest is retained.
    """
    if not raw_key:
        return False
    digest = _hash_api_key(raw_key)
    was_configured = _configured_key_matches(raw_key)
    with _REVOKED_API_KEY_LOCK:
        _REVOKED_API_KEY_HASHES.add(digest)
    logger.warning(
        "API key revoked at runtime (digest recorded; in-memory only — "
        "remove the key from ADMIN_API_KEYS for permanent revocation)"
    )
    return was_configured


async def load_revoked_api_key_digests(session) -> set:
    """Read every recorded revocation digest from the DB table.

    Raises on any DB error (missing table included) — the caller
    decides whether that is fatal or degraded. Returns digests only;
    no raw key value ever exists in this table.
    """
    result = await session.execute(select(RevokedApiKey.key_digest))
    return set(result.scalars().all())


async def seed_revoked_api_key_cache(session_factory=None) -> int:
    """Seed the in-memory revocation cache from the DB table.

    Called by the app lifespan at startup (after ``init_db``) and by
    tests simulating a fresh process. Unions the DB digests into the
    cache — it never removes an entry, so a revoke made earlier in
    this process lifetime cannot be undone by a re-seed. Returns the
    number of digests loaded.

    Degraded, never fatal: any DB error (unreachable DB, table not
    yet migrated) is logged and returns 0, leaving the cache as-is.
    That is an honest gap, not a silent success — a process that
    cannot read the table at startup does NOT enforce pre-restart
    revocations until the DB is back and the process restarts (or
    this function is called again). The verify path still enforces
    every in-memory entry.
    """
    factory = session_factory or AsyncSessionLocal
    try:
        async with factory() as session:
            digests = await load_revoked_api_key_digests(session)
    except Exception as e:
        # Phase 36 QA fix (P6): NEVER log the raw exception here — a
        # DB driver message can echo the connection URL (and its
        # password) verbatim. W1 pattern (db/base.py), hardened
        # Phase 41: scrubbed text in the message plus the scrubbed
        # traceback TEXT (never exc_info — a locals-printing
        # renderer would leak frame locals from the frames).
        logger.warning(
            "Could not load revoked API keys from the database; "
            "pre-restart revocations are NOT enforced by this process "
            "until the database is reachable and the cache is re-seeded. "
            "In-memory revocations still apply. "
            "(DB error: %s)\n%s",
            scrub_db_error_text(e, secrets=[settings.DATABASE_URL]),
            _scrubbed_traceback(e),
        )
        return 0
    with _REVOKED_API_KEY_LOCK:
        _REVOKED_API_KEY_HASHES.update(digests)
    return len(digests)


async def is_api_key_revoked_in_db(raw_key: str, session=None) -> bool:
    """True when the key's digest has a row in the DB table.

    Direct DB consult (not the cache). ``session`` may be a supplied
    ``AsyncSession`` (the caller owns commit/rollback) or None, in
    which case a session is opened from ``AsyncSessionLocal``.
    Raises on DB error — callers that must not fail use the cache
    (``is_api_key_revoked``) instead.
    """
    if not raw_key:
        return False
    digest = _hash_api_key(raw_key)
    if session is not None:
        result = await session.execute(
            select(RevokedApiKey.id).where(RevokedApiKey.key_digest == digest)
        )
        return result.scalar_one_or_none() is not None
    async with AsyncSessionLocal() as _session:
        return await is_api_key_revoked_in_db(raw_key, session=_session)


async def revoke_api_key_persistent(
    raw_key: str,
    *,
    revoked_by: Optional[str] = None,
    reason: Optional[str] = None,
    session=None,
) -> dict:
    """Revoke a static API key persistently: DB row + in-memory cache.

    This is the operator path (REST ``POST /api/v1/admin/api-keys/revoke``
    and the WS ``revoke_key`` action both call it). The digest is
    written to ``revoked_api_key`` (migration 018) and added to the
    in-memory registry, so ``_verify_api_key`` rejects the key on the
    next request AND after a restart (once the startup seed runs).
    ``revoked_by`` / ``reason`` are audit metadata only; the raw key
    is never stored or logged.

    ``session`` may be a supplied ``AsyncSession`` — it is committed
    inside this function — or None, in which case a session is opened
    from ``AsyncSessionLocal``.

    Returns a dict (never raises for a DB failure):
      * ``revoked`` — True when the key is now revoked in this
        process (always True for a non-empty key: the in-memory
        entry is added even when the DB write fails).
      * ``was_configured`` — the key was in ADMIN_API_KEYS at
        revocation time.
      * ``persisted`` — the DB row was written (or already existed).
        False means the revocation is in-memory only for this
        process lifetime: the operator must still remove the key
        from ADMIN_API_KEYS (and fix the DB) or it resurrects on
        restart.
      * ``already_revoked`` — a row for this digest already existed.
    Re-revoking is a safe no-op (unique digest; the row is kept).
    """
    if not raw_key:
        return {
            "revoked": False,
            "was_configured": False,
            "persisted": False,
            "already_revoked": False,
        }
    digest = _hash_api_key(raw_key)
    was_configured = _configured_key_matches(raw_key)

    persisted = False
    already_revoked = False  # True only when a DB row already existed.
    try:
        if session is not None:
            session.add(
                RevokedApiKey(
                    key_digest=digest, revoked_by=revoked_by, reason=reason
                )
            )
            await session.commit()
        else:
            async with AsyncSessionLocal() as _session:
                _session.add(
                    RevokedApiKey(
                        key_digest=digest, revoked_by=revoked_by, reason=reason
                    )
                )
                await _session.commit()
        persisted = True
    except IntegrityError:
        # A row for this digest already exists (unique constraint):
        # the key was already revoked durably. Roll back so the
        # session stays usable, and treat it as persisted.
        try:
            if session is not None:
                await session.rollback()
            # (own-session branch: the context manager rolls back on
            # exit after the exception propagates out of its block —
            # the except here runs after that cleanup.)
        except Exception:
            pass
        persisted = True
        already_revoked = True
    except Exception as e:
        # DB write failed (table missing, DB down, ...): the key is
        # still revoked in-memory below, so the running process is
        # protected — but the revocation will NOT survive a restart.
        # Logged loudly; the caller must surface persisted=False.
        # Phase 36 QA fix (P7): scrubbed traceback text, same as
        # the seed path — the raw driver message must never reach
        # the log, and no frames are handed to the renderer.
        logger.warning(
            "Persistent API-key revocation FAILED to write the DB row "
            "(revocation applies in-memory only for this process; "
            "remove the key from ADMIN_API_KEYS for permanence). "
            "(DB error: %s)\n%s",
            scrub_db_error_text(e, secrets=[settings.DATABASE_URL]),
            _scrubbed_traceback(e),
        )
        persisted = False
        if session is not None:
            try:
                await session.rollback()
            except Exception:
                pass

    with _REVOKED_API_KEY_LOCK:
        _REVOKED_API_KEY_HASHES.add(digest)
    logger.warning(
        "API key revoked (digest recorded; persisted=%s)",
        persisted,
    )
    return {
        "revoked": True,
        "was_configured": was_configured,
        "persisted": persisted,
        "already_revoked": already_revoked,
    }


def is_api_key_revoked(raw_key: str) -> bool:
    """True when the key's digest is in the runtime revocation registry."""
    if not raw_key:
        return False
    return _hash_api_key(raw_key) in _REVOKED_API_KEY_HASHES


def clear_revoked_api_keys_for_tests() -> None:
    """Empty the runtime revocation registry. TEST SUPPORT ONLY — no
    production caller uses this; revocation is one-way in a running
    process (a restart is the restore path)."""
    with _REVOKED_API_KEY_LOCK:
        _REVOKED_API_KEY_HASHES.clear()


def _verify_api_key(raw_key: str) -> bool:
    """Constant-time check of a raw key against the static allowlist.

    A key in the revocation registry is rejected even though it is
    still in ADMIN_API_KEYS (fail closed: revoked = 401). Phase 36
    (N-4): the registry is the in-memory cache of the durable
    ``revoked_api_key`` table — seeded from the DB at startup and
    updated by every persistent revoke — so this sync check enforces
    revocations that survive restarts. It cannot consult the DB per
    request (sync choke point): a key revoked by another process
    after this one started is invisible until re-seed/restart.
    This is the single choke point for API-key auth on both REST
    (``authenticate_checked``) and WebSocket (``authenticate_websocket``),
    so revocation takes effect on every path on the next request.
    """
    if not raw_key or not settings.ADMIN_API_KEYS:
        return False
    if is_api_key_revoked(raw_key):
        return False
    return _configured_key_matches(raw_key)


def _auth_is_configured() -> bool:
    return bool(settings.ADMIN_API_KEYS) or (
        bool(settings.ADMIN_PASSWORD) and not operator_login_disabled()
    )


def authenticate_token_or_key(
    bearer: Optional[HTTPAuthorizationCredentials],
    api_key: Optional[str],
) -> Optional[TokenPayload]:
    """
    Shared core: validate a Bearer JWT or an X-API-Key.

    Returns a TokenPayload on success, None on failure (no exception).

    NOTE (H2, Integrity Fix Pack): this sync core only verifies the token
    signature. The REST dependencies below (``get_current_user`` /
    ``get_optional_user``) and the WebSocket authenticator
    (``authenticate_websocket``) use ``authenticate_checked``-equivalent
    revocation checks instead, which additionally check JWT principals
    against the DB user's live ``is_active`` flag. This sync function
    remains only as the shared signature-verification step inside those
    checked wrappers.
    """
    if bearer and bearer.credentials:
        payload = security_manager.decode_token(bearer.credentials)
        if payload and payload.user_id:
            if is_operator_principal(payload) and operator_login_disabled():
                # Kill-switch: operator JWTs revoked at once — including
                # seeded DB-admin tokens (username/email claim in the
                # identity set), not just user_id "operator". The
                # X-API-Key break-glass below is a separate path and is
                # deliberately unaffected.
                return None
            return payload
    if api_key and _verify_api_key(api_key):
        return ADMIN_PRINCIPAL
    return None


#: user_id of the configured operator principal (Phase 1 ADMIN_USERNAME /
#: ADMIN_PASSWORD login in app/main.py). That account is NOT a DB user —
#: it exists only in settings — so the DB kill-switch (which is scoped to
#: DB accounts, per-tournament) has no row to check for it.
#: Phase 41 (M-2): the operator now has BOTH controls the DB users have:
#:   * lockout — OPERATOR_LOCKOUT_THRESHOLD consecutive failed operator
#:     credential attempts lock operator login for
#:     OPERATOR_LOCKOUT_DURATION_SECONDS (mirrors the DB policy in
#:     app/main.py LOCKOUT_THRESHOLD / LOCKOUT_DURATION_SECONDS: 5/900s;
#:     keep the two in step). In-process state (the operator has no DB
#:     row): a restart clears it, which is acceptable — restart requires
#:     host access, and the 5/min login rate limit still applies.
#:     Only attempts naming an operator identity count (spamming random
#:     usernames cannot lock the operator out); a correct password is
#:     rejected while locked; attempts while locked do NOT extend the
#:     lock (fixed expiry, same as DB); success resets the counter.
#:   * kill-switch — settings.OPERATOR_LOGIN_DISABLED=True disables
#:     operator password login AND immediately revokes already-issued
#:     operator JWTs on REST + WS (checked per request/action, and
#:     broadcast fan-out closes operator sockets). Static ADMIN_API_KEYS
#:     remain as break-glass service auth (revoke those separately).
#:     Unsetting ADMIN_PASSWORD also still disables login.
#: Phase 41 QA round 2 (seeded-admin alias bypass): the operator
#: credential and the seeded first DB admin share ADMIN_PASSWORD, and
#: DB auth matches email OR username case-insensitively
#: (``_authenticate_db_user`` in app/main.py). Gating only
#: ADMIN_USERNAME therefore left the seeded admin reachable under
#: lockout / kill-switch via ADMIN_EMAIL or its derived DB username,
#: and each alias carried its own failure counter (guess-budget
#: doubling). Every operator gate — login pre-check, lockout counting,
#: JWT revocation — now uses the full normalized identity set
#: {ADMIN_USERNAME, ADMIN_EMAIL, seeded derived username} via
#: ``operator_identity_set()`` / ``is_operator_identity()`` below.
#: Phase 42 (collision-suffix residual): if the derived username
#: collided at seed time the seeded row is ``<derived>-N`` (suffix loop
#: in ``_seed_first_admin``, N >= 2). The sync login gate cannot know
#: which N the loop took without a DB lookup, so ``is_operator_identity``
#: treats the whole canonical ``<derived>-N`` family as operator
#: identity — a reserved namespace. Tradeoff, deliberate: a
#: legitimately-existing unrelated ``<derived>-2`` user is gated
#: exactly like a legit ``<derived>`` user already was (blocked only
#: while the operator is locked / kill-switched, its failures count
#: toward the operator counter, its JWT is revoked under the
#: kill-switch). The alternative — letting the actual seeded admin
#: bypass both controls under its collision name — is worse.
#: ``<derived>-1`` / ``<derived>-02`` are never minted by the seed
#: loop and stay ordinary identities.
#: Phase 42 (ADMIN_EMAIL-changed residual): the seed path returns
#: early when any admin exists, so changing ADMIN_EMAIL after seeding
#: silently orphaned the seeded row (seed-time password, outside the
#: identity set). The seeded admin is the only ``is_superuser=True``
#: DB row the app creates (user creation always sets False), so the
#: checked token paths re-validate that row's email against the
#: configured ADMIN_EMAIL (``_seeded_admin_email_mismatch``) and fail
#: closed + log loudly on mismatch; ``validate_seeded_admin_email``
#: is the same check for the startup/seed path and registers the
#: row's actual identities as learned operator identities so the sync
#: login gate covers them too. API-created admins
#: (``is_superuser=False``) are unaffected.
OPERATOR_USER_ID = "operator"

OPERATOR_LOCKOUT_THRESHOLD = 5
OPERATOR_LOCKOUT_DURATION_SECONDS = 900  # 15 minutes, mirrors DB policy

_OPERATOR_LOCK = threading.Lock()
_operator_failed_attempts = 0
_operator_locked_until = 0.0  # time.monotonic() deadline; 0 = unlocked


def operator_login_disabled() -> bool:
    """Operator kill-switch (settings.OPERATOR_LOGIN_DISABLED)."""
    return bool(getattr(settings, "OPERATOR_LOGIN_DISABLED", False))


def _normalize_identity(identity) -> str:
    """DB-auth identity normalization (``_authenticate_db_user``)."""
    return (identity or "").strip().lower() if isinstance(identity, str) else ""


def seeded_admin_username(email=None) -> Optional[str]:
    """DB username ``_seed_first_admin`` derives from ADMIN_EMAIL.

    Replicates that derivation EXACTLY (app/main.py imports this so the
    two can never drift): email strip().lower(), local part filtered to
    alphanumerics / ``-`` / ``_``, truncated to 100 chars, ``"admin"``
    when nothing survives. Returns None when no email is configured
    (seeding never runs, so no derived identity exists to gate). The
    seed-time collision suffix (``<derived>-2`` …) is not part of the
    derived name itself; ``is_operator_identity`` gates that family —
    see the Phase 42 note above OPERATOR_USER_ID.
    """
    normalized = _normalize_identity(
        settings.ADMIN_EMAIL if email is None else email
    )
    if not normalized:
        return None
    return "".join(
        c for c in normalized.split("@")[0] if c.isalnum() or c in "-_"
    )[:100] or "admin"


#: Phase 42: seeded-admin identities learned from the DB row itself
#: (actual collision-suffixed username, and — when ADMIN_EMAIL was
#: changed after seeding — the orphaned row's username/email).
#: Populated by ``validate_seeded_admin_email`` (startup/seed path)
#: and by ``_seeded_admin_email_mismatch`` (checked token paths).
#: Monotonic for the process lifetime, like the revoked-key registry:
#: a learned identity stays gated until restart, which is the
#: fail-closed direction if config/row are fixed mid-process.
_LEARNED_OPERATOR_IDENTITIES: set = set()
_LEARNED_OPERATOR_LOCK = threading.Lock()


def _register_learned_operator_identities(*identities) -> None:
    normalized = {_normalize_identity(i) for i in identities}
    normalized.discard("")
    if normalized:
        with _LEARNED_OPERATOR_LOCK:
            _LEARNED_OPERATOR_IDENTITIES.update(normalized)


def clear_learned_operator_identities_for_tests() -> None:
    """TEST SUPPORT ONLY — forget learned seeded-admin identities."""
    with _LEARNED_OPERATOR_LOCK:
        _LEARNED_OPERATOR_IDENTITIES.clear()


def _configured_operator_identity_set() -> frozenset:
    """Operator identities derivable from current config alone:
    {ADMIN_USERNAME, ADMIN_EMAIL, seeded derived username}, each
    strip().lower()-normalized, empties dropped. Excludes learned
    identities — see ``_is_configured_operator_identity`` for why the
    distinction matters."""
    identities = {
        _normalize_identity(settings.ADMIN_USERNAME),
        _normalize_identity(getattr(settings, "ADMIN_EMAIL", None)),
        seeded_admin_username() or "",
    }
    identities.discard("")
    return frozenset(identities)


def operator_identity_set() -> frozenset:
    """Full normalized operator/seeded-admin identity set.

    {ADMIN_USERNAME, ADMIN_EMAIL, seeded derived username} plus any
    learned seeded-admin identities (Phase 42, above), each
    strip().lower()-normalized, empties dropped. These are every name
    DB auth would match against the seeded admin row (email OR
    username) plus the settings operator name, all sharing
    ADMIN_PASSWORD — so lockout, kill-switch and JWT revocation must
    treat them as ONE identity. The collision-suffix family
    (``<derived>-N``) is not enumerable here; ``is_operator_identity``
    checks it separately.
    """
    identities = set(_configured_operator_identity_set())
    with _LEARNED_OPERATOR_LOCK:
        identities.update(_LEARNED_OPERATOR_IDENTITIES)
    return frozenset(identities)


def _is_collision_suffix_identity(normalized: str) -> bool:
    """True for ``<derived>-N`` in exactly the shapes the seed loop
    mints: N >= 2, canonical decimal (no leading zeros), bounded
    length (a longer digit run cannot be a real collision count and
    must not reach int())."""
    derived = seeded_admin_username()
    if not derived or not normalized.startswith(derived + "-"):
        return False
    suffix = normalized[len(derived) + 1:]
    return (
        1 <= len(suffix) <= 9
        and suffix.isascii()
        and suffix.isdigit()
        and suffix[0] != "0"
        and int(suffix) >= 2
    )


def is_operator_identity(identity) -> bool:
    """True when ``identity`` names the operator / seeded admin under
    DB-auth normalization (case/whitespace variants included), the
    collision-suffix family ``<derived>-N`` included (Phase 42)."""
    normalized = _normalize_identity(identity)
    return bool(normalized) and (
        normalized in operator_identity_set()
        or _is_collision_suffix_identity(normalized)
    )


def _is_configured_operator_identity(identity) -> bool:
    """``is_operator_identity`` minus learned identities: True only
    when ``identity`` is derivable from current config (ADMIN_USERNAME,
    ADMIN_EMAIL, seeded derived username, or its collision-suffix
    family).

    Phase 42 QA (F2): a learned identity proves only that a superuser
    row once carried that name — after an ADMIN_EMAIL change it is
    exactly the orphaned row's name, so it must never serve as proof
    that the row still matches ADMIN_EMAIL. Callers that need that
    proof (the legacy-token cheap exit in
    ``_seeded_admin_email_mismatch``) use this predicate and let
    learned-only identities fall through to the DB row check."""
    normalized = _normalize_identity(identity)
    return bool(normalized) and (
        normalized in _configured_operator_identity_set()
        or _is_collision_suffix_identity(normalized)
    )


def is_seeded_operator_row(db_user) -> bool:
    """True when a DB user row IS the actual seeded operator row.

    Same predicate ``validate_seeded_admin_email`` enforces: the
    seeded admin is the only ``is_superuser=True`` row the app
    creates, AND its email must still match the configured
    ADMIN_EMAIL (normalized). Either half alone is not enough — an
    API-created admin (``is_superuser=False``) that happens to sit in
    the reserved ``<derived>-N`` namespace, or a superuser row
    orphaned by an ADMIN_EMAIL change, is a distinct account.

    Phase 42 QA (F1): only this row's successful DB login may reset
    the operator failure counter (app/main.py login). Resetting on
    any operator-identity-shaped username/email let a legit distinct
    ``<derived>-2`` account's login clear failures banked against
    the operator, reopening the guess budget."""
    configured = _normalize_identity(getattr(settings, "ADMIN_EMAIL", None))
    return bool(
        configured
        and getattr(db_user, "is_superuser", False)
        and _normalize_identity(getattr(db_user, "email", None)) == configured
    )


def is_operator_principal(payload) -> bool:
    """True when a decoded JWT belongs to the operator / seeded admin:
    the settings operator (user_id ``"operator"``) or a DB-admin token
    whose username/email claim is in the identity set. Legacy tokens
    without an email claim are caught by the username claim."""
    if payload is None:
        return False
    if getattr(payload, "user_id", None) == OPERATOR_USER_ID:
        return True
    return is_operator_identity(getattr(payload, "username", None)) or (
        is_operator_identity(getattr(payload, "email", None))
    )


def operator_lockout_remaining() -> int:
    """Seconds until operator login unlocks; 0 when not locked.

    Expired locks clear the failure counter here so one post-expiry
    typo does not instantly re-lock (same rule as the DB path).
    """
    global _operator_failed_attempts, _operator_locked_until
    with _OPERATOR_LOCK:
        if not _operator_locked_until:
            return 0
        remaining = _operator_locked_until - time.monotonic()
        if remaining <= 0:
            _operator_locked_until = 0.0
            _operator_failed_attempts = 0
            return 0
        return int(remaining) + 1


def reset_operator_lockout() -> None:
    """Clear operator lockout state after a successful operator login
    (settings credential, or the actual seeded DB admin row — see
    ``is_seeded_operator_row``; Phase 42 QA F1), so failures banked
    against one alias do not linger after the legitimate owner signs
    in through another."""
    global _operator_failed_attempts, _operator_locked_until
    with _OPERATOR_LOCK:
        _operator_failed_attempts = 0
        _operator_locked_until = 0.0


def reset_operator_lockout_for_tests() -> None:
    """TEST SUPPORT ONLY — clear operator lockout state."""
    reset_operator_lockout()


async def _db_user_is_active(user_id: str) -> Optional[bool]:
    """Return the DB user's live ``is_active`` flag, or None if there is
    no DB user row with that id."""
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(User.is_active).where(User.id == user_id)
        )
        return result.scalar_one_or_none()


async def _db_superuser_row(user_id: str):
    """(username, email) of the DB row ``user_id`` when it is a
    superuser row, else None. The seeded first admin is the only
    ``is_superuser=True`` row the app creates (``UserService`` always
    writes False and no patch path sets it), so a superuser row IS
    the seeded admin for ADMIN_EMAIL re-validation purposes."""
    async with AsyncSessionLocal() as session:
        result = await session.execute(
            select(User.username, User.email).where(
                User.id == user_id, User.is_superuser.is_(True)
            )
        )
        row = result.first()
        return (row[0], row[1]) if row is not None else None


def _log_admin_email_mismatch() -> None:
    # Loud, with the remedy, and WITHOUT either email value.
    logger.error(
        "ADMIN_EMAIL does not match the seeded admin (superuser) row: "
        "ADMIN_EMAIL was changed after seeding, so the seeded account "
        "is orphaned from the operator identity set. Its tokens are "
        "rejected and its identities are gated as operator identities. "
        "Restore ADMIN_EMAIL to the seeded value, or update the "
        "seeded row's email/password in the database to match the "
        "new ADMIN_EMAIL/ADMIN_PASSWORD, then restart."
    )


async def _seeded_admin_email_mismatch(payload) -> bool:
    """Phase 42: True when ``payload`` belongs to the seeded superuser
    row but the configured ADMIN_EMAIL no longer matches that row —
    the account was orphaned by an ADMIN_EMAIL change after seeding
    and must fail closed (its password is the seed-time
    ADMIN_PASSWORD, which config may since have rotated away).

    Cheap exits first, so ordinary traffic never pays the DB query:
    no ADMIN_EMAIL configured (deliberate decommissioning of the
    config credential — the seeded row then stands as a plain DB
    account; startup validation still learns its identity), a
    non-superuser token claim, an email claim already matching
    ADMIN_EMAIL, or a legacy no-email token whose username is a
    CONFIGURED operator identity (derived/collision/ADMIN_USERNAME —
    names only the current ADMIN_EMAIL seeding could mint). Phase 42
    QA (F2): a merely LEARNED identity does not take that exit — it
    is learned precisely from a superuser row that may be the
    orphan, so learned-only legacy tokens fall through to the row
    check below (matching row passes, orphan rejected, API-created
    admin passes). Only then is the row checked:
    API-created admins (``is_superuser=False`` row) pass, a matching
    superuser row passes (and its actual username is learned), a
    mismatching superuser row is rejected + learned + logged loudly.
    A DB failure on this check fails closed.
    """
    configured = _normalize_identity(getattr(settings, "ADMIN_EMAIL", None))
    # is_superuser claim, or a legacy admin-role token minted without
    # it (login mints both for the seeded row; either marks a token
    # that could belong to it).
    if not configured or not (
        getattr(payload, "is_superuser", False)
        or getattr(payload, "role", None) == "admin"
    ):
        return False
    claim_email = _normalize_identity(getattr(payload, "email", None))
    if claim_email == configured:
        return False
    if not claim_email and _is_configured_operator_identity(
        getattr(payload, "username", None)
    ):
        # Genuine seeded-row legacy token (username minted from the
        # current ADMIN_EMAIL): gated by the kill-switch via the
        # identity set, no DB query needed. Learned-only usernames
        # deliberately do NOT exit here (F2, above).
        return False
    try:
        row = await _db_superuser_row(payload.user_id)
    except Exception as e:
        logger.warning(
            "Seeded-admin ADMIN_EMAIL re-validation failed for "
            "user_id=%s; failing closed (DB error: %s)\n%s",
            payload.user_id,
            scrub_db_error_text(e, secrets=[settings.DATABASE_URL]),
            _scrubbed_traceback(e),
        )
        return True
    if row is None:
        return False  # not the seeded row (e.g. API-created admin)
    username, email = row
    _register_learned_operator_identities(username, email)
    if _normalize_identity(email) == configured:
        return False
    _log_admin_email_mismatch()
    return True


async def validate_seeded_admin_email(session_factory=None) -> bool:
    """Startup/seed-path ADMIN_EMAIL re-validation (Phase 42).

    Call after first-admin seeding (app lifespan): every superuser
    row's actual username/email is registered as a learned operator
    identity (so the sync login gate covers the real collision
    suffix and, on mismatch, the orphaned row), and a configured
    ADMIN_EMAIL that differs from any superuser row email fails LOUDLY
    (error log with the remedy; email values never logged).

    Returns True only when validation actually passed: a superuser
    row matches ADMIN_EMAIL, or no superuser row exists yet. Returns
    False on mismatch, on a DB error (not validated — scrubbed
    warning), and when ADMIN_EMAIL is unset while a superuser row
    exists (identity learned for the kill-switch, but there is no
    configured email to validate against). Never raises: startup
    must not crash on this, and the checked token paths enforce the
    mismatch per request regardless of whether this ran.
    """
    configured = _normalize_identity(getattr(settings, "ADMIN_EMAIL", None))
    factory = session_factory or AsyncSessionLocal
    try:
        async with factory() as session:
            result = await session.execute(
                select(User.username, User.email).where(
                    User.is_superuser.is_(True)
                )
            )
            rows = [(row[0], row[1]) for row in result.all()]
    except Exception as e:
        logger.warning(
            "Seeded-admin ADMIN_EMAIL validation could not run; the "
            "seeded admin identity is NOT validated this process "
            "(checked token paths still enforce a mismatch per "
            "request). (DB error: %s)\n%s",
            scrub_db_error_text(e, secrets=[settings.DATABASE_URL]),
            _scrubbed_traceback(e),
        )
        return False
    if not rows:
        return True
    for username, email in rows:
        _register_learned_operator_identities(username, email)
    if not configured:
        logger.warning(
            "ADMIN_EMAIL is unset but a seeded admin (superuser) row "
            "exists: its identity is gated as an operator identity, "
            "but there is no configured ADMIN_EMAIL to validate it "
            "against."
        )
        return False
    if any(_normalize_identity(email) != configured for _, email in rows):
        # ANY mismatching superuser row is an orphaned seeded admin,
        # even if another row matches.
        _log_admin_email_mismatch()
        return False
    return True


async def authenticate_checked(
    bearer: Optional[HTTPAuthorizationCredentials],
    api_key: Optional[str],
) -> Optional[TokenPayload]:
    """
    ``authenticate_token_or_key`` + H2 kill-switch revocation check.

    For JWT (Bearer) principals — the token path only; the X-API-Key path
    is deliberately untouched by the DB check and never DB-checked — the
    DB user row is loaded and:

      * ``is_active`` is False (e.g. after the Phase 16 kill switch,
        ``UserService.deactivate_tournament``) → rejected (None → 401);
      * no DB row exists for the token's user_id → rejected (None → 401);
      * the DB lookup itself fails → rejected (fail closed, logged);
      * the configured operator principal (user_id "operator", minted by
        the settings-credential login, not a DB account) → allowed, as it
        has no DB row by design.
    """
    payload = authenticate_token_or_key(bearer, api_key)
    if payload is None:
        return None
    if payload is ADMIN_PRINCIPAL:
        # Phase 44: the principal came from the X-API-Key path (the
        # shared singleton is only ever returned for a verified static
        # key). A stale/invalid Bearer header sent ALONGSIDE a valid
        # key must not route this into the JWT checks below — that
        # broke the break-glass key exactly when the operator
        # kill-switch was on (is_operator_principal(ADMIN) + disabled
        # -> None), while the key alone worked.
        return payload
    if not (bearer and bearer.credentials):
        # X-API-Key path: no DB check by design, but _verify_api_key has
        # already consulted the Phase 35 runtime revocation registry, so
        # a revoked static key never reaches this return.
        return payload  # X-API-Key path: unchanged, no DB check.
    if is_operator_principal(payload) and operator_login_disabled():
        # Phase 41 (M-2) kill-switch: disabled operator = revoked JWT,
        # seeded DB-admin tokens included (username/email claim).
        # authenticate_token_or_key already rejects these; repeated
        # here so this wrapper stays correct on its own. With the
        # kill-switch OFF a DB-admin token still goes through the
        # is_active check below (deactivation must keep revoking it);
        # only the settings operator (no DB row) skips that check.
        return None
    if payload.user_id == OPERATOR_USER_ID:
        return payload
    if await _seeded_admin_email_mismatch(payload):
        # Phase 42: ADMIN_EMAIL changed after seeding — the orphaned
        # seeded superuser's token fails closed (logged loudly in
        # the helper) instead of surviving outside the identity set.
        return None
    try:
        is_active = await _db_user_is_active(payload.user_id)
    except Exception as e:
        # Phase 37 (N-1): the DB lookup can fail with a driver error
        # whose message embeds the DATABASE_URL — scrub both the
        # message and the traceback (W1 pattern, same as the
        # seed/revoke paths in this file), logging scrubbed
        # traceback text, never exc_info (Phase 41: frames leak
        # locals via locals-printing renderers). Fail closed.
        logger.warning(
            "is_active check failed for user_id=%s; failing closed "
            "(DB error: %s)\n%s",
            payload.user_id,
            scrub_db_error_text(e, secrets=[settings.DATABASE_URL]),
            _scrubbed_traceback(e),
        )
        return None
    if is_active is not True:
        logger.info(
            "Token rejected: DB user user_id=%s is inactive or missing",
            payload.user_id,
        )
        return None
    return payload


async def get_optional_user(
    bearer: Optional[HTTPAuthorizationCredentials] = Depends(_bearer_scheme),
    api_key: Optional[str] = Header(default=None, alias=_API_KEY_ALIAS),
) -> Optional[TokenPayload]:
    """Return the authenticated principal, or None. Never raises.

    JWT principals are revocation-checked (H2): a deactivated DB user's
    token resolves to None here, i.e. the caller is treated as anonymous.
    """
    return await authenticate_checked(bearer, api_key)


async def get_current_user(
    bearer: Optional[HTTPAuthorizationCredentials] = Depends(_bearer_scheme),
    api_key: Optional[str] = Header(default=None, alias=_API_KEY_ALIAS),
) -> TokenPayload:
    """
    Require authentication: a valid JWT (Authorization: Bearer <token>,
    obtained from POST /api/v1/auth/token) OR a valid X-API-Key from the
    static allowlist. Raises 401 when neither is valid, or when no auth is
    configured at all (closed by default).

    H2 (Integrity Fix Pack): JWT principals are additionally checked
    against the DB user's live ``is_active`` flag on every request, so
    deactivating an account (the Phase 16 kill switch) revokes its
    already-issued tokens immediately instead of at next login.
    """
    user = await authenticate_checked(bearer, api_key)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=(
                "Not authenticated: provide a valid Bearer JWT "
                "(POST /api/v1/auth/token) or X-API-Key."
                if _auth_is_configured()
                else "Authentication is not configured on this server "
                "(set ADMIN_PASSWORD and/or ADMIN_API_KEYS); access denied."
            ),
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# PHASE 6 — ROLE-BASED ACCESS CONTROL (extended Phase 16)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Roles: admin | operator | director | spotter | observer | viewer
# (see app.db.models.enums.UserRole; app.core.security.VALID_ROLES is the
# derived canonical tuple — never hardcode the list here).
# Hierarchy: admin ⊇ operator ⊇ {director, spotter} (broadcast control)
#            ⊇ observer ⊇ viewer.
#
# require_admin is bound at the end of this section as require_role("admin")
# (replacing the Phase 1 definition, which was equivalent to
# get_current_user because every authenticated principal was the operator).


def principal_role(user: TokenPayload) -> str:
    """
    Resolve the effective role of an authenticated principal.

    The JWT carries an explicit ``role`` claim (Phase 6). Principals built
    without one (the static X-API-Key principal, hand-built TokenPayloads)
    fall back to the pre-roles rule: superuser/"admin" scope → admin.
    Unknown values degrade to "viewer" (least privilege).
    """
    role = (user.role or "").strip().lower()
    if role in VALID_ROLES:
        return role
    _scopes = user.scopes if isinstance(user.scopes, (list, tuple)) else []
    if user.is_superuser is True or "admin" in _scopes:
        return "admin"
    if "operator" in _scopes:
        return "operator"
    return "viewer"


def require_role(*roles: str):
    """
    Dependency factory: require the principal's role to be one of ``roles``.

    Usage: ``user: TokenPayload = Depends(require_role("admin", "operator"))``.
    Raises 401 via get_current_user when unauthenticated, 403 when the role
    is insufficient. Role names are case-insensitive; unknown names raise
    ValueError at wiring time.
    """
    allowed = {r.strip().lower() for r in roles}
    unknown = allowed - set(VALID_ROLES)
    if unknown:
        raise ValueError(
            f"Unknown role(s) {sorted(unknown)}: use {', '.join(VALID_ROLES)}."
        )

    async def _require_role(
        user: TokenPayload = Depends(get_current_user),
    ) -> TokenPayload:
        if principal_role(user) not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=(
                    f"Insufficient role: this endpoint requires "
                    f"{' or '.join(sorted(allowed))}."
                ),
            )
        return user

    return _require_role


#: Roles allowed on the broadcast-control plane: stream start/stop,
#: director console, replay/PiP/rundown control, observer-slot assignment
#: and the /ws/live control channel. admin ⊇ operator ⊇ {director, spotter}
#: per the UserRole hierarchy.
BROADCAST_CONTROL_ROLES = ("admin", "operator", "director", "spotter")

#: Broadcast-control-or-above: admits every broadcast-control role.
require_operator = require_role(*BROADCAST_CONTROL_ROLES)

#: Admin-only. Replaces the Phase 1 definition (which was equivalent to
#: get_current_user because every authenticated principal was the operator).
#: principal_role() keeps the configured operator credential and static
#: API keys resolving to "admin", so existing admin-gated routes behave
#: exactly as before for the operator.
require_admin = require_role("admin")


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# PHASE 16 — TEAM-SCOPED READS (observer role)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# Observers carry a ``team_id`` JWT claim. On team-data endpoints (teams,
# players, analysis) an authenticated observer sees ONLY their own team:
# list endpoints are filtered to it, and requesting any other team's id
# (path or query param) is a 403. Non-observer principals — and anonymous
# callers on the still-public read endpoints — are unaffected (scope None).


async def require_team_scope(
    user: Optional[TokenPayload] = Depends(get_optional_user),
) -> Optional[str]:
    """Team-scope dependency for team-data endpoints.

    Returns the observer's ``team_id`` when the caller is an authenticated
    observer, else None (no restriction — applies to admins, operators,
    directors, spotters, viewers and anonymous callers alike).

    Raises 403 when an observer's token carries no team assignment: an
    observer without a team cannot be scoped, so team-data reads are
    denied rather than silently widened.
    """
    if user is None or principal_role(user) != UserRole.OBSERVER.value:
        return None
    team_id = user.team_id
    if not team_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Observer account has no team assignment: team-data access denied.",
        )
    return team_id


def enforce_team_scope(requested_team_id: Optional[str], scope: Optional[str]) -> None:
    """403 when an observer asks for a team other than their own.

    ``scope`` is the value returned by ``require_team_scope()``. ``None``
    means "not an observer" — no restriction. A ``None`` requested id means
    "no specific team requested" — also allowed (routers then filter the
    list to the observer's team instead).
    """
    if scope is None or requested_team_id is None:
        return
    if str(requested_team_id) != str(scope):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Observers may only access their assigned team's data.",
        )


async def authenticate_websocket(
    websocket: WebSocket,
    token: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Optional[TokenPayload]:
    """
    Authenticate a WebSocket control frame.

    Browsers cannot set Authorization headers on a WebSocket handshake, so the
    client passes `?token=<jwt-or-api-key>` on connect. Returns the principal
    or None; the caller decides whether the action requires it.

    Phase 32 (K-H1 fix): this is async and applies the SAME kill-switch
    revocation check as the REST ``authenticate_checked`` path — a JWT
    principal whose DB user row is missing or has ``is_active`` False is
    rejected (None), and a DB lookup failure fails closed (None, logged).
    The configured operator principal (user_id "operator", no DB row by
    design) and the X-API-Key path are exempt from the DB check, exactly
    as on REST — the X-API-Key path IS still checked against the Phase 35
    runtime revocation registry inside ``_verify_api_key``.
    Callers MUST re-run this per control action, not once at connect:
    a token frozen at connect time would otherwise keep working until
    expiry after its account is deactivated (see ``websocket_live`` in
    app/main.py, which re-validates on every action frame).
    """
    credential = token or api_key
    if not credential:
        return None
    payload = security_manager.decode_token(credential)
    if payload and payload.user_id:
        if is_operator_principal(payload) and operator_login_disabled():
            # Kill-switch revokes seeded DB-admin JWTs too (username/
            # email claim in the identity set), not just the settings
            # operator. Kill-switch off: DB-admin tokens still get the
            # is_active check below; only "operator" skips it.
            return None
        if payload.user_id == OPERATOR_USER_ID:
            return payload
        if await _seeded_admin_email_mismatch(payload):
            # Phase 42: same ADMIN_EMAIL-changed fail-closed as REST.
            return None
        try:
            is_active = await _db_user_is_active(payload.user_id)
        except Exception as e:
            # Phase 37 (N-1): same scrub as the REST is_active check
            # above — a driver error message can embed the
            # DATABASE_URL; scrubbed traceback text, never exc_info
            # (Phase 41: frames leak locals via some renderers).
            logger.warning(
                "WS is_active check failed for user_id=%s; failing closed "
                "(DB error: %s)\n%s",
                payload.user_id,
                scrub_db_error_text(e, secrets=[settings.DATABASE_URL]),
                _scrubbed_traceback(e),
            )
            return None
        if is_active is not True:
            logger.info(
                "WS token rejected: DB user user_id=%s is inactive or missing",
                payload.user_id,
            )
            return None
        return payload
    if _verify_api_key(credential):
        return ADMIN_PRINCIPAL
    return None


def verify_admin_login(username: str, password: str) -> bool:
    """
    Check operator login credentials against settings.

    Returns False when password login is not configured (ADMIN_PASSWORD
    unset) or the operator kill-switch is on — fail closed either way.
    Phase 41 (M-2) lockout: consecutive failures naming ANY operator
    identity (ADMIN_USERNAME, ADMIN_EMAIL, seeded derived username,
    its collision-suffix family ``<derived>-N``, learned seeded-admin
    identities — case/whitespace variants included, see
    ``is_operator_identity``)
    lock operator login for OPERATOR_LOCKOUT_DURATION_SECONDS after
    OPERATOR_LOCKOUT_THRESHOLD attempts (mirrors the DB-user policy);
    while locked even the correct password is rejected and attempts do
    not extend the lock. Counting every alias against the ONE operator
    counter closes the guess-budget doubling where each alias (and the
    DB counter) granted its own fresh set of guesses at the shared
    ADMIN_PASSWORD. A successful operator login resets the counter
    (here for the settings credential; app/main.py login does it for
    the actual seeded DB admin row only — Phase 42 QA F1).
    """
    global _operator_failed_attempts, _operator_locked_until
    if not settings.ADMIN_PASSWORD or operator_login_disabled():
        return False
    if operator_lockout_remaining() > 0:
        logger.warning("Operator login rejected: account locked")
        return False
    expected_user = settings.ADMIN_USERNAME or ""
    expected_pw = settings.ADMIN_PASSWORD.get_secret_value()
    # Evaluate BOTH compares unconditionally (no username short-circuit
    # timing signal), then decide.
    user_ok = secrets.compare_digest(username or "", expected_user)
    pw_ok = secrets.compare_digest(password or "", expected_pw)
    if user_ok and pw_ok:
        reset_operator_lockout()
        return True
    if is_operator_identity(username):
        # A failed attempt against the operator credential itself,
        # under any of its aliases (exact name, case/whitespace
        # variant, ADMIN_EMAIL, seeded derived username). All share
        # ADMIN_PASSWORD, so all count against the one lockout —
        # otherwise each alias would grant a fresh guess budget via
        # the DB fallback. Attempts naming anyone else do not count:
        # they are not operator credential guesses and must not lock
        # the operator out.
        with _OPERATOR_LOCK:
            _operator_failed_attempts += 1
            if _operator_failed_attempts >= OPERATOR_LOCKOUT_THRESHOLD:
                _operator_locked_until = (
                    time.monotonic() + OPERATOR_LOCKOUT_DURATION_SECONDS
                )
                logger.warning(
                    "Operator login locked after %d failed attempts",
                    _operator_failed_attempts,
                )
    return False
