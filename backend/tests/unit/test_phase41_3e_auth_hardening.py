"""Phase 41 Batch 3E — auth hardening (M-2, L-11, L-14).

M-2: operator credential lockout (5 failures / 900s, mirroring the DB
policy) + OPERATOR_LOGIN_DISABLED kill-switch revoking operator JWTs,
and deactivation immediately closing the user's WS sockets (no further
read-only broadcast frames). QA round 2: the seeded DB admin's aliases
(ADMIN_EMAIL, derived DB username, case/whitespace variants) are gated
and counted as the same identity, and its JWTs are revoked under the
kill-switch by username/email claim.
L-11: ADMIN_API_KEYS hashed at rest (``sha256:<digest>`` entries,
SecretStr-masked), legacy plaintext entries still verify, wrong /
malformed / revoked keys rejected.
L-14: dead ``create_refresh_token`` removed; refresh-type tokens still
rejected by ``decode_token``.

Fake credentials only; no DB, no network.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import jwt as pyjwt
import pytest
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import SecretStr

from app.api import deps, ws_sessions
from app.config import Settings, settings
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

OPERATOR_USER = "phase41-operator"
OPERATOR_PASS = "phase41-fake-operator-pass"
# Seeded first admin (fake): DB email = ADMIN_EMAIL normalized, DB
# username = sanitized local part ("phase41.boss+ops" -> dots/plus
# stripped), same ADMIN_PASSWORD as the operator credential.
OPERATOR_EMAIL = "Phase41.Boss+Ops@Example.Invalid"
OPERATOR_EMAIL_NORMALIZED = "phase41.boss+ops@example.invalid"
SEEDED_USERNAME = "phase41bossops"
RAW_KEY = "phase41-fake-raw-api-key"


@pytest.fixture(autouse=True)
def _clean_auth_state(monkeypatch):
    deps.reset_operator_lockout_for_tests()
    deps.clear_revoked_api_keys_for_tests()
    ws_sessions.reset_for_tests()
    monkeypatch.setattr(settings, "ADMIN_USERNAME", OPERATOR_USER)
    monkeypatch.setattr(settings, "ADMIN_PASSWORD", SecretStr(OPERATOR_PASS))
    monkeypatch.setattr(settings, "ADMIN_EMAIL", OPERATOR_EMAIL)
    monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", False)
    monkeypatch.setattr(settings, "ADMIN_API_KEYS", [])
    yield
    deps.reset_operator_lockout_for_tests()
    deps.clear_revoked_api_keys_for_tests()
    ws_sessions.reset_for_tests()


def _operator_jwt() -> str:
    return security_manager.create_access_token(
        user_id="operator", username=OPERATOR_USER,
        is_superuser=True, scopes=["admin"], role="admin",
    )


# ── M-2 lockout ──────────────────────────────────────────────────────


@pytest.mark.unit
class TestOperatorLockout:
    def test_locks_after_threshold_and_rejects_correct_password(self):
        for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD):
            assert deps.verify_admin_login(OPERATOR_USER, "wrong") is False
        assert deps.operator_lockout_remaining() > 0
        # Correct password is rejected while locked (fail closed).
        assert deps.verify_admin_login(OPERATOR_USER, OPERATOR_PASS) is False

    def test_policy_mirrors_db_lockout(self):
        assert deps.OPERATOR_LOCKOUT_THRESHOLD == main_module.LOCKOUT_THRESHOLD == 5
        assert (
            deps.OPERATOR_LOCKOUT_DURATION_SECONDS
            == main_module.LOCKOUT_DURATION_SECONDS
            == 900
        )

    def test_wrong_username_attempts_do_not_lock_operator(self):
        for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD + 3):
            assert deps.verify_admin_login("someone-else", "wrong") is False
        assert deps.operator_lockout_remaining() == 0
        assert deps.verify_admin_login(OPERATOR_USER, OPERATOR_PASS) is True

    def test_success_resets_failure_counter(self):
        for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD - 1):
            assert deps.verify_admin_login(OPERATOR_USER, "wrong") is False
        assert deps.verify_admin_login(OPERATOR_USER, OPERATOR_PASS) is True
        for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD - 1):
            assert deps.verify_admin_login(OPERATOR_USER, "wrong") is False
        assert deps.operator_lockout_remaining() == 0

    def test_lock_expiry_clears_and_allows_login(self):
        for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD):
            deps.verify_admin_login(OPERATOR_USER, "wrong")
        assert deps.operator_lockout_remaining() > 0
        deps._operator_locked_until = time.monotonic() - 1
        assert deps.operator_lockout_remaining() == 0
        assert deps.verify_admin_login(OPERATOR_USER, OPERATOR_PASS) is True

    def test_attempts_while_locked_do_not_extend_lock(self):
        for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD):
            deps.verify_admin_login(OPERATOR_USER, "wrong")
        deadline = deps._operator_locked_until
        deps.verify_admin_login(OPERATOR_USER, "wrong")
        deps.verify_admin_login(OPERATOR_USER, OPERATOR_PASS)
        assert deps._operator_locked_until == deadline

    async def test_login_endpoint_429_while_locked(self):
        for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD):
            deps.verify_admin_login(OPERATOR_USER, "wrong")
        form = SimpleNamespace(username=OPERATOR_USER, password=OPERATOR_PASS)
        resp = await main_module.login(form)
        assert resp.status_code == 429
        assert int(resp.headers["Retry-After"]) > 0


# ── M-2 kill-switch ──────────────────────────────────────────────────


@pytest.mark.unit
class TestOperatorKillSwitch:
    async def test_disabled_blocks_login_and_revokes_operator_jwt(self, monkeypatch):
        token = _operator_jwt()
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        assert await deps.authenticate_checked(bearer, None) is not None
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        assert deps.verify_admin_login(OPERATOR_USER, OPERATOR_PASS) is False
        assert await deps.authenticate_checked(bearer, None) is None
        assert await deps.authenticate_websocket(None, token=token) is None

    async def test_api_key_break_glass_survives_kill_switch(self, monkeypatch):
        monkeypatch.setattr(
            settings, "ADMIN_API_KEYS",
            [SecretStr(deps.hash_api_key_for_config(RAW_KEY))],
        )
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        principal = await deps.authenticate_checked(None, RAW_KEY)
        assert principal is not None and principal.role == "admin"


# ── M-2 same-name DB fallback gate (QA 3E bypass fix) ───────────────
#
# The seeded DB admin can share ADMIN_USERNAME/ADMIN_PASSWORD, and DB
# auth normalizes identity with strip().lower(). The login gate must
# therefore compare normalized identities: exact-name checks let
# case/whitespace variants (and, for the kill-switch, even the exact
# name) fall through to the DB account.


def _install_fake_db(
    monkeypatch, *, username, password=OPERATOR_PASS, role="admin", email=None
):
    """Fake the DB fallback, mimicking its strip().lower() matching on
    email OR username (``_authenticate_db_user``).

    Returns the list of (username, password) calls reaching DB auth, so
    tests can prove the gate blocks BEFORE the fallback.
    """
    calls = []

    async def fake_deactivated(_username):
        return False

    async def fake_authenticate(username_in, password_in):
        calls.append((username_in, password_in))
        ident = (username_in or "").strip().lower()
        if (
            ident
            and ident
            in {
                username.strip().lower(),
                (email or "").strip().lower(),
            }
            and password_in == password
        ):
            return SimpleNamespace(
                id="db-user-1", username=username, email=email, role=role,
                is_superuser=role == "admin", team_id=None, tournament_id=None,
            )
        return None

    monkeypatch.setattr(main_module, "_is_deactivated_db_user", fake_deactivated)
    monkeypatch.setattr(main_module, "_authenticate_db_user", fake_authenticate)
    return calls


def _lock_operator():
    for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD):
        deps.verify_admin_login(OPERATOR_USER, "wrong")
    assert deps.operator_lockout_remaining() > 0


_OPERATOR_VARIANTS = [
    OPERATOR_USER.upper(),
    f" {OPERATOR_USER} ",
    f" {OPERATOR_USER.title()} ",
]


@pytest.mark.unit
class TestOperatorIdentityDbFallbackGate:
    @pytest.mark.parametrize("variant", _OPERATOR_VARIANTS)
    async def test_locked_case_whitespace_variants_cannot_bypass_via_db(
        self, monkeypatch, variant
    ):
        calls = _install_fake_db(monkeypatch, username=OPERATOR_USER)
        _lock_operator()
        form = SimpleNamespace(username=variant, password=OPERATOR_PASS)
        resp = await main_module.login(form)
        assert resp.status_code == 429
        assert int(resp.headers["Retry-After"]) > 0
        assert calls == []  # blocked before the DB fallback

    @pytest.mark.parametrize("variant", [OPERATOR_USER, *_OPERATOR_VARIANTS])
    async def test_kill_switch_blocks_same_name_db_account(
        self, monkeypatch, variant
    ):
        calls = _install_fake_db(monkeypatch, username=OPERATOR_USER)
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        form = SimpleNamespace(username=variant, password=OPERATOR_PASS)
        resp = await main_module.login(form)
        assert resp.status_code == 401
        assert json.loads(resp.body) == {"error": "Invalid credentials."}
        assert calls == []  # blocked before the DB fallback

    async def test_kill_switch_different_db_user_still_logs_in(self, monkeypatch):
        calls = _install_fake_db(
            monkeypatch, username="db-viewer",
            password="fake-db-pass", role="viewer",
        )
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        form = SimpleNamespace(username=" DB-Viewer ", password="fake-db-pass")
        resp = await main_module.login(form)
        assert resp.status_code == 200
        assert json.loads(resp.body)["access_token"]
        assert len(calls) == 1

    async def test_locked_different_db_user_still_logs_in(self, monkeypatch):
        calls = _install_fake_db(
            monkeypatch, username="db-viewer",
            password="fake-db-pass", role="viewer",
        )
        _lock_operator()
        form = SimpleNamespace(username="db-viewer", password="fake-db-pass")
        resp = await main_module.login(form)
        assert resp.status_code == 200
        assert json.loads(resp.body)["access_token"]
        assert len(calls) == 1

    async def test_operator_normal_login_unaffected(self, monkeypatch):
        # Not locked, kill-switch off: exact operator credential logs in
        # via the operator path, without reaching the DB fallback.
        calls = _install_fake_db(monkeypatch, username=OPERATOR_USER)
        form = SimpleNamespace(username=OPERATOR_USER, password=OPERATOR_PASS)
        resp = await main_module.login(form)
        assert resp.status_code == 200
        assert json.loads(resp.body)["access_token"]
        assert calls == []


# ── M-2 seeded-admin alias gate (QA round 2) ─────────────────────────
#
# DB auth matches email OR username, and the seeded first admin has
# email=ADMIN_EMAIL, username=sanitized local part, password=
# ADMIN_PASSWORD. Gating only ADMIN_USERNAME let those aliases bypass
# lockout and the kill-switch, each with its own guess budget.


def _install_seeded_db(monkeypatch):
    return _install_fake_db(
        monkeypatch, username=SEEDED_USERNAME, email=OPERATOR_EMAIL_NORMALIZED
    )


_EMAIL_VARIANTS = [
    OPERATOR_EMAIL_NORMALIZED,
    OPERATOR_EMAIL,  # mixed case as configured
    OPERATOR_EMAIL_NORMALIZED.upper(),
    f"  {OPERATOR_EMAIL_NORMALIZED}  ",
    f" {OPERATOR_EMAIL.title()} ",
]
_DERIVED_VARIANTS = [
    SEEDED_USERNAME,
    SEEDED_USERNAME.upper(),
    f"  {SEEDED_USERNAME}  ",
    f" {SEEDED_USERNAME.title()} ",
]
_ALL_ALIASES = [OPERATOR_USER, *_OPERATOR_VARIANTS, *_EMAIL_VARIANTS, *_DERIVED_VARIANTS]


@pytest.mark.unit
class TestSeededAdminAliasGate:
    def test_identity_set_is_full_normalized_set(self):
        assert deps.operator_identity_set() == {
            OPERATOR_USER,
            OPERATOR_EMAIL_NORMALIZED,
            SEEDED_USERNAME,
        }
        for alias in _ALL_ALIASES:
            assert deps.is_operator_identity(alias) is True, alias
        for other in ("db-viewer", "someone-else", "", None, "phase41boss"):
            assert deps.is_operator_identity(other) is False, other

    def test_seeded_derivation_replicates_seed_exactly(self, monkeypatch):
        derive = deps.seeded_admin_username
        assert derive("Phase41.Boss+Ops@Example.Invalid") == SEEDED_USERNAME
        assert derive("  a_b-c.d@x.invalid ") == "a_b-cd"
        assert derive("!!!@x.invalid") == "admin"  # nothing survives
        assert derive("a" * 150 + "@x.invalid") == "a" * 100  # truncation
        assert derive("") is None
        assert derive() == SEEDED_USERNAME  # defaults to ADMIN_EMAIL
        # No ADMIN_EMAIL configured: no email/derived identity is gated.
        monkeypatch.setattr(settings, "ADMIN_EMAIL", None)
        assert derive() is None
        assert deps.operator_identity_set() == {OPERATOR_USER}
        assert deps.is_operator_identity(SEEDED_USERNAME) is False

    @pytest.mark.parametrize("variant", _EMAIL_VARIANTS)
    async def test_locked_email_alias_cannot_bypass_via_db(
        self, monkeypatch, variant
    ):
        calls = _install_seeded_db(monkeypatch)
        _lock_operator()
        form = SimpleNamespace(username=variant, password=OPERATOR_PASS)
        resp = await main_module.login(form)
        assert resp.status_code == 429
        assert int(resp.headers["Retry-After"]) > 0
        assert calls == []  # blocked before the DB fallback

    @pytest.mark.parametrize("variant", _EMAIL_VARIANTS)
    async def test_kill_switch_blocks_email_alias(self, monkeypatch, variant):
        calls = _install_seeded_db(monkeypatch)
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        form = SimpleNamespace(username=variant, password=OPERATOR_PASS)
        resp = await main_module.login(form)
        assert resp.status_code == 401
        assert json.loads(resp.body) == {"error": "Invalid credentials."}
        assert calls == []

    @pytest.mark.parametrize("variant", _DERIVED_VARIANTS)
    async def test_locked_derived_username_cannot_bypass_via_db(
        self, monkeypatch, variant
    ):
        calls = _install_seeded_db(monkeypatch)
        _lock_operator()
        form = SimpleNamespace(username=variant, password=OPERATOR_PASS)
        resp = await main_module.login(form)
        assert resp.status_code == 429
        assert int(resp.headers["Retry-After"]) > 0
        assert calls == []

    @pytest.mark.parametrize("variant", _DERIVED_VARIANTS)
    async def test_kill_switch_blocks_derived_username(
        self, monkeypatch, variant
    ):
        calls = _install_seeded_db(monkeypatch)
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        form = SimpleNamespace(username=variant, password=OPERATOR_PASS)
        resp = await main_module.login(form)
        assert resp.status_code == 401
        assert json.loads(resp.body) == {"error": "Invalid credentials."}
        assert calls == []

    async def test_seeded_alias_login_unaffected_when_not_locked(
        self, monkeypatch
    ):
        # Neither locked nor kill-switch: email and derived-username
        # logins still reach the DB account and succeed, and the
        # minted JWT carries the email claim for kill-switch checks.
        calls = _install_seeded_db(monkeypatch)
        for alias in (OPERATOR_EMAIL_NORMALIZED, SEEDED_USERNAME):
            form = SimpleNamespace(username=alias, password=OPERATOR_PASS)
            resp = await main_module.login(form)
            assert resp.status_code == 200, alias
            token = json.loads(resp.body)["access_token"]
            payload = security_manager.decode_token(token)
            assert payload.username == SEEDED_USERNAME
            assert payload.email == OPERATOR_EMAIL_NORMALIZED
        assert len(calls) == 2

    def test_mixed_alias_failures_share_one_lockout_counter(self):
        # Guess-budget doubling closed: failures spread across aliases
        # sum into the single operator counter.
        attempts = [
            OPERATOR_EMAIL_NORMALIZED.upper(),
            f" {SEEDED_USERNAME} ",
            OPERATOR_USER.upper(),
            f"  {OPERATOR_EMAIL_NORMALIZED}  ",
        ]
        for alias in attempts:
            assert deps.verify_admin_login(alias, "wrong") is False
        assert deps._operator_failed_attempts == len(attempts)
        assert deps.operator_lockout_remaining() == 0
        assert deps.verify_admin_login(SEEDED_USERNAME, "wrong") is False
        assert deps.operator_lockout_remaining() > 0
        # Locked now under every alias, correct password included.
        for alias in _ALL_ALIASES:
            assert deps.verify_admin_login(alias, OPERATOR_PASS) is False

    async def test_alias_wrong_passwords_via_login_lock_the_gate(
        self, monkeypatch
    ):
        calls = _install_seeded_db(monkeypatch)
        for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD):
            form = SimpleNamespace(
                username=OPERATOR_EMAIL_NORMALIZED, password="wrong"
            )
            resp = await main_module.login(form)
            assert resp.status_code == 401
        assert len(calls) == deps.OPERATOR_LOCKOUT_THRESHOLD
        assert deps.operator_lockout_remaining() > 0
        # The next guess — even correct, even under another alias —
        # is stopped at the gate and never reaches DB auth.
        form = SimpleNamespace(username=SEEDED_USERNAME, password=OPERATOR_PASS)
        resp = await main_module.login(form)
        assert resp.status_code == 429
        assert len(calls) == deps.OPERATOR_LOCKOUT_THRESHOLD

    async def test_seeded_login_success_resets_alias_failures(
        self, monkeypatch
    ):
        _install_seeded_db(monkeypatch)
        for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD - 1):
            assert (
                deps.verify_admin_login(OPERATOR_EMAIL_NORMALIZED, "wrong")
                is False
            )
        form = SimpleNamespace(
            username=OPERATOR_EMAIL_NORMALIZED, password=OPERATOR_PASS
        )
        resp = await main_module.login(form)
        assert resp.status_code == 200
        assert deps._operator_failed_attempts == 0
        for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD - 1):
            assert deps.verify_admin_login(SEEDED_USERNAME, "wrong") is False
        assert deps.operator_lockout_remaining() == 0

    async def test_different_user_unaffected_by_alias_gate(self, monkeypatch):
        # A DB user outside the identity set: failures do not count
        # toward the operator lockout, and login still works while the
        # operator is locked AND while the kill-switch is on.
        calls = _install_fake_db(
            monkeypatch, username="db-viewer",
            password="fake-db-pass", role="viewer",
            email="db-viewer@example.invalid",
        )
        for _ in range(deps.OPERATOR_LOCKOUT_THRESHOLD + 3):
            assert deps.verify_admin_login("db-viewer", "wrong") is False
            assert (
                deps.verify_admin_login("db-viewer@example.invalid", "wrong")
                is False
            )
        assert deps._operator_failed_attempts == 0
        _lock_operator()
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        form = SimpleNamespace(username=" DB-Viewer ", password="fake-db-pass")
        resp = await main_module.login(form)
        assert resp.status_code == 200
        assert json.loads(resp.body)["access_token"]
        assert len(calls) == 1


@pytest.mark.unit
class TestSeededAdminJwtRevocation:
    def _db_admin_jwt(self, **overrides):
        kwargs = dict(
            user_id="db-admin-1", username=SEEDED_USERNAME,
            is_superuser=True, scopes=["admin"], role="admin",
            email=OPERATOR_EMAIL_NORMALIZED,
        )
        kwargs.update(overrides)
        return security_manager.create_access_token(**kwargs)

    @pytest.fixture
    def _active_db(self, monkeypatch):
        async def fake_is_active(_user_id):
            return True

        monkeypatch.setattr(deps, "_db_user_is_active", fake_is_active)

    async def test_db_admin_jwt_revoked_under_kill_switch(
        self, monkeypatch, _active_db
    ):
        token = self._db_admin_jwt()
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        assert await deps.authenticate_checked(bearer, None) is not None
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        assert deps.authenticate_token_or_key(bearer, None) is None
        assert await deps.authenticate_checked(bearer, None) is None
        assert await deps.authenticate_websocket(None, token=token) is None

    @pytest.mark.parametrize(
        "overrides",
        [
            # Username claim only (legacy token, no email claim).
            {"email": None},
            {"username": SEEDED_USERNAME.upper(), "email": None},
            {"username": OPERATOR_USER, "email": None},
            # Email claim only: seed-time collision-suffixed username.
            {"username": f"{SEEDED_USERNAME}-2"},
            {"username": "unrelated-name", "email": OPERATOR_EMAIL.upper()},
        ],
    )
    async def test_db_admin_jwt_revoked_by_either_claim(
        self, monkeypatch, _active_db, overrides
    ):
        token = self._db_admin_jwt(**overrides)
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        assert await deps.authenticate_checked(bearer, None) is None
        assert await deps.authenticate_websocket(None, token=token) is None

    async def test_different_user_jwt_survives_kill_switch(
        self, monkeypatch, _active_db
    ):
        token = security_manager.create_access_token(
            user_id="db-viewer-1", username="db-viewer",
            role="viewer", email="db-viewer@example.invalid",
        )
        bearer = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        assert await deps.authenticate_checked(bearer, None) is not None
        assert await deps.authenticate_websocket(None, token=token) is not None

    async def test_db_admin_socket_closed_on_broadcast_under_kill_switch(
        self, monkeypatch
    ):
        manager = main_module.ConnectionManager()
        admin_ws, anon_ws = _FakeWS(), _FakeWS()
        assert await manager.connect(
            admin_ws, user_id="db-admin-1", operator_identity=True
        ) is True
        assert await manager.connect(anon_ws, user_id=None) is True
        admin_ws.received.clear(); anon_ws.received.clear()
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        await manager.broadcast({"type": "kill", "data": {}})
        assert admin_ws.closed_code == ws_sessions.WS_CLOSE_REVOKED
        assert admin_ws.received == []
        assert anon_ws.received == [{"type": "kill", "data": {}}]
        # Reconnect under the kill-switch is refused at connect time.
        ws2 = _FakeWS()
        assert await manager.connect(
            ws2, user_id="db-admin-1", operator_identity=True
        ) is False
        assert ws2.closed_code == ws_sessions.WS_CLOSE_REVOKED


# ── L-11 hashed API keys ─────────────────────────────────────────────


@pytest.mark.unit
class TestHashedApiKeys:
    def test_hashed_entry_verifies_raw_key_rejects_wrong(self, monkeypatch):
        monkeypatch.setattr(
            settings, "ADMIN_API_KEYS",
            [SecretStr(deps.hash_api_key_for_config(RAW_KEY))],
        )
        assert deps._verify_api_key(RAW_KEY) is True
        assert deps._verify_api_key("wrong-key") is False
        assert deps._verify_api_key("") is False

    def test_presenting_stored_digest_does_not_authenticate(self, monkeypatch):
        entry = deps.hash_api_key_for_config(RAW_KEY)
        monkeypatch.setattr(settings, "ADMIN_API_KEYS", [SecretStr(entry)])
        assert deps._verify_api_key(entry) is False
        assert deps._verify_api_key(entry.removeprefix("sha256:")) is False

    def test_legacy_plaintext_entries_still_verify(self, monkeypatch):
        # Migration-safe: pre-Phase-41 plaintext config keeps working,
        # as SecretStr (new settings type) and plain str (old shape).
        monkeypatch.setattr(settings, "ADMIN_API_KEYS", [SecretStr(RAW_KEY)])
        assert deps._verify_api_key(RAW_KEY) is True
        monkeypatch.setattr(settings, "ADMIN_API_KEYS", [RAW_KEY])
        assert deps._verify_api_key(RAW_KEY) is True
        assert deps._verify_api_key("nope") is False

    def test_malformed_hashed_entry_never_matches(self, monkeypatch):
        for bad in ("sha256:not-hex", "sha256:abcd", "sha256:"):
            monkeypatch.setattr(settings, "ADMIN_API_KEYS", [SecretStr(bad)])
            assert deps._verify_api_key(bad) is False
            assert deps._verify_api_key(RAW_KEY) is False

    def test_revocation_applies_to_hashed_entry(self, monkeypatch):
        monkeypatch.setattr(
            settings, "ADMIN_API_KEYS",
            [SecretStr(deps.hash_api_key_for_config(RAW_KEY))],
        )
        assert deps._verify_api_key(RAW_KEY) is True
        assert deps.revoke_api_key(RAW_KEY) is True  # was_configured
        assert deps._verify_api_key(RAW_KEY) is False

    def test_settings_repr_masks_key_material(self):
        entry = SecretStr(deps.hash_api_key_for_config(RAW_KEY))
        assert RAW_KEY not in repr(entry)
        assert "sha256" not in repr(entry)
        annotation = str(Settings.model_fields["ADMIN_API_KEYS"].annotation)
        assert "SecretStr" in annotation

    def test_env_value_parsing_json_and_comma(self):
        parse = Settings.parse_admin_api_keys
        assert parse('["sha256:aa", "bb"]') == ["sha256:aa", "bb"]
        assert parse("sha256:aa, bb") == ["sha256:aa", "bb"]
        assert parse("") == []
        assert parse(["x"]) == ["x"]


# ── M-2 WS close on deactivation ─────────────────────────────────────


class _FakeWS:
    def __init__(self):
        self.received = []
        self.closed_code = None
        self.accepted = False

    async def accept(self):
        self.accepted = True

    async def send_json(self, message):
        self.received.append(message)

    async def close(self, code=1000):
        self.closed_code = code


@pytest.mark.unit
class TestWsCloseOnDeactivation:
    async def test_deactivated_user_socket_closed_and_gets_no_frames(self):
        manager = main_module.ConnectionManager()
        victim, bystander = _FakeWS(), _FakeWS()
        assert await manager.connect(victim, user_id="user-1") is True
        assert await manager.connect(bystander, user_id="user-2") is True
        victim.received.clear(); bystander.received.clear()

        closed = await ws_sessions.revoke_users(["user-1"])
        assert closed == 1
        assert victim.closed_code == ws_sessions.WS_CLOSE_REVOKED

        await manager.broadcast({"type": "standings", "data": []})
        assert victim.received == []  # no read-only frames after deactivation
        assert bystander.received == [{"type": "standings", "data": []}]

    async def test_revoked_principal_reconnect_refused_until_reactivated(self):
        manager = main_module.ConnectionManager()
        await ws_sessions.revoke_users(["user-1"])
        ws = _FakeWS()
        assert await manager.connect(ws, user_id="user-1") is False
        assert ws.closed_code == ws_sessions.WS_CLOSE_REVOKED
        assert ws.received == []
        ws_sessions.clear_revocation("user-1")
        ws2 = _FakeWS()
        assert await manager.connect(ws2, user_id="user-1") is True
        assert ws2.received  # initial frames flow again

    async def test_operator_kill_switch_closes_operator_socket_on_broadcast(
        self, monkeypatch
    ):
        manager = main_module.ConnectionManager()
        operator_ws, anon_ws = _FakeWS(), _FakeWS()
        assert await manager.connect(operator_ws, user_id="operator") is True
        assert await manager.connect(anon_ws, user_id=None) is True
        operator_ws.received.clear(); anon_ws.received.clear()
        monkeypatch.setattr(settings, "OPERATOR_LOGIN_DISABLED", True)
        await manager.broadcast({"type": "kill", "data": {}})
        assert operator_ws.closed_code == ws_sessions.WS_CLOSE_REVOKED
        assert operator_ws.received == []
        assert anon_ws.received == [{"type": "kill", "data": {}}]

    async def test_deactivate_tournament_hook_closes_sockets(self):
        from app.api.v1.users.service import UserService

        manager = main_module.ConnectionManager()
        ws = _FakeWS()
        assert await manager.connect(ws, user_id="obs-1") is True
        ws.received.clear()

        class _Scalars:
            def __init__(self, values):
                self._values = values

            def first(self):
                return self._values[0] if self._values else None

            def all(self):
                return list(self._values)

        class _Result:
            def __init__(self, values=(), rowcount=0):
                self._values, self.rowcount = values, rowcount

            def scalars(self):
                return _Scalars(self._values)

        class _FakeDB:
            def __init__(self):
                self.calls = 0

            async def execute(self, _stmt):
                self.calls += 1
                if self.calls == 1:
                    return _Result([SimpleNamespace(id="t1")])  # tournament
                if self.calls == 2:
                    return _Result(["obs-1"])  # ids to deactivate
                return _Result(rowcount=1)  # bulk update

            async def flush(self):
                pass

        count = await UserService(_FakeDB()).deactivate_tournament("t1")
        assert count == 1
        assert ws.closed_code == ws_sessions.WS_CLOSE_REVOKED
        await manager.broadcast({"type": "standings", "data": []})
        assert ws.received == []


# ── L-14 dead refresh-token code ─────────────────────────────────────


@pytest.mark.unit
class TestRefreshTokenRemoved:
    def test_create_refresh_token_gone_and_config_removed(self):
        assert not hasattr(security_manager, "create_refresh_token")
        assert "REFRESH_TOKEN_EXPIRE_DAYS" not in Settings.model_fields

    def test_refresh_type_token_still_rejected(self):
        token = pyjwt.encode(
            {"sub": "user-1", "type": "refresh", "exp": 9999999999},
            settings.SECRET_KEY.get_secret_value(),
            algorithm=settings.JWT_ALGORITHM,
        )
        assert security_manager.decode_token(token) is None
