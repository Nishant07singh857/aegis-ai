# backend/tests/unit/test_phase41_b1_scrubbed_traceback.py
"""Phase 41 Batch 1 — residual surrogate-``exc_info`` scrub sites.

Phase 40 Batch 5 fixed ``app.utils.async_utils.create_task_safe``:
it logs a pre-formatted, fully scrubbed traceback STRING instead of
``exc_info`` frames, because a locals-printing renderer (structlog
dev / rich — the renderer this suite's conftest configures) leaks
frame-local values verbatim even when the exception value in the
tuple is a scrubbed surrogate: the frames are the ORIGINAL frames,
and the caller's frame local holding the raw exception leaks too.

The same surrogate pattern remained at 16 sites, all converted here
to the scrubbed-text pattern:

* ``app.db.base`` (7, stdlib logger — traceback text as a ``%s``
  arg, every dynamic value an arg so ``%`` in scrubbed text can
  never be reinterpreted as a format spec): ``get_db`` x2,
  ``get_db_context`` x2, ``get_db_with_retry`` non-retryable,
  ``init_db``, ``close_db``. ``_scrubbed_exc_info`` is replaced by
  ``_scrubbed_traceback`` (format + scrub the whole text).
* ``app.api.deps`` (4, stdlib logger): seed, persistent revoke,
  REST ``is_active``, WS ``is_active``.
* ``app.core.event_bus`` (4, structlog — ``traceback_text=``,
  mirroring async_utils): connect, publish, subscriber dispatch,
  event-processing queue.
* ``app.main`` lifespan (1, structlog): EventBus start failure.

Proof style (mirrors the Phase 38 M-3 suite): FAKE placeholders
only. Each site is driven with an exception whose message embeds
the fake DATABASE_URL *and* whose raising frame holds a distinct
frame-local secret (``_FRAME_SECRET``, present NOWHERE in the
message — only a locals-printing renderer handed the frames could
emit it). Every test asserts: the site's log record exists at the
original level, ``record.exc_info is None`` (no frames handed to
the renderer), neither secret appears anywhere in the formatted
capture, benign detail ("connection refused") survives, and the
scrubbed traceback text ("Traceback") is actually logged.

Non-vacuity: ``test_old_surrogate_shape_would_leak_frame_local``
logs the OLD shape (scrubbed surrogate value + original frames)
through the configured structlog renderer and asserts the
frame-local secret DOES appear. An AST guard additionally proves
no ``exc_info=`` keyword remains in any of the four files.
"""

from __future__ import annotations

import ast
import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.exc import SQLAlchemyError

pytestmark = pytest.mark.unit

# ── Fake placeholders ONLY (never real credentials, never real hosts) ──
_FAKE_USER = "fakeuser"
_FAKE_PASS = "fakepass-TEST-ONLY"
_FAKE_HOST = "fakehost.invalid"
_FAKE_DB = "fakedb"
_FAKE_URL = (
    f"postgresql+asyncpg://{_FAKE_USER}:{_FAKE_PASS}@{_FAKE_HOST}:5432/{_FAKE_DB}"
)
_FAKE_MSG = (
    f"connection refused: server at {_FAKE_HOST} rejected auth for "
    f"{_FAKE_USER} via {_FAKE_URL} password={_FAKE_PASS}"
)
# Lives ONLY in a raising frame's locals — never in any message.
_FRAME_SECRET = "frame-local-fakepass-TEST-ONLY"
_SECRETS = (_FAKE_PASS, _FAKE_URL, f"{_FAKE_USER}:{_FAKE_PASS}", _FRAME_SECRET)

_BACKEND_DIR = Path(__file__).resolve().parent.parent.parent

# Imported at module top ON PURPOSE (see the Phase 37/38 suites):
# importing app modules configures logging, which would detach
# pytest's caplog handler if it happened after fixture setup.
from app.db import base as base_module  # noqa: E402
import app.api.deps as deps_module  # noqa: E402
import importlib  # noqa: E402

# NB: ``app.core.event_bus`` attribute is the singleton instance, so
# ``import app.core.event_bus as m`` binds the instance, not module.
event_bus_module = importlib.import_module("app.core.event_bus")
from app.core.event_bus import BaseEvent, EventBus, EventRecord  # noqa: E402
from app.core.security import TokenPayload  # noqa: E402
from test_phase33_db_boot_fail_fast import _fpdf_stub_if_absent  # noqa: E402


# ── Raising helpers: secret in frame locals AND in the message ────────


def _boom_runtime():
    db_password = _FRAME_SECRET  # noqa: F841 - frame-local probe
    raise RuntimeError(_FAKE_MSG)


async def _aboom_runtime(*args, **kwargs):
    db_password = _FRAME_SECRET  # noqa: F841 - frame-local probe
    raise RuntimeError(_FAKE_MSG)


def _boom_sqlalchemy():
    db_password = _FRAME_SECRET  # noqa: F841 - frame-local probe
    raise SQLAlchemyError(_FAKE_MSG)


async def _aboom_sqlalchemy(*args, **kwargs):
    db_password = _FRAME_SECRET  # noqa: F841 - frame-local probe
    raise SQLAlchemyError(_FAKE_MSG)


def _captured(boom) -> BaseException:
    """Exception instance whose traceback holds the secret-local frame."""
    try:
        boom()
    except BaseException as exc:  # noqa: BLE001 - test capture
        return exc
    raise AssertionError("boom did not raise")


# ── Capture assertions ─────────────────────────────────────────────────


@pytest.fixture
def _logs(caplog):
    for name in ("aegis.db", "aegis.api.deps", "aegis.event_bus", "aegis.main"):
        caplog.set_level(logging.DEBUG, logger=name)
    return caplog


def _formatted(caplog) -> str:
    fmt = logging.Formatter()
    return "\n".join(fmt.format(r) for r in caplog.records)


def _assert_site_clean(caplog, marker: str, level: int) -> None:
    """The site logged at its original level, handed NO frames to
    the renderer, leaked no secret (message or frame-local), kept
    benign detail, and still logged a (scrubbed) traceback."""
    records = [r for r in caplog.records if marker in r.getMessage()]
    assert records, f"no log record containing {marker!r}"
    for record in records:
        assert record.levelno == level, marker
        assert record.exc_info is None, (
            f"{marker}: frames handed to renderer via exc_info"
        )
    text = _formatted(caplog)
    for secret in _SECRETS:
        assert secret not in text, secret
    assert "connection refused" in text, marker
    assert "Traceback" in text, marker


# ── Fakes ──────────────────────────────────────────────────────────────


class _FakeSession:
    def __init__(self, commit_side_effect=None):
        self.commit = AsyncMock(side_effect=commit_side_effect)
        self.rollback = AsyncMock()
        self.close = AsyncMock()


class _FakeSessionCM:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *exc):
        return False


class _FakeBeginCM:
    async def __aenter__(self):
        _boom_runtime()

    async def __aexit__(self, *exc):
        return False


async def _drain(gen):
    async for _ in gen:
        pass


# ══════════════════════════════════════════════════════════════════════
# Helper + non-vacuity + source guard
# ══════════════════════════════════════════════════════════════════════


def test_scrubbed_traceback_helper_scrubs_message_and_chain():
    """Chained exception: format_exception prints the whole chain;
    every line must be scrubbed, benign detail kept."""
    try:
        try:
            _boom_runtime()
        except RuntimeError as inner:
            raise ValueError(f"wrapper {_FAKE_URL}") from inner
    except ValueError as exc:
        text = base_module._scrubbed_traceback(exc)
    for secret in _SECRETS:
        assert secret not in text, secret
    assert "Traceback" in text
    assert "connection refused" in text


def test_old_surrogate_shape_would_leak_frame_local(caplog):
    """Non-vacuity: the OLD shape (scrubbed surrogate value +
    ORIGINAL frames) through the configured structlog dev renderer
    MUST leak the frame-local secret. If this ever passes with no
    leak, the harness is blind and the site tests prove nothing."""
    pytest.importorskip("rich")
    import structlog

    caplog.set_level(logging.DEBUG, logger="aegis.phase41.nonvacuity")
    log = structlog.get_logger("aegis.phase41.nonvacuity")
    raw = _captured(_boom_runtime)
    surrogate = Exception("connection refused password=<redacted>")
    log.error(
        "old-shape site failed",
        exc_info=(type(raw), surrogate, raw.__traceback__),
    )
    assert _FRAME_SECRET in _formatted(caplog), "harness is blind to frame locals"


def test_no_exc_info_keyword_remains_in_converted_files():
    """AST guard: no call in the four converted files passes
    ``exc_info=`` (docstring/comment mentions don't count), and the
    surrogate helper name is gone entirely."""
    for rel in (
        "app/db/base.py",
        "app/api/deps.py",
        "app/core/event_bus.py",
        "app/main.py",
    ):
        source = (_BACKEND_DIR / rel).read_text()
        assert "_scrubbed_exc_info" not in source, rel
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                keywords = {kw.arg for kw in node.keywords}
                assert "exc_info" not in keywords, f"{rel}:{node.lineno}"


# ══════════════════════════════════════════════════════════════════════
# app.db.base — 7 sites
# ══════════════════════════════════════════════════════════════════════


class TestDbBaseSites:
    async def test_get_db_sqlalchemy_branch(self, monkeypatch, _logs):
        session = _FakeSession(commit_side_effect=_aboom_sqlalchemy)
        monkeypatch.setattr(
            base_module, "AsyncSessionLocal", lambda: _FakeSessionCM(session)
        )
        with pytest.raises(SQLAlchemyError):
            await _drain(base_module.get_db())
        _assert_site_clean(_logs, "Database session error", logging.ERROR)

    async def test_get_db_generic_branch(self, monkeypatch, _logs):
        session = _FakeSession()
        monkeypatch.setattr(
            base_module, "AsyncSessionLocal", lambda: _FakeSessionCM(session)
        )
        gen = base_module.get_db()
        await gen.__anext__()
        try:
            with pytest.raises(RuntimeError):
                await gen.athrow(_captured(_boom_runtime))
        finally:
            await gen.aclose()
        _assert_site_clean(_logs, "Unexpected session error", logging.ERROR)

    async def test_get_db_context_sqlalchemy_branch(self, monkeypatch, _logs):
        session = _FakeSession()
        monkeypatch.setattr(
            base_module, "AsyncSessionLocal", lambda: _FakeSessionCM(session)
        )
        with pytest.raises(SQLAlchemyError):
            async with base_module.get_db_context():
                _boom_sqlalchemy()
        _assert_site_clean(_logs, "Database context error", logging.ERROR)

    async def test_get_db_context_generic_branch(self, monkeypatch, _logs):
        session = _FakeSession()
        monkeypatch.setattr(
            base_module, "AsyncSessionLocal", lambda: _FakeSessionCM(session)
        )
        with pytest.raises(RuntimeError):
            async with base_module.get_db_context():
                _boom_runtime()
        _assert_site_clean(_logs, "Database context error", logging.ERROR)

    async def test_get_db_with_retry_non_retryable(self, monkeypatch, _logs):
        session = _FakeSession(commit_side_effect=_aboom_runtime)
        monkeypatch.setattr(
            base_module, "AsyncSessionLocal", lambda: _FakeSessionCM(session)
        )
        with pytest.raises(Exception):
            await _drain(
                base_module.get_db_with_retry(max_retries=3, retry_delay=0)
            )
        _assert_site_clean(
            _logs, "Database error (non-retryable)", logging.ERROR
        )

    async def test_init_db_failure(self, monkeypatch, _logs):
        engine = SimpleNamespace(
            dialect=SimpleNamespace(name="sqlite"),
            begin=lambda: _FakeBeginCM(),
        )
        monkeypatch.setattr(base_module, "engine", engine)
        with pytest.raises(Exception):
            await base_module.init_db()
        _assert_site_clean(
            _logs, "Database initialization failed", logging.ERROR
        )

    async def test_close_db_failure(self, monkeypatch, _logs):
        engine = SimpleNamespace(dispose=AsyncMock(side_effect=_aboom_runtime))
        monkeypatch.setattr(base_module, "engine", engine)
        await base_module.close_db()  # swallows, logs
        _assert_site_clean(_logs, "Error closing database", logging.ERROR)


# ══════════════════════════════════════════════════════════════════════
# app.api.deps — 4 sites
# ══════════════════════════════════════════════════════════════════════


class TestDepsSites:
    async def test_seed_revoked_cache_failure(self, _logs):
        def _factory():
            _boom_runtime()

        assert await deps_module.seed_revoked_api_key_cache(_factory) == 0
        _assert_site_clean(
            _logs, "Could not load revoked API keys", logging.WARNING
        )

    async def test_revoke_persistent_db_failure(self, _logs):
        session = SimpleNamespace(
            add=Mock(),
            commit=AsyncMock(side_effect=_aboom_runtime),
            rollback=AsyncMock(),
        )
        try:
            result = await deps_module.revoke_api_key_persistent(
                "fake-key-TEST-ONLY", session=session
            )
        finally:
            deps_module.clear_revoked_api_keys_for_tests()
        assert result["revoked"] is True
        assert result["persisted"] is False
        _assert_site_clean(
            _logs, "Persistent API-key revocation FAILED", logging.WARNING
        )

    async def test_authenticate_checked_is_active_failure(
        self, monkeypatch, _logs
    ):
        payload = TokenPayload(user_id="db-user-1", username="db-user-1")
        monkeypatch.setattr(
            deps_module,
            "authenticate_token_or_key",
            lambda bearer, api_key: payload,
        )
        monkeypatch.setattr(deps_module, "_db_user_is_active", _aboom_runtime)
        result = await deps_module.authenticate_checked(
            HTTPAuthorizationCredentials(
                scheme="Bearer", credentials="fake-jwt-TEST-ONLY"
            ),
            None,
        )
        assert result is None  # fail closed, unchanged
        _assert_site_clean(_logs, "is_active check failed", logging.WARNING)

    async def test_authenticate_websocket_is_active_failure(
        self, monkeypatch, _logs
    ):
        payload = TokenPayload(user_id="db-user-1", username="db-user-1")
        monkeypatch.setattr(
            deps_module,
            "security_manager",
            SimpleNamespace(decode_token=lambda credential: payload),
        )
        monkeypatch.setattr(deps_module, "_db_user_is_active", _aboom_runtime)
        result = await deps_module.authenticate_websocket(
            None, token="fake-jwt-TEST-ONLY"
        )
        assert result is None  # fail closed, unchanged
        _assert_site_clean(
            _logs, "WS is_active check failed", logging.WARNING
        )


# ══════════════════════════════════════════════════════════════════════
# app.core.event_bus — 4 sites (structlog, traceback_text=)
# ══════════════════════════════════════════════════════════════════════


class TestEventBusSites:
    async def test_connect_unexpected_error(self, monkeypatch, _logs):
        bus = EventBus()
        monkeypatch.setattr(
            event_bus_module.redis.Redis,
            "from_url",
            classmethod(lambda cls, *a, **k: _boom_runtime()),
        )
        monkeypatch.setattr(bus, "_enter_memory_mode", AsyncMock())
        await bus.connect()
        bus._enter_memory_mode.assert_awaited_once()
        _assert_site_clean(
            _logs, "Unexpected Redis connection error", logging.ERROR
        )

    async def test_publish_unexpected_error(self, _logs):
        bus = EventBus()
        bus._running = True
        bus._transport = "redis"
        bus._redis = SimpleNamespace(
            xadd=AsyncMock(side_effect=_aboom_runtime)
        )
        result = await bus.publish(
            event_type="phase41.probe", data={}, match_id="phase41"
        )
        assert result is None
        _assert_site_clean(
            _logs, "Unexpected error publishing event", logging.ERROR
        )

    async def test_subscriber_dispatch_error(self, _logs):
        bus = EventBus()

        async def _callback(record):
            db_password = _FRAME_SECRET  # noqa: F841 - frame-local probe
            raise RuntimeError(_FAKE_MSG)

        bus.subscribe(
            subscriber_id="phase41-probe-sub",
            callback=_callback,
            event_types=["phase41.probe"],
        )
        record = EventRecord(
            event=BaseEvent(event_type="phase41.probe", source="test")
        )
        await bus._dispatch_to_subscribers(record)
        _assert_site_clean(
            _logs, "Subscriber phase41-probe-sub error", logging.ERROR
        )

    async def test_event_processing_queue_error(self, monkeypatch, _logs):
        bus = EventBus()
        bus._running = True

        async def _process_boom(record):
            bus._running = False  # let the loop exit after logging
            db_password = _FRAME_SECRET  # noqa: F841 - frame-local probe
            raise RuntimeError(_FAKE_MSG)

        monkeypatch.setattr(bus, "_process_event", _process_boom)
        record = EventRecord(
            event=BaseEvent(event_type="phase41.probe", source="test")
        )
        bus._enqueue_for_processing(3, record)
        await asyncio.wait_for(bus._process_event_queue(), timeout=5)
        _assert_site_clean(_logs, "Event processing error", logging.ERROR)


# ══════════════════════════════════════════════════════════════════════
# app.main lifespan — 1 site (structlog, traceback_text=)
# ══════════════════════════════════════════════════════════════════════


class TestMainLifespanSite:
    async def test_event_bus_start_failure(self, monkeypatch, _logs):
        with _fpdf_stub_if_absent():
            try:
                import app.main as main_module
            except ImportError as exc:
                pytest.skip(f"app.main not importable here: {exc}")

        # Isolate the site: DB gate / seed / first-admin are stubbed,
        # the bus connect fails with the secret-bearing exception,
        # and _running=False keeps every spine service gated off
        # (the real lifespan still runs start-to-shutdown).
        monkeypatch.setattr(
            main_module, "_init_database_or_fail_fast", AsyncMock()
        )
        monkeypatch.setattr(
            main_module,
            "seed_revoked_api_key_cache",
            AsyncMock(return_value=0),
        )
        monkeypatch.setattr(main_module, "_seed_first_admin", AsyncMock())
        monkeypatch.setattr(main_module.event_bus, "connect", _aboom_runtime)
        monkeypatch.setattr(main_module.event_bus, "_running", False)

        cm = main_module.lifespan(main_module.app)
        await asyncio.wait_for(cm.__aenter__(), timeout=60)
        await asyncio.wait_for(cm.__aexit__(None, None, None), timeout=60)

        _assert_site_clean(_logs, "EventBus failed to start", logging.ERROR)
