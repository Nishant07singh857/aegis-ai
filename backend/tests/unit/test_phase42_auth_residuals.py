"""Phase 42 — auth LOW residuals from Phase 41 ledger section 6.

(a) Collision-suffix username lockout bypass: when the derived seeded
    username collided at seed time, the seeded admin row is
    ``<derived>-N`` (N >= 2). Phase 41 gated only ``<derived>``, so
    ``<derived>-2`` bypassed the operator lockout AND the
    OPERATOR_LOGIN_DISABLED kill-switch at login, its failures never
    counted toward the operator counter, and a legacy username-only
    JWT for it survived the kill-switch.

    Fix shape (documented tradeoff): the sync login gate cannot know
    which suffix the seed loop took without a DB lookup, so the whole
    canonical ``<derived>-N`` family (N >= 2, no leading zeros — the
    exact shapes the seed loop can mint) is treated as operator
    identity: a reserved namespace. A legitimately-existing unrelated
    ``<derived>-2`` user is therefore gated exactly like a legit
    ``<derived>`` user already was in Phase 41 (blocked only while
    the operator is locked / kill-switched; its failures count toward
    the operator counter). ``<derived>-1`` / ``<derived>-02`` can
    never be minted by the seed loop and stay ordinary users.

(b) ADMIN_EMAIL changed after seeding was not re-validated: the seed
    path returns early when any admin exists, so changing ADMIN_EMAIL
    silently orphaned the seeded superuser row — reachable with its
    seed-time password, outside the operator identity set, its JWTs
    surviving the kill-switch. The seeded admin is the only
    ``is_superuser=True`` DB row the app creates (user creation always
    sets False), so checked token paths re-validate that row's email
    against the configured ADMIN_EMAIL and fail closed + log loudly
    on mismatch. API-created admins (is_superuser=False) are
    unaffected. ``validate_seeded_admin_email()`` is the startup/seed
    path validator for the lifespan to call after seeding.

(c) The one bare ``{e}`` log site in core/security.py (invalid-token
    warning) is scrubbed with the Phase 41 pattern.

QA round (Batch B) notes F1/F2:
(d) F1 counter-reset vector: a legit distinct ``<derived>-2`` account's
    successful login reset the operator failure counter because the
    reset keyed on identity shape. Only the actual seeded row
    (``is_superuser=True`` AND email matching ADMIN_EMAIL, the
    ``validate_seeded_admin_email`` predicate) may reset it; the
    distinct account still logs in (200).
(e) F2 legacy-token cheap exit: a no-email-claim token whose username
    was a merely LEARNED identity skipped the seeded-row mismatch
    check, so an orphaned seeded admin's legacy token survived. The
    cheap exit now covers configured identities only; learned-only
    legacy tokens go through the DB row check.

Fake credentials only; no DB, no network.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import jwt as pyjwt
import pytest
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import SecretStr

from app.api import deps, ws_sessions
from app.config import settings
from app.core import security as security_module
from app.core.security import security_manager
from test_phase33_db_boot_fail_fast import _fpdf_stub_if_absent


def _load_main():
    with _fpdf_stub_if_absent():
        try:
            import app.main as main_module
        except ImportError as exc:  # pragma: no cover - env dependent
            pytest.skip(f"app.main not importable here: {exc}")
        return main_module


main_module = _load_main()

OPERATOR_USER = "phase42-operator"
OPERATOR_PASS = "phase42-fake-operator-pass"
OPERATOR_EMAIL = "Phase42.Boss@Example.Invalid"
OPERATOR_EMAIL_NORMALIZED = "phase42.boss@example.invalid"
SEEDED_USERNAME = "phase42boss"
COLLISION_USERNAME = "phase42boss-2"

# (b) scenario: seeded under the OLD email, ADMIN_EMAIL since changed.
OLD_EMAIL = "oldboss@example.invalid"
OLD_USERNAME = "oldboss"
NEW_EMAIL = "newboss@example.invalid"


@pytest.fixture(autouse=True)
def _clean_auth_state(monkeypatch):
    deps.reset_operator_lockout_for_tests()
    deps.clear_revoked_api_keys_for_tests()
    clear_learned = getattr(
        deps, "clear_learned_operator_identities_for_tests", None
    )
    if clear_learned is not None:
        clear_learned()
    ws_sessions.reset_for_tests()
    monkeypatch.setattr(settings, "ADMIN_USERNAME", OPERATOR_USER)
    monkeypatch.setattr(settings, "ADMIN_PASSWORD", SecretStr(OPERATOR_PASS))
    monkeypatch.setattr(settings, "ADMIN_EMAIL", OPERATOR_EMAIL)
    monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", False)
    monkeypatch.setattr(settings, "ADMIN_API_KEYS", [])
    yield
    deps.reset_operator_lockout_for_tests()
    deps.clear_revoked_api_keys_for_tests()
    if clear_learned is not None:
        clear_learned()
    ws_sessions.reset_for_tests()


def _install_fake_db(
    monkeypatch, *, username, password=OPERATOR_PASS, role="admin", email=None,
    is_superuser=None,
):
    """Fake DB fallback mimicking strip().lower() email-OR-username match."""
    calls = []

    async def fake_deactivated(_username):
        return False

    async def fake_authenticate(username_in, password_in):
        calls.append((username_in, password_in))
        ident = (username_in or "").strip().lower()
        if (
            ident
            and ident in {username.strip().lower(), (email or "").strip().lower()}
            and password_in == password
        ):
            return SimpleNamespace(
                id="db-user-1", username=username, email=email, role=role,
                is_superuser=(
                    role == "admin" if is_superuser is None else is_superuser
                ),
                team_id=None, tournament_id=None,
            )
        return None

    monkeypatch.setattr(main_module, "_is_deactivated_db_user", fake_deactivated)
    monkeypatch.setattr(main_module, "_authenticate_db_user", fake_authenticate)
    return calls


def _lock_operator():
    for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD):
        deps.verify_admin_login(OPERATOR_USER, "wrong")
    assert deps.operator_lockout_remaining() > 0


# ── (a) collision-suffix family ──────────────────────────────────────


@pytest.mark.unit
class TestCollisionSuffixIdentity:
    @pytest.mark.parametrize(
        "variant",
        [
            COLLISION_USERNAME,
            "phase42boss-3",
            "phase42boss-10",
            COLLISION_USERNAME.upper(),
            f"  {COLLISION_USERNAME}  ",
        ],
    )
    def test_collision_suffix_is_operator_identity(self, variant):
        assert deps.is_operator_identity(variant) is True, variant

    @pytest.mark.parametrize(
        "other",
        [
            "phase42boss-1",    # seed loop starts at 2: never minted
            "phase42boss-02",   # seed loop never zero-pads
            "phase42boss-0",
            "phase42boss-",
            "phase42boss-2x",
            "phase42boss-x2",
            "otherboss-2",
            "phase42boss2",
            "phase42boss-\u00b2",  # unicode digit: never minted, no crash
        ],
    )
    def test_non_seedable_suffixes_are_ordinary_identities(self, other):
        assert deps.is_operator_identity(other) is False, other

    def test_family_requires_configured_admin_email(self, monkeypatch):
        monkeypatch.setattr(settings, "ADMIN_EMAIL", None)
        assert deps.is_operator_identity(COLLISION_USERNAME) is False

    def test_collision_suffix_failures_count_toward_operator_lockout(self):
        for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD):
            assert deps.verify_admin_login(COLLISION_USERNAME, "wrong") is False
        assert deps.operator_lockout_remaining() > 0
        # Correct operator password now rejected under every alias.
        assert deps.verify_admin_login(OPERATOR_USER, OPERATOR_PASS) is False

    async def test_locked_collision_suffix_cannot_bypass_via_db(self, monkeypatch):
        calls = _install_fake_db(
            monkeypatch, username=COLLISION_USERNAME,
            email=OPERATOR_EMAIL_NORMALIZED,
        )
        _lock_operator()
        form = SimpleNamespace(username=COLLISION_USERNAME, password=OPERATOR_PASS)
        resp = await main_module.login(form)
        assert resp.status_code == 429
        assert calls == []  # blocked before the DB fallback

    async def test_kill_switch_blocks_collision_suffix(self, monkeypatch):
        calls = _install_fake_db(
            monkeypatch, username=COLLISION_USERNAME,
            email=OPERATOR_EMAIL_NORMALIZED,
        )
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        form = SimpleNamespace(
            username=f" {COLLISION_USERNAME.upper()} ", password=OPERATOR_PASS
        )
        resp = await main_module.login(form)
        assert resp.status_code == 401
        assert json.loads(resp.body) == {"error": "Invalid credentials."}
        assert calls == []

    async def test_collision_suffix_login_unaffected_when_not_locked(
        self, monkeypatch
    ):
        # Legit seeded admin under its collision name still logs in
        # normally when neither lockout nor kill-switch applies.
        calls = _install_fake_db(
            monkeypatch, username=COLLISION_USERNAME,
            email=OPERATOR_EMAIL_NORMALIZED,
        )
        form = SimpleNamespace(username=COLLISION_USERNAME, password=OPERATOR_PASS)
        resp = await main_module.login(form)
        assert resp.status_code == 200
        assert json.loads(resp.body)["access_token"]
        assert len(calls) == 1

    async def test_suffix_one_user_unaffected_by_operator_lockout(
        self, monkeypatch
    ):
        # <derived>-1 can never be the seeded row: a legit user with
        # that name keeps logging in while the operator is locked.
        calls = _install_fake_db(
            monkeypatch, username="phase42boss-1",
            password="fake-db-pass", role="viewer",
            email="phase42boss-1@example.invalid",
        )
        _lock_operator()
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        form = SimpleNamespace(username="phase42boss-1", password="fake-db-pass")
        resp = await main_module.login(form)
        assert resp.status_code == 200
        assert len(calls) == 1

    async def test_legacy_collision_jwt_revoked_under_kill_switch(
        self, monkeypatch
    ):
        # Legacy token: username claim only, no email claim to save it.
        async def fake_is_active(_user_id):
            return True

        monkeypatch.setattr(deps, "_db_user_is_active", fake_is_active)
        token = security_manager.create_access_token(
            user_id="db-admin-1", username=COLLISION_USERNAME,
            is_superuser=True, scopes=["admin"], role="admin", email=None,
        )
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        assert await deps.authenticate_checked(bearer, None) is not None
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        assert await deps.authenticate_checked(bearer, None) is None
        assert await deps.authenticate_websocket(None, token=token) is None


# ── (b) ADMIN_EMAIL changed after seeding ────────────────────────────


def _orphan_token():
    return security_manager.create_access_token(
        user_id="db-admin-1", username=OLD_USERNAME,
        is_superuser=True, scopes=["admin"], role="admin", email=OLD_EMAIL,
    )


def _install_superuser_row(monkeypatch, row):
    """Patch the DB seam: row is (username, email) for a superuser row,
    or None when the token's user is not a DB superuser."""
    queries = []

    async def fake_is_active(_user_id):
        return True

    async def fake_superuser_row(user_id):
        queries.append(user_id)
        return row

    monkeypatch.setattr(deps, "_db_user_is_active", fake_is_active)
    monkeypatch.setattr(
        deps, "_db_superuser_row", fake_superuser_row, raising=False
    )
    return queries


@pytest.mark.unit
class TestAdminEmailChangedAfterSeeding:
    async def test_orphaned_seeded_admin_token_rejected_loudly(
        self, monkeypatch, caplog
    ):
        monkeypatch.setattr(settings, "ADMIN_EMAIL", NEW_EMAIL)
        _install_superuser_row(monkeypatch, (OLD_USERNAME, OLD_EMAIL))
        token = _orphan_token()
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        with caplog.at_level(logging.ERROR, logger="aegis.api.deps"):
            assert await deps.authenticate_checked(bearer, None) is None
            assert await deps.authenticate_websocket(None, token=token) is None
        # Fail LOUDLY: an error naming the misconfiguration + remedy,
        # without logging either email value.
        assert "ADMIN_EMAIL" in caplog.text
        assert OLD_EMAIL not in caplog.text
        assert NEW_EMAIL not in caplog.text
        # The orphan's identities are now learned operator identities,
        # so the sync login gate covers them from here on.
        assert deps.is_operator_identity(OLD_USERNAME) is True
        assert deps.is_operator_identity(OLD_EMAIL) is True

    async def test_orphan_login_gated_after_token_rejection(self, monkeypatch):
        monkeypatch.setattr(settings, "ADMIN_EMAIL", NEW_EMAIL)
        _install_superuser_row(monkeypatch, (OLD_USERNAME, OLD_EMAIL))
        token = _orphan_token()
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        assert await deps.authenticate_checked(bearer, None) is None
        # Kill-switch now blocks the orphan at the login gate, before DB.
        calls = _install_fake_db(
            monkeypatch, username=OLD_USERNAME, email=OLD_EMAIL
        )
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        form = SimpleNamespace(username=OLD_USERNAME, password=OPERATOR_PASS)
        resp = await main_module.login(form)
        assert resp.status_code == 401
        assert calls == []

    async def test_matching_seeded_admin_token_accepted(self, monkeypatch):
        _install_superuser_row(
            monkeypatch, (COLLISION_USERNAME, OPERATOR_EMAIL_NORMALIZED)
        )
        token = security_manager.create_access_token(
            user_id="db-admin-1", username=COLLISION_USERNAME,
            is_superuser=True, scopes=["admin"], role="admin",
            email=OPERATOR_EMAIL_NORMALIZED,
        )
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        assert await deps.authenticate_checked(bearer, None) is not None
        assert await deps.authenticate_websocket(None, token=token) is not None

    async def test_api_created_admin_unaffected_by_admin_email(
        self, monkeypatch
    ):
        # Role=admin created via the users API: is_superuser=False in
        # the DB (its JWT still carries is_superuser=True because
        # login mints role==admin that way). Not the seeded row, so a
        # differing email is legitimate and must keep working.
        monkeypatch.setattr(settings, "ADMIN_EMAIL", NEW_EMAIL)
        _install_superuser_row(monkeypatch, None)
        token = security_manager.create_access_token(
            user_id="db-admin-2", username="second-admin",
            is_superuser=True, scopes=["admin"], role="admin",
            email="second-admin@example.invalid",
        )
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        assert await deps.authenticate_checked(bearer, None) is not None

    async def test_non_superuser_token_never_queries_superuser_row(
        self, monkeypatch
    ):
        queries = _install_superuser_row(monkeypatch, (OLD_USERNAME, OLD_EMAIL))
        token = security_manager.create_access_token(
            user_id="db-viewer-1", username="db-viewer",
            role="viewer", email="db-viewer@example.invalid",
        )
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        assert await deps.authenticate_checked(bearer, None) is not None
        assert queries == []

    async def test_unset_admin_email_does_not_brick_seeded_admin(
        self, monkeypatch
    ):
        # Documented residual: ADMIN_EMAIL unset entirely is treated
        # as deliberate decommissioning of the config credential, not
        # a change — the seeded DB admin keeps working as a standalone
        # DB account. (Startup validation still learns its identity
        # for the kill-switch; see validate tests below.)
        monkeypatch.setattr(settings, "ADMIN_EMAIL", None)
        _install_superuser_row(monkeypatch, (OLD_USERNAME, OLD_EMAIL))
        token = _orphan_token()
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        assert await deps.authenticate_checked(bearer, None) is not None

    async def test_legacy_admin_role_token_without_superuser_claim_rejected(
        self, monkeypatch
    ):
        monkeypatch.setattr(settings, "ADMIN_EMAIL", NEW_EMAIL)
        _install_superuser_row(monkeypatch, (OLD_USERNAME, OLD_EMAIL))
        token = security_manager.create_access_token(
            user_id="db-admin-1", username=OLD_USERNAME,
            is_superuser=False, scopes=["admin"], role="admin", email=OLD_EMAIL,
        )
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        assert await deps.authenticate_checked(bearer, None) is None

    async def test_superuser_lookup_failure_fails_closed(self, monkeypatch):
        monkeypatch.setattr(settings, "ADMIN_EMAIL", NEW_EMAIL)

        async def fake_is_active(_user_id):
            return True

        async def boom(_user_id):
            raise RuntimeError("db down password=fake-secret-value")

        monkeypatch.setattr(deps, "_db_user_is_active", fake_is_active)
        monkeypatch.setattr(deps, "_db_superuser_row", boom, raising=False)
        token = _orphan_token()
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        assert await deps.authenticate_checked(bearer, None) is None


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


def _fake_session_factory(rows=None, error=None):
    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, _stmt):
            if error is not None:
                raise error
            return _FakeResult(rows or [])

    return lambda: _Session()


@pytest.mark.unit
class TestValidateSeededAdminEmail:
    async def test_mismatch_fails_loudly_and_registers_identity(
        self, monkeypatch, caplog
    ):
        monkeypatch.setattr(settings, "ADMIN_EMAIL", NEW_EMAIL)
        validate = getattr(deps, "validate_seeded_admin_email", None)
        assert validate is not None, "startup validator missing"
        factory = _fake_session_factory(
            rows=[(OLD_USERNAME, OLD_EMAIL)]
        )
        with caplog.at_level(logging.ERROR, logger="aegis.api.deps"):
            assert await validate(session_factory=factory) is False
        assert "ADMIN_EMAIL" in caplog.text
        assert OLD_EMAIL not in caplog.text
        assert deps.is_operator_identity(OLD_USERNAME) is True
        assert deps.is_operator_identity(OLD_EMAIL) is True

    async def test_match_validates_and_registers_collision_username(self):
        validate = getattr(deps, "validate_seeded_admin_email", None)
        assert validate is not None, "startup validator missing"
        factory = _fake_session_factory(
            rows=[(COLLISION_USERNAME, OPERATOR_EMAIL_NORMALIZED)]
        )
        assert await validate(session_factory=factory) is True
        assert COLLISION_USERNAME in deps.operator_identity_set()

    async def test_one_mismatching_row_fails_even_if_another_matches(self):
        validate = getattr(deps, "validate_seeded_admin_email", None)
        assert validate is not None, "startup validator missing"
        factory = _fake_session_factory(
            rows=[
                (SEEDED_USERNAME, OPERATOR_EMAIL_NORMALIZED),
                (OLD_USERNAME, OLD_EMAIL),
            ]
        )
        assert await validate(session_factory=factory) is False
        assert deps.is_operator_identity(OLD_USERNAME) is True

    async def test_no_superuser_row_validates(self):
        validate = getattr(deps, "validate_seeded_admin_email", None)
        assert validate is not None, "startup validator missing"
        assert await validate(session_factory=_fake_session_factory()) is True

    async def test_db_error_is_not_a_validation(self, caplog):
        validate = getattr(deps, "validate_seeded_admin_email", None)
        assert validate is not None, "startup validator missing"
        factory = _fake_session_factory(
            error=RuntimeError("db down password=fake-secret-value")
        )
        with caplog.at_level(logging.WARNING, logger="aegis.api.deps"):
            assert await validate(session_factory=factory) is False
        assert "fake-secret-value" not in caplog.text


# ── (c) security.py invalid-token log scrub ──────────────────────────


@pytest.mark.unit
class TestInvalidTokenLogScrubbed:
    def test_invalid_token_warning_scrubs_credential_shapes(self, monkeypatch):
        captured = []

        class _FakeLogger:
            def warning(self, *args, **kwargs):
                captured.append(" ".join(str(a) for a in args))
                captured.extend(str(v) for v in kwargs.values())

            def info(self, *args, **kwargs):
                pass

        def raiser(*_args, **_kwargs):
            raise pyjwt.InvalidTokenError(
                "bad token password=fake-secret-value "
                "postgres://dbuser:fake-db-pass@db.invalid/aegis"
            )

        monkeypatch.setattr(security_module, "logger", _FakeLogger())
        monkeypatch.setattr(security_module.jwt, "decode", raiser)
        assert security_manager.decode_token("fake-token-value") is None
        text = "\n".join(captured)
        assert "Invalid token" in text
        assert "fake-secret-value" not in text
        assert "fake-db-pass" not in text
        assert "<redacted>" in text


# ── (d) F1: distinct <derived>-2 login must not reset the counter ───


@pytest.mark.unit
class TestDistinctCollisionLoginDoesNotResetCounter:
    @pytest.mark.parametrize(
        "role,is_superuser,email",
        [
            # Legit distinct viewer who happens to hold the reserved
            # collision-suffix username.
            ("viewer", False, "boss2@example.invalid"),
            # API-created admin in the reserved namespace: role=admin
            # but the DB row is is_superuser=False (never the seed).
            ("admin", False, "boss2@example.invalid"),
            # Orphaned superuser row: is_superuser=True but its email
            # no longer matches the configured ADMIN_EMAIL.
            ("admin", True, OLD_EMAIL),
        ],
    )
    async def test_distinct_account_success_keeps_banked_failures(
        self, monkeypatch, role, is_superuser, email
    ):
        # Login by the account's own (non-operator) email so the
        # attempt itself is not an operator-identity failure: the
        # only counter movement under test is the success reset.
        _install_fake_db(
            monkeypatch, username=COLLISION_USERNAME,
            password="fake-boss2-pass", role=role, email=email,
            is_superuser=is_superuser,
        )
        for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD - 1):
            assert deps.verify_admin_login(OPERATOR_USER, "wrong") is False
        assert deps._operator_failed_attempts == (
            deps.OPERATOR_LOCKOUT_THRESHOLD - 1
        )
        form = SimpleNamespace(username=email, password="fake-boss2-pass")
        resp = await main_module.login(form)
        # The legit distinct account still logs in...
        assert resp.status_code == 200
        assert json.loads(resp.body)["access_token"]
        # ...but the operator counter is NOT reset.
        assert deps._operator_failed_attempts == (
            deps.OPERATOR_LOCKOUT_THRESHOLD - 1
        )
        assert deps.operator_lockout_remaining() == 0
        # The 5th operator failure locks, and even the correct
        # operator password is then rejected.
        assert deps.verify_admin_login(OPERATOR_USER, "wrong") is False
        assert deps.operator_lockout_remaining() > 0
        assert deps.verify_admin_login(OPERATOR_USER, OPERATOR_PASS) is False

    async def test_actual_seeded_collision_row_still_resets(
        self, monkeypatch
    ):
        # Positive control: the genuine seeded row under its collision
        # name (is_superuser=True, email == ADMIN_EMAIL) still clears
        # banked failures on success.
        _install_fake_db(
            monkeypatch, username=COLLISION_USERNAME,
            email=OPERATOR_EMAIL_NORMALIZED, is_superuser=True,
        )
        for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD - 1):
            assert deps.verify_admin_login(OPERATOR_USER, "wrong") is False
        form = SimpleNamespace(
            username=COLLISION_USERNAME, password=OPERATOR_PASS
        )
        resp = await main_module.login(form)
        assert resp.status_code == 200
        assert deps._operator_failed_attempts == 0
        assert deps.operator_lockout_remaining() == 0


# ── (e) F2: learned-identity legacy token must not cheap-exit ────────


def _legacy_token(username):
    """Legacy token: username claim only, no email claim."""
    return security_manager.create_access_token(
        user_id="db-admin-1", username=username,
        is_superuser=True, scopes=["admin"], role="admin", email=None,
    )


@pytest.mark.unit
class TestLearnedIdentityLegacyToken:
    async def test_orphan_learned_legacy_token_rejected(self, monkeypatch):
        # ADMIN_EMAIL changed after seeding; startup validation
        # learns the orphan's identities (and fails loudly).
        monkeypatch.setattr(settings, "ADMIN_EMAIL", NEW_EMAIL)
        factory = _fake_session_factory(rows=[(OLD_USERNAME, OLD_EMAIL)])
        assert await deps.validate_seeded_admin_email(
            session_factory=factory
        ) is False
        assert deps.is_operator_identity(OLD_USERNAME) is True
        queries = _install_superuser_row(
            monkeypatch, (OLD_USERNAME, OLD_EMAIL)
        )
        token = _legacy_token(OLD_USERNAME)
        bearer = HTTPAuthorizationCredentials(
            scheme="Bearer", credentials=token
        )
        # No cheap exit via the learned identity: the row check runs
        # and the orphan's legacy token is rejected on both paths.
        assert await deps.authenticate_checked(bearer, None) is None
        assert await deps.authenticate_websocket(None, token=token) is None
        assert queries != []

    async def test_genuine_seeded_legacy_token_still_cheap_exits(
        self, monkeypatch
    ):
        # Configured collision-suffix username (minted from the
        # current ADMIN_EMAIL): preserved behavior — accepted with
        # no superuser-row query at all.
        queries = _install_superuser_row(
            monkeypatch, (COLLISION_USERNAME, OPERATOR_EMAIL_NORMALIZED)
        )
        token = _legacy_token(COLLISION_USERNAME)
        bearer = HTTPAuthorizationCredentials(
            scheme="Bearer", credentials=token
        )
        assert await deps.authenticate_checked(bearer, None) is not None
        assert await deps.authenticate_websocket(None, token=token) is not None
        assert queries == []

    async def test_learned_legacy_token_with_matching_row_accepted(
        self, monkeypatch
    ):
        # Remediated row: username is learned-only (seeded under the
        # old email) but the row email now matches ADMIN_EMAIL. The
        # DB check runs and passes — F2 must not brick it.
        monkeypatch.setattr(settings, "ADMIN_EMAIL", NEW_EMAIL)
        factory = _fake_session_factory(rows=[(OLD_USERNAME, NEW_EMAIL)])
        assert await deps.validate_seeded_admin_email(
            session_factory=factory
        ) is True
        assert deps.is_operator_identity(OLD_USERNAME) is True
        queries = _install_superuser_row(
            monkeypatch, (OLD_USERNAME, NEW_EMAIL)
        )
        token = _legacy_token(OLD_USERNAME)
        bearer = HTTPAuthorizationCredentials(
            scheme="Bearer", credentials=token
        )
        assert await deps.authenticate_checked(bearer, None) is not None
        assert queries != []
