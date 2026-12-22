"""Phase 41 final polish — QA-note fixes.

Covers:
* credential-key scrub: >32-char underscore (and bare) prefixes no
  longer leak the value; cost stays bounded (mid-token start);
* ``ai/ollama.py`` + ``ai/optional_paid.py``: re-raises chain to a
  SCRUBBED cause, never the raw exception (message, cause and
  formatted traceback all clean; paid-provider key redacted verbatim);
* bare-exception sites scrubbed: script_generator provider-unavailable
  + provider-failed warnings, replay recorder frame-provider warning,
  commentary_feed dual-track render warning + returned reason;
* streaming ``_resolve_audio_inputs``: stdlib logger no longer gets a
  structlog-style ``error=`` kwarg (TypeError inside the except handler
  broke the video-only fallback).

All credential-shaped strings below are synthetic fakes.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
import traceback
import types
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.db.error_scrub import scrub_db_error_text

pytestmark = pytest.mark.unit

_FAKE = "ZZFAKEVALUEZZ"
_FAKE_KEY = "fake-provider-key-1234567890"


# ── scrub: long-prefix credential keys ────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        "a" * 40 + f"_password={_FAKE}",
        "_" * 40 + f"password={_FAKE}",
        "a_" * 25 + f"password={_FAKE}",
        f"VERY_LONG_SERVICE_NAME_FOR_THIS_DEPLOYMENT_PASSWORD={_FAKE}",
        "a" * 40 + f"password={_FAKE}",  # no underscore at all
        "x" * 33 + f"_api_key={_FAKE}",
        "a" * 100 + f"_token={_FAKE}",
        "prefix_" + "b" * 40 + f"_secret: {_FAKE}",
        "a" * 40 + f"_password '{_FAKE}'",  # quoted form, long prefix
        f"db_password '{_FAKE}'",  # quoted form, short prefix
    ],
)
def test_scrub_long_prefix_credential_key_redacts(text):
    out = scrub_db_error_text(text)
    assert _FAKE not in out
    assert "<redacted>" in out


@pytest.mark.parametrize(
    "text",
    [
        "token_count=5",
        # Phase 42 QA: password_hash is credential material and now
        # redacts (see test_phase42_b1_scrub_sweep); password_policy
        # is the non-credential suffix that must stay untouched.
        "password_policy=strict",
        "secretary=alice",
        "connection refused",
    ],
)
def test_scrub_benign_text_preserved(text):
    assert scrub_db_error_text(text) == text


def test_scrub_long_token_with_long_prefix_key_fast_and_redacts():
    # Mid-token starts must not reintroduce quadratic cost: every start
    # position scans at most the 32-char prefix bound.
    text = "a" * 50_000 + " " + "x" * 40 + f"_password={_FAKE} refused"
    start = time.perf_counter()
    out = scrub_db_error_text(text)
    elapsed = time.perf_counter() - start
    assert elapsed < 2.0, f"scrub took {elapsed:.2f}s for 50k token"
    assert _FAKE not in out
    assert "refused" in out


# ── ai providers: scrubbed raise-from cause ───────────────────────────


def _assert_chain_clean(exc: BaseException, *secrets: str) -> None:
    assert exc.__cause__ is not None
    rendered = "".join(
        traceback.format_exception(type(exc), exc, exc.__traceback__)
    )
    for secret in secrets:
        assert secret not in str(exc)
        assert secret not in str(exc.__cause__)
        assert secret not in rendered


def test_ollama_generic_failure_chains_scrubbed_cause(monkeypatch):
    from app.ai import ollama as ollama_mod
    from app.ai.base import ProviderUnavailableError

    def boom(*args, **kwargs):
        raise RuntimeError(
            f"connect postgresql://dbuser:{_FAKE}@db.internal failed "
            f"password={_FAKE}"
        )

    monkeypatch.setattr(ollama_mod.urllib.request, "urlopen", boom)
    provider = ollama_mod.OllamaProvider(
        host=f"http://operator:{_FAKE}@localhost:11434"
    )
    with pytest.raises(ProviderUnavailableError) as caught:
        provider.generate("hello")
    _assert_chain_clean(caught.value, _FAKE)
    assert "not reachable" in str(caught.value)


def test_ollama_http_error_chains_scrubbed_cause(monkeypatch):
    from app.ai import ollama as ollama_mod
    from app.ai.base import ProviderUnavailableError

    def boom(*args, **kwargs):
        raise urllib.error.HTTPError(
            "http://localhost:11434/api/generate",
            404,
            f"model missing password={_FAKE}",
            hdrs=None,
            fp=None,
        )

    monkeypatch.setattr(ollama_mod.urllib.request, "urlopen", boom)
    provider = ollama_mod.OllamaProvider()
    with pytest.raises(ProviderUnavailableError) as caught:
        provider.generate("hello")
    _assert_chain_clean(caught.value, _FAKE)
    assert "HTTP 404" in str(caught.value)


def test_openai_failure_chains_scrubbed_cause_with_verbatim_key(
    monkeypatch,
):
    from app.ai.base import ProviderUnavailableError
    from app.ai.optional_paid import OpenAIProvider

    monkeypatch.setenv("ENABLE_PAID_LLM", "true")

    def create(**kwargs):
        raise RuntimeError(f"auth rejected for {_FAKE_KEY} password={_FAKE}")

    fake_openai = types.ModuleType("openai")
    fake_openai.OpenAI = lambda api_key=None: SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=create)
        )
    )
    monkeypatch.setitem(sys.modules, "openai", fake_openai)

    provider = OpenAIProvider(api_key=_FAKE_KEY)
    with pytest.raises(ProviderUnavailableError) as caught:
        provider.generate("hello")
    _assert_chain_clean(caught.value, _FAKE, _FAKE_KEY)
    assert "OpenAI request failed" in str(caught.value)


def test_gemini_failure_chains_scrubbed_cause_with_verbatim_key(
    monkeypatch,
):
    from app.ai.base import ProviderUnavailableError
    from app.ai.optional_paid import GeminiProvider

    monkeypatch.setenv("ENABLE_PAID_LLM", "true")

    fake_genai = types.ModuleType("google.generativeai")

    def configure(api_key=None):
        raise RuntimeError(f"auth rejected for {_FAKE_KEY} password={_FAKE}")

    fake_genai.configure = configure
    fake_google = types.ModuleType("google")
    fake_google.generativeai = fake_genai
    monkeypatch.setitem(sys.modules, "google", fake_google)
    monkeypatch.setitem(sys.modules, "google.generativeai", fake_genai)

    provider = GeminiProvider(api_key=_FAKE_KEY)
    with pytest.raises(ProviderUnavailableError) as caught:
        provider.generate("hello")
    _assert_chain_clean(caught.value, _FAKE, _FAKE_KEY)
    assert "Gemini request failed" in str(caught.value)


def test_ai_providers_have_no_raw_raise_from():
    # Pins the ImportError sites too (not exercised above): no raw
    # ``from e`` chain remains in either provider module.
    app_dir = Path(__file__).resolve().parents[2] / "app"
    for rel in ("ai/ollama.py", "ai/optional_paid.py"):
        text = (app_dir / rel).read_text(encoding="utf-8")
        assert "from e\n" not in text, rel
        assert "scrubbed_exception(e" in text, rel


# ── bare-exception sites ──────────────────────────────────────────────


def _make_script_generator():
    from app.agents.base_agent import AgentConfig
    from app.agents.commentary_agents.script_generator import (
        ScriptGenerator,
    )
    from app.core.event_bus import EventBus

    return ScriptGenerator(
        AgentConfig(agent_id="phase41-polish"), EventBus()
    )


def test_script_generator_provider_unavailable_log_scrubs(monkeypatch):
    from structlog.testing import capture_logs

    import app.ai as ai_pkg

    def boom():
        raise RuntimeError(f"provider config password={_FAKE}")

    monkeypatch.setattr(ai_pkg, "get_llm_provider", boom)
    try:
        import backend.app.ai as backend_ai_pkg
    except ImportError:
        backend_ai_pkg = None
    if backend_ai_pkg is not None:
        monkeypatch.setattr(backend_ai_pkg, "get_llm_provider", boom)

    with capture_logs() as logs:
        gen = _make_script_generator()
        assert gen._get_llm_provider() is None
    assert _FAKE not in repr(logs)
    assert any(
        "AI provider layer unavailable" in str(entry.get("event", ""))
        for entry in logs
    )


async def test_script_generator_provider_failed_log_scrubs():
    from structlog.testing import capture_logs

    from app.agents.commentary_agents.script_generator import (
        CommentaryStyle,
        CommentaryTone,
    )

    class RaisingProvider:
        name = "raising-fake"

        def generate(self, prompt, **kwargs):
            raise RuntimeError(f"request failed password={_FAKE}")

        def last_source(self):
            return "raising-fake"

    with capture_logs() as logs:
        gen = _make_script_generator()
        gen._llm_provider = RaisingProvider()
        text = await gen._call_llm(
            "SCOUT takes the fight",
            CommentaryStyle.HYPE,
            CommentaryTone.CASUAL,
        )
    assert text  # honest template fallback still produced a line
    assert _FAKE not in repr(logs)
    assert any(
        "LLM provider failed" in str(entry.get("event", ""))
        for entry in logs
    )


async def test_recorder_frame_provider_log_scrubs(tmp_path):
    from structlog.testing import capture_logs

    from app.services.replay.recorder import ISORecorder

    def bad_provider(feed_id):
        raise RuntimeError(f"feed connect password={_FAKE}")

    recorder = ISORecorder(
        recordings_dir=tmp_path, fps=1000, frame_provider=bad_provider
    )
    recorder.register_feed("slot-1")
    recorder._running = True
    with capture_logs() as logs:
        task = asyncio.create_task(recorder.run())
        await asyncio.sleep(0.05)
        recorder._running = False
        await asyncio.wait_for(task, timeout=5)
    assert _FAKE not in repr(logs)
    assert any(
        entry.get("event") == "iso_frame_provider_failed"
        for entry in logs
    )


async def test_commentary_feed_dual_track_reason_and_log_scrub(
    tmp_path, monkeypatch
):
    from structlog.testing import capture_logs

    import app.agents.commentary_agents.language_manager as lm_mod
    from app.audio.commentary_feed import CommentaryAudioFeed

    class RaisingManager:
        def __init__(self, *args, **kwargs):
            pass

        def translate(self, *args, **kwargs):
            raise RuntimeError(f"translate auth password={_FAKE}")

    monkeypatch.setattr(lm_mod, "LanguageManager", RaisingManager)

    with capture_logs() as logs:
        feed = CommentaryAudioFeed(audio_dir=tmp_path)
        result = await feed._render_dual_track(
            "kya khel hai", "hi", tmp_path / "primary.wav", None, 1
        )
    assert result["rendered"] is False
    assert _FAKE not in result["reason"]
    assert _FAKE not in repr(logs)


# ── streaming stdlib-logger kwarg bug ─────────────────────────────────


def test_streaming_audio_resolution_failure_falls_back_video_only(
    monkeypatch, caplog
):
    import app.audio.mixer as mixer_mod
    from app.streaming.service import StreamService

    def boom():
        raise RuntimeError(f"mixer config password={_FAKE}")

    monkeypatch.setattr(mixer_mod, "get_audio_mixer", boom)

    with caplog.at_level(logging.WARNING, logger="aegis.streaming"):
        inputs, volume = StreamService._resolve_audio_inputs()

    # Pre-fix this raised TypeError (stdlib logger got error= kwarg)
    # inside the except handler instead of returning the fallback.
    assert inputs == []
    assert volume == 1.0
    assert "streaming video-only" in caplog.text
    assert _FAKE not in caplog.text
