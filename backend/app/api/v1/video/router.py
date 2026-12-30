"""Phase 17 (W4) — video feed status API.

Mounted at /api/v1 by app/main.py. Endpoints:

  * GET  /video/status              — any authenticated user
  * GET  /video/thumbnail/{slot}    — any authenticated user (JPEG, 404 = no feed)
  * POST /video/on-air              — operator+ (director picks the on-air slot)
  * POST /video/capture/start       — operator+ (start 16-device capture)
  * POST /video/capture/stop        — operator+ (stop capture)
  * POST /video/discover            — operator+ (re-run ADB discovery now)

W2 coordination: this router is READ-ONLY with respect to the capture
pipeline -- it never touches FrameGrabber sources directly; all writes go
through ``MultiDeviceCaptureManager`` so the slot map stays consistent.

Phase 17 (W2) additions:
  * GET  /video/feed/{slot}            — MJPEG program feed
    (multipart/x-mixed-replace) for the broadcast output video layer.

    H3 (Integrity Fix Pack) — BREAKING CHANGE: this endpoint used to be
    unauthenticated ON PURPOSE (the /broadcast/output page was captured
    by an unauthenticated headless Chromium). Live observer frames must
    not be reachable by anyone who can reach the port, so it now requires
    the same authentication as /video/status and /video/thumbnail
    (``get_current_user``: Bearer JWT or X-API-Key). Headless capture must
    be updated to carry a credential. Real frames come from the manager;
    ?sim=1 (or AEGIS_VIDEO_SIMULATOR=1) streams a watermarked test
    pattern; slots without a live frame stream an honest labelled
    "NO FEED" slate.

    Phase 32 (K-C1) — the headless credential, IMPLEMENTED (this was only
    a docstring note before): a bare <img> tag cannot send headers, so
    the feed accepts a short-lived signed feed token in the query string
    (``?feed_token=``, see ``app.api.v1.video.feed_token``), minted by an
    operator via POST /video/feed-token. The output page propagates
    ``?feed_token=`` from its own URL into the <img> src, and the shell
    streamer entrypoint mints/appends it the same way. An open browser
    request with NO credential still gets 401 — the token is an
    additional narrow path (feed route only), not a weakening of H3.
    Full Bearer / X-API-Key auth keeps working unchanged.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field

from app.api.deps import TokenPayload, get_current_user, require_operator
from app.api.http_errors import client_error_detail, internal_error_detail
from app.api.v1.video.feed_token import (
    DEFAULT_FEED_TOKEN_TTL_SECONDS,
    MAX_FEED_TOKEN_TTL_SECONDS,
    MIN_FEED_TOKEN_TTL_SECONDS,
    FeedTokenError,
    get_feed_principal,
    mint_feed_token,
    token_expiry_iso,
)
from app.db.base import get_db_context
from app.services.observer_mapping.service import ObserverMappingService
from app.services.video_feed_service import (
    MJPEG_BOUNDARY,
    mjpeg_chunk,
    render_no_feed_slate,
    render_simulator_frame,
    simulator_enabled,
)
from app.vision.capture.config import CaptureTier
from app.vision.capture.multi_device import MultiDeviceCaptureManager

router = APIRouter(prefix="/video", tags=["Video"])

logger = logging.getLogger("aegis.api.video")


# ────────────────────────────────────────────────────────────────
# Phase 17 (W4): label provider + manager singleton
# ────────────────────────────────────────────────────────────────

async def _db_label_provider() -> Dict[int, Tuple[Optional[str], Optional[str]]]:
    """Read slot -> (team_id, team_name) from the Phase 12/16 DB mapping.

    Team names are NEVER hardcoded here -- they come from the
    observer_slots table (assigned via PUT /api/v1/observers/{n}/assign).
    Without a DB the manager falls back to "Unassigned" labels; the
    supervisor retries on its next tick.
    """
    async with get_db_context() as db:
        service = ObserverMappingService(db)
        slots = await service.list_slots()
        labels: Dict[int, Tuple[Optional[str], Optional[str]]] = {}
        for slot in slots:
            labels[slot.slot_number] = (
                slot.team_id,
                await service.team_name(slot.team_id),
            )
        return labels


# Phase 17 (W4): single process-wide manager. app/main.py wires
# ConnectionManager.broadcast as a listener in lifespan().
multi_device_manager = MultiDeviceCaptureManager(
    label_provider=_db_label_provider,
)


# ────────────────────────────────────────────────────────────────
# Schemas
# ────────────────────────────────────────────────────────────────

class TierProfile(BaseModel):
    """Phase 46 capture-tier profile (CaptureTierProfile.as_dict())."""

    tier: str
    max_size: int
    max_fps: int
    video_bit_rate: int
    turn_screen_off: bool = False
    meets_1080p60: bool = False


class SlotFeedStatus(BaseModel):
    slot_number: int
    team_id: Optional[str] = None
    team_name: Optional[str] = None
    label: str
    status: str  # connected | disconnected | reconnecting | no_feed
    serial: Optional[str] = None
    model: Optional[str] = None
    connection_type: Optional[str] = None
    on_air: bool = False
    thumbnail_url: Optional[str] = None
    fps_target: Optional[int] = None
    frames_captured: int = 0
    last_frame_age_s: Optional[float] = None
    last_error: Optional[str] = None
    adb_misses: int = 0
    # Phase 22 (W3, M1): feed-health score + latency-sync offset.
    health_score: Optional[float] = None
    health_status: Optional[str] = None
    frame_drops: Optional[int] = None
    sync_offset_ms: Optional[float] = None
    sync_within_tolerance: Optional[bool] = None
    # Phase 46: effective capture tier for this slot. The manager
    # already computed these; the schema used to drop them, so the
    # 1080p60 program claim was unverifiable from the API.
    capture_tier: Optional[str] = None
    tier_profile: Optional[TierProfile] = None
    program_quality_met: bool = False


class VideoStatusResponse(BaseModel):
    capture_running: bool
    capture_backend: str
    on_air_slot: Optional[int] = None
    generated_at: str
    counts: Dict[str, int]
    slots: List[SlotFeedStatus]
    # Phase 22 (W3, M1): backup pool + fleet latency alignment.
    backup_pool: Optional[Dict[str, Any]] = None
    recent_failovers: List[Dict[str, Any]] = []
    latency_sync: Optional[Dict[str, Any]] = None
    # Phase 46: both tier profiles (program 1920/60 vs analysis
    # 960/15 by default), so a capped program tier is visible.
    tier_summary: Optional[Dict[str, Any]] = None


class OnAirRequest(BaseModel):
    slot_number: int = Field(..., ge=1, le=16, description="Observer slot 1..16")


class OnAirResponse(BaseModel):
    slot_number: int
    team_id: Optional[str] = None
    team_name: Optional[str] = None
    label: str
    feed_status: str
    set_by: str
    at: str
    # Phase 46: effective program tier the on-air slot was promoted to.
    capture_tier: Optional[str] = None
    tier_profile: Optional[TierProfile] = None
    capture_backend: Optional[str] = None


class DiscoverResponse(BaseModel):
    devices_seen: int
    slots_mapped: int
    newly_mapped: List[Dict[str, Any]]


class FeedTokenRequest(BaseModel):
    ttl_seconds: int = Field(
        default=DEFAULT_FEED_TOKEN_TTL_SECONDS,
        ge=MIN_FEED_TOKEN_TTL_SECONDS,
        le=MAX_FEED_TOKEN_TTL_SECONDS,
        description="Token lifetime in seconds (60..3600, default 600).",
    )


class FeedTokenResponse(BaseModel):
    feed_token: str
    feed_url_template: str
    expires_at: Optional[str] = None
    ttl_seconds: int


# ────────────────────────────────────────────────────────────────
# Endpoints
# ────────────────────────────────────────────────────────────────

@router.get("/status", response_model=VideoStatusResponse)
async def video_status(
    _user: TokenPayload = Depends(get_current_user),
):
    """Per-slot feed status for the director wall (16 thumbnails).

    Any authenticated user. ``thumbnail_url`` is present only for slots
    with a live feed; missing URLs mean honest "no feed", never a
    placeholder image.
    """
    return await multi_device_manager.get_status()


@router.get("/thumbnail/{slot_number}")
async def video_thumbnail(
    slot_number: int,
    _user: TokenPayload = Depends(get_current_user),
):
    """Latest frame of a slot as JPEG, downscaled for the director wall.

    404 when the slot has no live frame -- the director UI must render an
    honest "NO FEED" tile, not a fake image.
    """
    if not 1 <= slot_number <= 16:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="slot_number must be 1..16",
        )
    jpeg = await multi_device_manager.thumbnail_jpeg(slot_number)
    if jpeg is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"no live frame for slot {slot_number}",
        )
    return StreamingResponse(
        iter([jpeg]),
        media_type="image/jpeg",
        headers={"Cache-Control": "no-store"},
    )


@router.post("/on-air", response_model=OnAirResponse)
async def set_on_air(
    payload: OnAirRequest,
    user: TokenPayload = Depends(require_operator),
):
    """Director picks which observer slot is on air.

    Operator+ only. Broadcasts ``video.on_air`` over /ws/live (see the
    contract at the bottom of multi_device.py) so W2's video layer can
    switch the program feed. A slot may be selected even while its feed is
    down -- the response reports the live ``feed_status`` so the UI warns.
    """
    try:
        result = await multi_device_manager.set_on_air(
            payload.slot_number, set_by=user.username
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=client_error_detail(exc, fallback="Invalid on-air slot.")
        )
    return result


@router.post("/capture/start", response_model=VideoStatusResponse)
async def start_capture(
    _user: TokenPayload = Depends(require_operator),
):
    """Start 16-device capture (ADB discovery + supervisor). Operator+.

    NOT started automatically at boot -- an operator starts it on
    tournament day after the phones are connected (see
    docs/OBSERVER_SETUP.md).
    """
    return await multi_device_manager.start()


@router.post("/capture/stop")
async def stop_capture(
    _user: TokenPayload = Depends(require_operator),
):
    """Stop capture and the supervisor. Operator+."""
    await multi_device_manager.stop()
    return {"stopped": True}


@router.post("/feed-token", response_model=FeedTokenResponse)
async def mint_feed_token_endpoint(
    payload: FeedTokenRequest,
    _user: TokenPayload = Depends(require_operator),
):
    """Mint a short-lived signed feed token (Phase 32, K-C1). Operator+.

    The token is valid ONLY on GET /video/feed/{slot} (feed-wide, so the
    director can switch slots mid-broadcast without re-minting). Pass it
    as ``?feed_token=`` on the feed URL, or on the /broadcast/output
    page URL, which propagates it into the <img> src. It is NOT a general
    credential: it cannot call any other endpoint. See
    ``app.api.v1.video.feed_token`` for the honest limits (bearer until
    expiry, no revocation list — keep the TTL short).
    """
    try:
        token = mint_feed_token(payload.ttl_seconds)
    except FeedTokenError as exc:
        # FeedTokenRequest already enforces the TTL bounds (422), so a
        # FeedTokenError reaching here is the signing-key configuration
        # failure — internal, not client-actionable: generic detail,
        # scrubbed diagnostic logged server-side.
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=internal_error_detail(
                exc,
                fallback="Feed token unavailable.",
                context="feed token mint",
            ),
        )
    return FeedTokenResponse(
        feed_token=token,
        feed_url_template="/api/v1/video/feed/{slot}?feed_token=" + token,
        expires_at=token_expiry_iso(token),
        ttl_seconds=payload.ttl_seconds,
    )


@router.post("/discover", response_model=DiscoverResponse)
async def discover_devices(
    _user: TokenPayload = Depends(require_operator),
):
    """Re-run ADB discovery and slot mapping immediately. Operator+.

    The supervisor already does this every tick; this endpoint is for the
    tournament-day checklist ("plug the last phone in, hit rediscover").
    """
    return await multi_device_manager.discover_and_map()


# ────────────────────────────────────────────────────────────────
# Phase 17 (W2): MJPEG program feed for the broadcast video layer
# ────────────────────────────────────────────────────────────────

def _no_feed_reason(slot_info: Dict[str, Any]) -> str:
    """Human-readable honest reason for a slot without a live frame."""
    status_value = slot_info.get("status", "no_feed")
    last_error = slot_info.get("last_error")
    if last_error:
        return str(last_error)[:120]
    reasons = {
        "disconnected": "device not seen by ADB — reconnect the observer phone",
        "reconnecting": "capture retrying — device may be waking up",
        "no_feed": "capture not started — operator: POST /api/v1/video/capture/start",
    }
    return reasons.get(status_value, "no live frame from device")


def _resolve_feed_fps(
    slot_number: int, sim: bool, requested: Optional[float]
) -> Tuple[float, str]:
    """Effective MJPEG fps for a slot (Phase 46).

    The on-air (program) slot follows the program tier (1920/60 by
    default); every other slot stays capped at the analysis tier
    (960/15). Before Phase 46 a flat 1-10 fps query cap throttled the
    program feed to 10 fps no matter what the capture tier delivered.
    An explicit ``?fps=`` below the tier cap is honoured; above it, it
    is clamped to the tier (the effective value is reported in the
    ``X-Aegis-Feed-Fps`` header, never silently different).
    """
    tier = (
        CaptureTier.PROGRAM
        if sim or multi_device_manager.get_on_air() == slot_number
        else CaptureTier.ANALYSIS
    )
    cap = float(multi_device_manager.capture_config.tier_profile(tier).max_fps)
    fps = cap if requested is None else min(float(requested), cap)
    return max(1.0, fps), tier.value


# ── Phase 46 QA: MJPEG DoS/CPU bounds ────────────────────────────────
# A program-tier client used to cost one full-res JPEG encode per
# frame per client at 60 fps, with no client cap, the NO FEED slate
# re-rendered at 60 fps, and no sleep at all when encode overran the
# frame period (busy loop). Bounds now:
#   * encode-once fan-out: concurrent clients of the same
#     (slot, sim, quality, fps bucket) share one encoded chunk per
#     frame period via _mjpeg_chunk_cache (lock-coalesced misses);
#   * a hard concurrent-client cap (503 beyond it);
#   * slate pacing capped at MJPEG_SLATE_MAX_FPS;
#   * every iteration sleeps at least MJPEG_MIN_YIELD_S;
#   * tier/fps re-resolved every frame, so an on-air promotion or
#     demotion re-paces a live stream. The X-Aegis-Feed-Tier/Fps
#     response headers CANNOT change mid-stream (HTTP), so they
#     report the values at connect time; /video/status is the live
#     source of truth for the current tier.

MJPEG_SLATE_MAX_FPS = 5.0
MJPEG_MIN_YIELD_S = 0.001
DEFAULT_MAX_MJPEG_CLIENTS = 8
_MJPEG_CACHE_MAX_ENTRIES = 64

_mjpeg_clients = 0
# key -> (expires_monotonic, chunk, is_slate)
_mjpeg_chunk_cache: Dict[Tuple[int, bool, int, int], Tuple[float, bytes, bool]] = {}
_mjpeg_chunk_locks: Dict[Tuple[int, bool, int, int], asyncio.Lock] = {}


def _max_mjpeg_clients() -> int:
    raw = os.getenv("AEGIS_MJPEG_MAX_CLIENTS")
    if raw is None:
        return DEFAULT_MAX_MJPEG_CLIENTS
    try:
        return max(1, min(64, int(raw)))
    except ValueError:
        logger.warning(
            "invalid AEGIS_MJPEG_MAX_CLIENTS=%r; falling back to %s",
            raw, DEFAULT_MAX_MJPEG_CLIENTS)
        return DEFAULT_MAX_MJPEG_CLIENTS


def _mjpeg_client_count() -> int:
    return _mjpeg_clients


def _acquire_mjpeg_client() -> bool:
    """Take a client slot; False when the cap is reached.

    Synchronous check-and-increment: safe on the single event loop
    (no await between check and increment)."""
    global _mjpeg_clients
    if _mjpeg_clients >= _max_mjpeg_clients():
        return False
    _mjpeg_clients += 1
    return True


def _clear_mjpeg_cache() -> None:
    """Drop shared chunks (tests / operator reset)."""
    _mjpeg_chunk_cache.clear()
    _mjpeg_chunk_locks.clear()


def _mjpeg_pacing_delay(
    deadline: float, period: float, now: Optional[float] = None
) -> Tuple[float, float]:
    """(sleep_seconds, new_deadline) for the next frame.

    Paced against a deadline so encode time counts toward the
    period. Falling behind resets the deadline (no burst catch-up
    of stale frames) but still sleeps MJPEG_MIN_YIELD_S: an encode
    slower than the period must not become a no-sleep busy loop
    starving the event loop."""
    now = time.monotonic() if now is None else now
    deadline += period
    delay = deadline - now
    if delay < MJPEG_MIN_YIELD_S:
        return MJPEG_MIN_YIELD_S, now + MJPEG_MIN_YIELD_S
    return delay, deadline


async def _produce_mjpeg_chunk(
    slot_number: int, sim: bool, quality: int
) -> Tuple[bytes, bool]:
    """One MJPEG chunk + whether it is the NO FEED slate."""
    if sim:
        jpeg = await asyncio.to_thread(
            render_simulator_frame, slot_number, quality)
        return mjpeg_chunk(jpeg), False
    if not multi_device_manager.running:
        reason = "capture not started — operator: POST /api/v1/video/capture/start"
        jpeg = await asyncio.to_thread(
            render_no_feed_slate, slot_number, reason, quality)
        return mjpeg_chunk(jpeg), True
    try:
        jpeg = await multi_device_manager.program_jpeg(
            slot_number, quality=quality)
    except ValueError:
        jpeg = None  # unknown slot handled below via slot_status
    if jpeg is None:
        try:
            info = await multi_device_manager.slot_status(slot_number)
        except ValueError:
            info = {"status": "no_feed"}
        slate = await asyncio.to_thread(
            render_no_feed_slate, slot_number, _no_feed_reason(info), quality)
        return mjpeg_chunk(slate), True
    return mjpeg_chunk(jpeg), False


async def _shared_mjpeg_chunk(
    slot_number: int, sim: bool, quality: int, fps: float
) -> Tuple[bytes, bool]:
    """Encode-once fan-out: one encode per frame period shared by
    every client in the same (slot, sim, quality, fps bucket).

    Under encode overrun the cached frame may repeat for one period
    rather than re-encoding back-to-back -- deliberate CPU bound."""
    key = (slot_number, sim, quality, int(round(fps)))
    now = time.monotonic()
    hit = _mjpeg_chunk_cache.get(key)
    if hit is not None and hit[0] > now:
        return hit[1], hit[2]
    lock = _mjpeg_chunk_locks.get(key)
    if lock is None:
        lock = _mjpeg_chunk_locks[key] = asyncio.Lock()
    async with lock:
        now = time.monotonic()
        hit = _mjpeg_chunk_cache.get(key)
        if hit is not None and hit[0] > now:
            return hit[1], hit[2]
        chunk, is_slate = await _produce_mjpeg_chunk(slot_number, sim, quality)
        ttl = (1.0 / MJPEG_SLATE_MAX_FPS if is_slate
               else 1.0 / max(1.0, fps))
        if len(_mjpeg_chunk_cache) >= _MJPEG_CACHE_MAX_ENTRIES:
            # RE-QA: evict cache entries freely, but never drop a
            # per-key lock that is held or has waiters — a producer
            # refreshing that key would lose coalescing and a second
            # producer could start under a fresh lock (duplicate
            # encode; older chunk overwriting the newer). Idle locks
            # are pruned so the lock dict stays bounded.
            def _evict(k) -> None:
                _mjpeg_chunk_cache.pop(k, None)
                held = _mjpeg_chunk_locks.get(k)
                if held is not None and not held.locked() \
                        and not getattr(held, "_waiters", None):
                    _mjpeg_chunk_locks.pop(k, None)

            expired = [k for k, v in _mjpeg_chunk_cache.items()
                       if v[0] <= now]
            for k in expired:
                _evict(k)
            while len(_mjpeg_chunk_cache) >= _MJPEG_CACHE_MAX_ENTRIES:
                oldest = min(_mjpeg_chunk_cache,
                             key=lambda k: _mjpeg_chunk_cache[k][0])
                _evict(oldest)
        _mjpeg_chunk_cache[key] = (time.monotonic() + ttl, chunk, is_slate)
        return chunk, is_slate


async def _mjpeg_program_stream(
    slot_number: int,
    sim: bool,
    fps: float,
    quality: int,
    requested_fps: Optional[float] = None,
) -> Any:
    """Async generator of MJPEG multipart chunks for one slot.

    ``fps`` is the connect-time pacing (reported in headers);
    ``requested_fps`` is the client's explicit ?fps= (None = tier
    default). Tier/fps are re-resolved every frame so an on-air
    change re-paces this stream; headers cannot follow (see the
    Phase 46 QA bounds note above)."""
    deadline = time.monotonic()
    while True:
        effective_fps, _tier = _resolve_feed_fps(
            slot_number, sim, requested_fps)
        chunk, is_slate = await _shared_mjpeg_chunk(
            slot_number, sim, quality, effective_fps)
        yield chunk
        pacing_fps = (min(effective_fps, MJPEG_SLATE_MAX_FPS)
                      if is_slate else effective_fps)
        delay, deadline = _mjpeg_pacing_delay(deadline, 1.0 / pacing_fps)
        await asyncio.sleep(delay)


class _MjpegClientStream:
    """Async iterator releasing the client slot on exhaustion/close.

    A plain async generator's finally does not run when aclose() is
    called before the first __anext__ (body never entered), which
    would leak the slot for a client that disconnects before the
    first frame. This wrapper's aclose always releases (idempotent
    release closure shared with the response background task)."""

    def __init__(self, agen: Any, release: Any) -> None:
        self._agen = agen
        self._release = release

    def __aiter__(self) -> "_MjpegClientStream":
        return self

    async def __anext__(self) -> bytes:
        try:
            return await self._agen.__anext__()
        except StopAsyncIteration:
            self._release()
            raise

    async def aclose(self) -> None:
        try:
            await self._agen.aclose()
        finally:
            self._release()


@router.get("/feed/{slot_number}")
async def video_feed(
    slot_number: int,
    _user: TokenPayload = Depends(get_feed_principal),
    sim: bool = Query(
        default=False,
        description="Simulator mode: stream a watermarked test pattern "
        "instead of the real feed (also forced by AEGIS_VIDEO_SIMULATOR=1).",
    ),
    fps: Optional[float] = Query(
        default=None, ge=1.0, le=120.0,
        description="Stream frame rate. Default: the slot's capture "
        "tier (program 60 / analysis 15 by default); values above the "
        "tier cap are clamped to it (see X-Aegis-Feed-Fps header).",
    ),
    quality: int = Query(
        default=80, ge=30, le=95,
        description="JPEG quality (30-95).",
    ),
):
    """MJPEG program feed for one observer slot (Phase 17 W2).

    ``multipart/x-mixed-replace`` — the broadcast output video layer
    displays it with a plain ``<img>`` tag; no WebRTC needed.

    AUTHENTICATED (H3, Integrity Fix Pack — breaking change): any
    authenticated user, same dependency as /status and /thumbnail.
    Previously this stream was deliberately unauthenticated for headless
    Chromium capture of /broadcast/output; that capture must now carry a
    Bearer JWT or X-API-Key credential.

    Phase 32 (K-C1): the feed ALSO accepts a short-lived signed token
    (``?feed_token=``, minted by an operator via POST /video/feed-token)
    because a bare <img> tag cannot send headers. The token is valid on
    this route only. Without any credential the response is still 401.

    Modes:
      * REAL (default): frames from the W4 capture manager (ADB observer
        phones). A slot with no live frame streams an honest labelled
        "NO FEED" slate — never stale or fake footage.
      * SIMULATOR (?sim=1 or AEGIS_VIDEO_SIMULATOR=1): a generated test
        pattern with a big "SIMULATED FEED" watermark.
    """
    if not 1 <= slot_number <= multi_device_manager.max_slots:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"slot_number must be 1..{multi_device_manager.max_slots}",
        )
    use_sim = sim or simulator_enabled()
    effective_fps, feed_tier = _resolve_feed_fps(slot_number, use_sim, fps)
    if not _acquire_mjpeg_client():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="too many concurrent MJPEG feed clients; retry shortly",
            headers={"Retry-After": "5"},
        )
    released = False

    def _release() -> None:
        # Idempotent: generator finally AND response background both
        # fire on a normal disconnect; either alone covers the paths
        # where the other never runs (never-iterated response).
        global _mjpeg_clients
        nonlocal released
        if not released:
            released = True
            _mjpeg_clients = max(0, _mjpeg_clients - 1)

    started_at = time.strftime("%Y-%m-%dT%H:%M:%S")
    return StreamingResponse(
        _MjpegClientStream(
            # requested_fps only when the client asked explicitly;
            # None (tier default) is the stream's own default, and
            # omitting it keeps the 4-arg call shape other code and
            # tests substitute for _mjpeg_program_stream.
            _mjpeg_program_stream(
                slot_number, use_sim, effective_fps, quality,
                **({"requested_fps": fps} if fps is not None else {}),
            ),
            _release,
        ),
        media_type=f"multipart/x-mixed-replace; boundary={MJPEG_BOUNDARY}",
        headers={
            "Cache-Control": "no-store",
            "X-Aegis-Feed-Slot": str(slot_number),
            "X-Aegis-Feed-Mode": "simulator" if use_sim else "real",
            # Connect-time values; pacing re-resolves on on-air
            # change but headers cannot change mid-stream.
            "X-Aegis-Feed-Tier": feed_tier,
            "X-Aegis-Feed-Fps": f"{effective_fps:g}",
            "X-Aegis-Feed-Started": started_at,
        },
        background=BackgroundTask(_release),
    )
