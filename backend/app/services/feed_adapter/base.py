# backend/app/services/feed_adapter/base.py
"""Base feed adapter ABC — every game-data source implements this."""

from __future__ import annotations

import asyncio
import hashlib
from abc import ABC, abstractmethod
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple, TYPE_CHECKING

import structlog

from app.core.event_bus import EventPriority

from .schemas import BUS_EVENT_TYPE_MAP, NormalizedEvent

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.core.event_bus import EventBus

logger = structlog.get_logger("aegis.feed_adapter")


class IngestConflictError(Exception):
    """Same client event_id re-ingested with a DIFFERENT payload.

    Phase 46 QA: idempotency keyed on event_id alone silently dropped
    the second event and returned the first event's bus id — a client
    reusing an id for a different kill/knock lost it with a success
    response. A true retry (same payload) still returns the original
    bus id; a payload mismatch raises this instead. The feed router
    maps it to HTTP 409.
    """

    def __init__(self, client_event_id: str, existing_bus_event_id: str) -> None:
        self.client_event_id = client_event_id
        self.existing_bus_event_id = existing_bus_event_id
        super().__init__(
            f"event_id {client_event_id!r} was already ingested with a "
            "different payload; refusing to silently drop this event. "
            "Use a new event_id for a different event."
        )


def _canonical(value: Any) -> Any:
    """Type-tagged canonical form for payload fingerprinting.

    Distinguishes 1 / 1.0 / True / "1" and dict key types, sorts dict
    and set entries, so two payloads fingerprint equal only when they
    are semantically the same event content.
    """
    if value is None or isinstance(value, (bool, int, float, str)):
        return (type(value).__name__, value)
    if isinstance(value, dict):
        return ("dict", tuple(sorted(
            ((_canonical(k), _canonical(v)) for k, v in value.items()),
            key=repr,
        )))
    if isinstance(value, (list, tuple)):
        return (type(value).__name__, tuple(_canonical(v) for v in value))
    if isinstance(value, (set, frozenset)):
        return (type(value).__name__,
                tuple(sorted((_canonical(v) for v in value), key=repr)))
    return (type(value).__qualname__, repr(value))


def payload_fingerprint(event: NormalizedEvent) -> str:
    """Fingerprint of an event's semantic payload.

    Covers event_type, match and the structured actor/victim/weapon
    fields plus the free-form payload. Deliberately excludes ``ts``
    (a retry may regenerate it) and ``source`` (server-stamped
    provenance, not client payload) — neither makes it a different
    event; everything that changes what downstream consumers see as
    the event itself is included.
    """
    canonical = _canonical({
        "event_type": event.event_type.value,
        "match_id": event.match_id,
        "player": event.player,
        "team": event.team,
        "victim": event.victim,
        "victim_team": event.victim_team,
        "weapon": event.weapon,
        "payload": event.payload,
    })
    return hashlib.sha256(repr(canonical).encode("utf-8")).hexdigest()


class BaseFeedAdapter(ABC):
    """Contract for game feed sources.

    Implementations:
      * connect()    — open the source (socket, file, observer relay...).
      * disconnect() — close it cleanly.
      * ingest()     — validate + publish ONE normalized event to the bus
                       (concrete implementation shared here).
    """

    adapter_id: str = "base"
    name: str = "Base feed adapter"

    #: Bounded idempotency window:
    #: client event_id -> (payload fingerprint, bus event_id).
    MAX_SEEN_EVENT_IDS = 10000

    def __init__(self, bus: Optional["EventBus"] = None) -> None:
        self._bus = bus
        self._connected = False
        self._ingested = 0
        # Phase 46: ingest idempotency. A client retrying a partially
        # failed batch re-sends already-published events under the
        # same event_id; without this map each retry duplicated them
        # on the bus (double kills in standings/replay). The lock
        # makes check+publish atomic against concurrent retries.
        self._seen_event_ids: OrderedDict[str, Tuple[str, str]] = OrderedDict()
        self._ingest_lock = asyncio.Lock()

    @abstractmethod
    async def connect(self) -> None:
        """Open the feed source. Must set self._connected = True."""

    @abstractmethod
    async def disconnect(self) -> None:
        """Close the feed source. Must set self._connected = False."""

    async def ingest(self, event: NormalizedEvent) -> str:
        """Validate (pydantic already did) and publish to the event bus.

        Raises RuntimeError when no bus is attached or the bus dropped
        the event — ingestion must never silently vanish.
        """
        if self._bus is None:
            raise RuntimeError(
                f"Feed adapter {self.adapter_id!r} has no event bus attached."
            )
        async with self._ingest_lock:
            return await self._ingest_locked(event)

    async def _ingest_locked(self, event: NormalizedEvent) -> str:
        client_id = event.event_id if isinstance(event.event_id, str) else ""
        fingerprint = payload_fingerprint(event) if client_id else ""
        if client_id and client_id in self._seen_event_ids:
            seen_fingerprint, seen_bus_id = self._seen_event_ids[client_id]
            if seen_fingerprint != fingerprint:
                # Same id, different event: never silently drop it
                # behind the first event's success (Phase 46 QA).
                logger.warning(
                    "Feed ingest event_id conflict",
                    adapter=self.adapter_id,
                    client_event_id=client_id,
                )
                raise IngestConflictError(client_id, seen_bus_id)
            self._seen_event_ids.move_to_end(client_id)
            return seen_bus_id
        # Provenance stamping (Integrity C2): an event that reaches the
        # bus without a source gets THIS adapter's identity — the vision
        # adapter stamps "vision_killfeed" (never a trusted headshot
        # source), the simulator stamps "simulator". Human console entry
        # is stamped earlier, server-side, by the ingest endpoint from
        # the caller's role, and is never overwritten here.
        if event.source is None:
            event.source = (
                "vision_killfeed" if self.adapter_id == "vision" else self.adapter_id
            )
        bus_type = BUS_EVENT_TYPE_MAP[event.event_type]
        priority = (
            EventPriority.HIGH
            if event.event_type in ("kill", "knock", "team_wipe")
            else EventPriority.MEDIUM
        )
        event_id = await self._bus.publish(
            event_type=bus_type,
            data=event.to_bus_payload(),
            priority=priority,
            match_id=event.match_id,
            source=f"feed_adapter:{self.adapter_id}",
        )
        if event_id is None:
            raise RuntimeError(
                f"Event bus dropped ingest of {event.event_id} "
                f"({event.event_type}); is the bus running?"
            )
        self._ingested += 1
        if client_id:
            self._seen_event_ids[client_id] = (fingerprint, event_id)
            while len(self._seen_event_ids) > self.MAX_SEEN_EVENT_IDS:
                self._seen_event_ids.popitem(last=False)
        logger.debug(
            "Feed event ingested",
            adapter=self.adapter_id,
            bus_type=bus_type,
            event_id=event_id,
        )
        return event_id

    def status(self) -> Dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "name": self.name,
            "connected": self._connected,
            "ingested_events": self._ingested,
            "supported_event_types": [t.value for t in BUS_EVENT_TYPE_MAP],
        }
