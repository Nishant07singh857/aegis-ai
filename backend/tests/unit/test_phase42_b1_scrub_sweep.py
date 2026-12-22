"""Phase 42 Worker B1: remaining unscrubbed log sites + scrubber tail leak.

Covers:
* the double-quoted (and single-quoted) space-credential tail leak in
  ``scrub_db_error_text``: ``password="alpha beta"`` used to redact
  only up to the first space and leak the tail;
* an AST guard over every file this batch owned (main.py's 20 bare
  sites + 1 ``error=str(e)``, and all raw ``error=str(exc)`` local
  sites outside the Phase 41 swept set): no bare ``{e}``/``{exc}``/
  ``{err}`` f-string interpolation and no ``str(e)``/``str(exc)``/
  ``str(err)`` remains, except one individually justified internal
  comparison that is never emitted (see _ALLOWED);
* behavioural proof for representative changed sites (main highlights
  handler, audio mixer state load, profanity filter) that a fake
  credential in the exception reaches neither the log nor the payload.

All credential-shaped strings below are synthetic fakes.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from app.db.error_scrub import is_credential_key, scrub_db_error_text

pytestmark = pytest.mark.unit

_FAKE_A = "ZZFAKEALPHAZZ"
_FAKE_B = "ZZFAKEBETAZZ"
_FAKE_C = "ZZFAKEGAMMAZZ"


# ── scrubber: quoted space-credential tail ───────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        f'password="{_FAKE_A} {_FAKE_B} {_FAKE_C}" next',
        f"password='{_FAKE_A} {_FAKE_B}' next",
        f'password: "{_FAKE_A} {_FAKE_B}" next',
        f'api_key="{_FAKE_A} {_FAKE_B}" done',
        f'token="{_FAKE_A} {_FAKE_B}"',
        f'DATABASE_URL="postgresql://u:{_FAKE_A}@h/db {_FAKE_B}" next',
        f'"password": "{_FAKE_A} {_FAKE_B}" next',  # JSON/dict rendering
        f"'password': '{_FAKE_A} {_FAKE_B}' next",
        f'api_key "{_FAKE_A} {_FAKE_B}" next',  # space-separated form
        f'token "{_FAKE_A} {_FAKE_B}" next',
        f'secret="{_FAKE_A} {_FAKE_B}',  # unterminated: fail closed
        f"secret='{_FAKE_A} {_FAKE_B}",
        f'password="{_FAKE_A} \\"{_FAKE_B} {_FAKE_C}\\" tail" next',
        f'db_password = "{_FAKE_A} {_FAKE_B}" , retrying',
    ],
)
def test_scrub_quoted_space_credential_tail_redacted(text):
    out = scrub_db_error_text(text)
    assert _FAKE_A not in out
    assert _FAKE_B not in out
    assert _FAKE_C not in out
    assert "<redacted>" in out


@pytest.mark.parametrize(
    "text,kept",
    [
        (f'password="{_FAKE_A} {_FAKE_B}" connection refused', "connection refused"),
        (f'password="{_FAKE_A}" other=1', "other=1"),
        ('password authentication failed for user "fakeuser"',
         'password authentication failed for user "fakeuser"'),
        ("token_count=5", "token_count=5"),
        ("password_policy=strict", "password_policy=strict"),
        ("sort_key=name", "sort_key=name"),
        ("connection refused", "connection refused"),
    ],
)
def test_scrub_quoted_value_preserves_surrounding_text(text, kept):
    out = scrub_db_error_text(text)
    assert _FAKE_A not in out
    assert _FAKE_B not in out
    assert kept in out


def test_scrub_quoted_tail_idempotent():
    text = f'password="{_FAKE_A} {_FAKE_B}" next'
    once = scrub_db_error_text(text)
    assert scrub_db_error_text(once) == once


@pytest.mark.parametrize(
    "text",
    [
        f"secret_key={_FAKE_A} next",
        f"private_key={_FAKE_A}",
        f"password_hash={_FAKE_A}",
        f'SECRET_KEY="{_FAKE_A} {_FAKE_B}" next',
        f"db_secret_key={_FAKE_A}",
        f"private-key: {_FAKE_A}",
        f"fernet_key={_FAKE_A}",
        f"signing_key={_FAKE_A}",
        f"token_hash={_FAKE_A}",
        f"'secret_key': '{_FAKE_A} {_FAKE_B}'",
    ],
)
def test_scrub_compound_credential_key_shapes_redacted(text):
    # Phase 42 QA: keyword-as-stem compounds leaked whole because the
    # separator had to follow the keyword immediately.
    out = scrub_db_error_text(text)
    assert _FAKE_A not in out
    assert _FAKE_B not in out
    assert "<redacted>" in out


@pytest.mark.parametrize(
    "key",
    ["secret_key", "private_key", "password_hash", "DB_SECRET_KEY",
     "fernet_key", "my_password", "client_secret"],
)
def test_is_credential_key_compound_shapes(key):
    assert is_credential_key(key) is True


@pytest.mark.parametrize(
    "key",
    ["token_count", "password_policy", "secretary", "sort_key",
     "primary_key", "monkey", "tokenize", "password2_count",
     "token2_count"],
)
def test_is_credential_key_false_positives_stay_untouched(key):
    assert is_credential_key(key) is False
    assert scrub_db_error_text(f"{key}=keepme") == f"{key}=keepme"


# ── scrubber: digit-suffix credential keys (Phase 42 re-QA) ──────────


@pytest.mark.parametrize(
    "text",
    [
        f'password2="{_FAKE_A} {_FAKE_B}" next',
        f'password1="{_FAKE_A} {_FAKE_B}"',
        f'token2="{_FAKE_A} {_FAKE_B}"',
        f'api_key2="{_FAKE_A} {_FAKE_B}"',
        f'passwd2="{_FAKE_A} {_FAKE_B}"',
        f'secret2="{_FAKE_A} {_FAKE_B}"',
        f"password2={_FAKE_A} next",  # bare value
        f"password_2={_FAKE_A} next",  # underscore-digit variant
        f"db_password2={_FAKE_A}",
        f"secret_key2={_FAKE_A}",
        f"password_hash2={_FAKE_A}",
        f"'password2': '{_FAKE_A} {_FAKE_B}' next",  # dict rendering
        f'password2 "{_FAKE_A} {_FAKE_B}" next',  # space-separated
        f'DATABASE_URL2="postgresql://u:{_FAKE_A}@h/db {_FAKE_B}" next',
    ],
)
def test_scrub_digit_suffix_credential_key_redacted(text):
    # Phase 42 re-QA: password2="gamma delta" leaked whole (tail
    # included) because is_credential_key("password2") was False and
    # the KV pattern required the separator right after the keyword.
    out = scrub_db_error_text(text)
    assert _FAKE_A not in out
    assert _FAKE_B not in out
    assert "<redacted>" in out
    assert scrub_db_error_text(out) == out  # idempotent


@pytest.mark.parametrize(
    "key",
    ["password2", "password1", "token2", "api_key2", "passwd2",
     "secret2", "db_password2", "secret_key2", "password_hash2",
     "password_2"],
)
def test_is_credential_key_digit_suffix_shapes(key):
    assert is_credential_key(key) is True


# ── structured params: *_URL keys (Phase 42 re-QA) ───────────────────


@pytest.mark.parametrize(
    "key",
    ["DATABASE_URL2", "DATABASE_URL", "REDIS_URL3", "DATABASE_URL_2",
     # Scope decision (see _URL_KEY in error_scrub): the structured
     # channel matches the text assignment pattern exactly, NOT a
     # DATABASE/REDIS service-name allowlist, so base_url redacts
     # wholesale here just as "base_url=..." already did in text.
     "base_url"],
)
def test_scrub_params_url_key_value_redacted_wholesale(key):
    # Phase 42 re-QA: is_credential_key("DATABASE_URL2") was False,
    # so _scrub_params_value returned {"DATABASE_URL2": value}
    # verbatim while the text scrub redacted *_URL assignments
    # whole. The value must go wholesale ("<redacted>", not just
    # its userinfo), with benign sibling params untouched.
    from app.db.base import _scrub_params_value

    out = _scrub_params_value(
        {key: f"postgresql://u:{_FAKE_A}@h/db", "user": "keepme",
         "count": 5}
    )
    assert out == {key: "<redacted>", "user": "keepme", "count": 5}
    assert is_credential_key(key) is True


def test_scrub_params_benign_keys_untouched():
    from app.db.base import _scrub_params_value

    params = {"user": "keepme", "count": 5,
              "url": "https://example.invalid/x",
              "DATABASE_URL_PATH": "keepme"}
    assert _scrub_params_value(params) == params


@pytest.mark.parametrize(
    "key",
    # Outside the *_URL family in BOTH channels (exact-scope parity
    # with _URL_ASSIGNMENT_RE): no prefix char, hyphenated, or a
    # suffix after URL / its digit suffix.
    ["url", "URL", "url2", "urls", "database-url",
     "DATABASE_URL_PATH", "DATABASE_URL2_count"],
)
def test_is_credential_key_url_family_false_positives(key):
    assert is_credential_key(key) is False
    assert scrub_db_error_text(f"{key}=keepme") == f"{key}=keepme"


# ── scrubber: container-wrapped quoted values (Phase 42 re-QA) ───────


@pytest.mark.parametrize(
    "text",
    [
        f"params={{'password': ('{_FAKE_A} {_FAKE_B}',)}} next",
        f"params={{'password': ['{_FAKE_A} {_FAKE_B}']}} next",
        f'password=("{_FAKE_A} {_FAKE_B}") next',
        f"password=['{_FAKE_A} {_FAKE_B}'] next",
        f'password={{"{_FAKE_A} {_FAKE_B}"}} next',
        f"password=[('{_FAKE_A} {_FAKE_B}'), ('{_FAKE_C} {_FAKE_B}')] next",
        f"password=['{_FAKE_A} {_FAKE_B}', '{_FAKE_C}'] next",
        f"password2=['{_FAKE_A} {_FAKE_B}'] next",  # digit + container
    ],
)
def test_scrub_container_wrapped_quoted_value_redacted(text):
    # Phase 42 re-QA: the container opener matched as a bare token
    # and the quoted tail leaked whole.
    out = scrub_db_error_text(text)
    assert _FAKE_A not in out
    assert _FAKE_B not in out
    assert _FAKE_C not in out
    assert "<redacted>" in out
    assert "next" in out  # surrounding text survives the closer
    assert scrub_db_error_text(out) == out  # idempotent


@pytest.mark.parametrize(
    "text,kept",
    [
        (f"params={{'password': ['{_FAKE_A} {_FAKE_B}'], 'user': 'keepme'}}",
         "keepme"),
        (f"params={{'password': ('{_FAKE_A} {_FAKE_B}',), 'user': 'keepme'}}",
         "keepme"),
        (f'password=("{_FAKE_A} {_FAKE_B}") connection refused',
         "connection refused"),
    ],
)
def test_scrub_container_value_preserves_following_params(text, kept):
    out = scrub_db_error_text(text)
    assert _FAKE_A not in out
    assert _FAKE_B not in out
    assert kept in out


def test_scrub_long_container_value_fast_and_redacts():
    import time

    text = "password=['" + "x " * 25_000 + f"{_FAKE_B}'] refused"
    start = time.perf_counter()
    out = scrub_db_error_text(text)
    elapsed = time.perf_counter() - start
    assert elapsed < 2.0, f"scrub took {elapsed:.2f}s for long container"
    assert _FAKE_B not in out
    assert "refused" in out


def test_scrub_long_quoted_value_fast_and_redacts():
    import time

    text = 'password="' + "x " * 25_000 + f'{_FAKE_B}" refused'
    start = time.perf_counter()
    out = scrub_db_error_text(text)
    elapsed = time.perf_counter() - start
    assert elapsed < 2.0, f"scrub took {elapsed:.2f}s for long quoted value"
    assert _FAKE_B not in out
    assert "refused" in out


# ── AST guard over the files owned by this batch ─────────────────────

_OWNED_FILES = [
    "main.py",
    "agents/narrative_agents/storyteller.py",
    "audio/commentary_feed.py",
    "audio/commentary_modes.py",
    "audio/mixer.py",
    "audio/profanity.py",
    # Phase 42 re-QA: the auth worker's scrubbed site
    # (core/security.py:218) joins the guard so it cannot regress.
    "core/security.py",
    "ml/fallback_chain.py",
    "ml/fight_detection/export.py",
    "ml/registry.py",
    "ml/vision_wiring.py",
    "services/observer_pilot/config.py",
    "services/replay/recorder.py",
    "services/replay/renderer.py",
    "services/replay/service.py",
    "services/vision_intelligence/derivations.py",
    "training/batch_collector.py",
    "vision/band_change.py",
    "vision/capture/pipeline.py",
    "vision/capture/scrcpy_capture.py",
    "vision/detectors/icon_matcher.py",
    "vision/detectors/killfeed.py",
    "vision/detectors/pov_reader.py",
    "vision/models/trained_registration.py",
]

_EXC_NAMES = {"e", "exc", "err"}

# Individually justified remainder: recorder.py compares the exception
# text against "no space" to detect ENOSPC. The string is consumed by
# the comparison only — never logged, returned, or raised — so there
# is no emission channel to scrub.
_ALLOWED = {("services/replay/recorder.py", "no space")}


def test_owned_files_have_no_bare_exception_sites_ast():
    app_dir = Path(__file__).resolve().parents[2] / "app"
    offenders = []
    for rel in _OWNED_FILES:
        source = (app_dir / rel).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel)
        for node in ast.walk(tree):
            # Bare {e} / {exc} / {err} inside an f-string.
            if isinstance(node, ast.FormattedValue) and isinstance(
                node.value, ast.Name
            ) and node.value.id in _EXC_NAMES:
                offenders.append(f"{rel}:{node.lineno} bare {{{node.value.id}}}")
            # str(e) / str(exc) / str(err) anywhere (log kwarg, payload,
            # assignment) — scrub_db_error_text(x) is the replacement.
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "str"
                and len(node.args) == 1
                and isinstance(node.args[0], ast.Name)
                and node.args[0].id in _EXC_NAMES
            ):
                segment = ast.get_source_segment(source, node) or ""
                line = source.splitlines()[node.lineno - 1]
                if any(
                    rel == allowed_rel and marker in line
                    for allowed_rel, marker in _ALLOWED
                ):
                    continue
                offenders.append(f"{rel}:{node.lineno} {segment}")
    assert not offenders, "bare exception sites regressed:\n" + "\n".join(offenders)


def test_owned_files_import_every_scrub_helper_they_call():
    # Phase 42 QA: renderer.py called scrub_db_error_text with NO
    # import (NameError on the corrupt-registry path). Every owned
    # file that calls a scrub helper must import that exact name.
    app_dir = Path(__file__).resolve().parents[2] / "app"
    helpers = {"scrub_db_error_text", "scrubbed_exception"}
    offenders = []
    for rel in _OWNED_FILES:
        source = (app_dir / rel).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel)
        imported = set()
        called = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    imported.add(alias.asname or alias.name)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in helpers:
                    called.add(node.func.id)
        for name in sorted(called - imported):
            offenders.append(f"{rel}: calls {name} without importing it")
    assert not offenders, "\n".join(offenders)


# ── behavioural proof on representative changed sites ────────────────


def test_profanity_filter_failure_log_scrubs(monkeypatch):
    from structlog.testing import capture_logs

    import app.audio.profanity as profanity_mod

    class BoomPattern:
        def sub(self, *args, **kwargs):
            raise RuntimeError(f'filter config password="{_FAKE_A} {_FAKE_B}"')

    monkeypatch.setattr(profanity_mod, "_PATTERN", BoomPattern())
    with capture_logs() as logs:
        result = profanity_mod.filter_profanity("clean text")
    assert result.text == "clean text"  # honest pass-through unchanged
    assert _FAKE_A not in repr(logs)
    assert _FAKE_B not in repr(logs)


def test_mixer_state_load_failure_log_scrubs(tmp_path, monkeypatch):
    from structlog.testing import capture_logs

    import app.audio.mixer as mixer_mod

    mixer = mixer_mod.AudioMixer(audio_dir=tmp_path)
    mixer._state_file.write_text("{}", encoding="utf-8")

    def boom(*args, **kwargs):
        raise RuntimeError(f'state password="{_FAKE_A} {_FAKE_B}"')

    monkeypatch.setattr(mixer_mod.json, "loads", boom)
    with capture_logs() as logs:
        mixer._load()
    assert _FAKE_A not in repr(logs)
    assert _FAKE_B not in repr(logs)
    assert any(
        "mixer state unreadable" in str(entry.get("event", "")) for entry in logs
    )


async def test_main_highlights_failure_scrubs_log_and_payload(monkeypatch):
    from structlog.testing import capture_logs

    # Same fpdf-stub import route as test_main_reliability.py.
    from test_phase33_db_boot_fail_fast import _fpdf_stub_if_absent

    with _fpdf_stub_if_absent():
        try:
            import app.main as main_module
        except ImportError as exc:  # missing optional dependency only
            pytest.skip(f"app.main not importable here: {exc}")

    def boom():
        raise RuntimeError(f'highlights password="{_FAKE_A} {_FAKE_B}"')

    monkeypatch.setattr(main_module.replay_service, "get_highlights", boom)
    with capture_logs() as logs:
        response = await main_module.get_highlights()
    assert response.status_code == 503
    body = json.loads(response.body)
    assert _FAKE_A not in json.dumps(body)
    assert _FAKE_B not in json.dumps(body)
    assert "Highlights unavailable" in body["detail"]
    assert _FAKE_A not in repr(logs)
    assert _FAKE_B not in repr(logs)


def test_renderer_corrupt_registry_falls_back_and_scrubs(tmp_path, monkeypatch):
    # Phase 42 QA regression: corrupt render_status.json must fall
    # back to an empty registry (this path NameError'd on the missing
    # scrub import), and a credential-shaped load failure must not
    # reach the log.
    from structlog.testing import capture_logs

    import app.services.replay.renderer as renderer_mod
    from app.services.replay.renderer import HighlightRenderer

    highlights = tmp_path / "highlights"
    highlights.mkdir()
    (highlights / "render_status.json").write_text(
        "{corrupt secret_key=" + _FAKE_A, encoding="utf-8"
    )
    with capture_logs() as logs:
        renderer = HighlightRenderer(
            highlights_dir=highlights, recordings_dir=tmp_path / "rec"
        )
    assert renderer._records == {}
    assert _FAKE_A not in repr(logs)
    assert any(
        "render registry unreadable" in str(entry.get("event", ""))
        for entry in logs
    )

    def boom(*args, **kwargs):
        raise ValueError(f'registry secret_key="{_FAKE_A} {_FAKE_B}"')

    monkeypatch.setattr(renderer_mod.json, "loads", boom)
    with capture_logs() as logs:
        renderer._load()
    assert renderer._records == {}
    assert _FAKE_A not in repr(logs)
    assert _FAKE_B not in repr(logs)
