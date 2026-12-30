"""Phase 43 Batch A: HTTP ``detail`` must never carry raw exception text.

Covers:
* an allowlist-shape AST guard over all of ``backend/app`` (Phase 43
  QA-strengthened): every ``HTTPException`` ``detail`` (keyword or
  positional) must be a constant, a ``http_errors`` helper call, a
  dict/list of those, an own-id f-string with no exception-tainted
  name, or a name provably assigned only such shapes. Alias-of-
  ``str(exc)``, f-string/dict/``exc.args``/``repr(exc)`` forms and
  ``detail=result.get("error")`` are all banned; synthetic positive
  controls prove the guard catches each form and passes the legit
  ones. Non-HTTP ``detail=`` kwargs (structlog fields, OCR result
  dicts, DB columns) are out of scope: they never reach a client.
* the shared helpers (``app.api.http_errors``): domain messages and
  raw error strings are preserved but credential-scrubbed, internal
  errors collapse to a generic detail with the scrubbed text logged
  server-side;
* real endpoints via TestClient + monkeypatched services raising
  credential-shaped exception text (domain 422/409/404, internal
  503, audio 409): no raw secret reaches the response body.

All credential-shaped strings below are synthetic fakes.
"""

from __future__ import annotations

import ast
import importlib
import logging
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.deps import get_current_user
from app.api.http_errors import (
    client_error_detail,
    internal_error_detail,
    scrubbed_client_text,
)
from app.api.v1.anti_cheat.router import get_flag_service
from app.api.v1.anti_cheat.router import router as anti_cheat_router
from app.api.v1.audio.router import router as audio_router
from app.api.v1.feed.router import router as feed_router
from app.api.v1.rundown.router import router as rundown_router
from app.api.v1.zone.router import router as zone_router
from app.core.security import TokenPayload
from app.dossiers.router import get_fight_service
from app.dossiers.router import router as dossiers_router
from app.services.rundown import RundownError
from app.services.zone import InvalidZoneStateError

pytestmark = pytest.mark.unit

# Module objects (the packages re-export ``router`` the APIRouter, so a
# plain ``from package import router`` would bind that, not the module).
audio_router_module = importlib.import_module("app.api.v1.audio.router")
feed_router_module = importlib.import_module("app.api.v1.feed.router")
rundown_router_module = importlib.import_module("app.api.v1.rundown.router")
zone_router_module = importlib.import_module("app.api.v1.zone.router")

_APP_ROOT = Path(__file__).resolve().parents[2] / "app"

_FAKE_PW = "ZZFAKEPWZZ"
_FAKE_URL_PW = "ZZFAKEURLPWZZ"
_FAKE_BEARER = "ZZFAKEBEARERZZ"
_FAKE_SK = "sk-ZZFAKESKZZ12345678"
_SECRET_TEXT = (
    f"boom password={_FAKE_PW} "
    f"postgres://fakeuser:{_FAKE_URL_PW}@db.invalid:5432/aegis "
    f"Authorization: Bearer {_FAKE_BEARER} key {_FAKE_SK}"
)
_SECRETS = (_FAKE_PW, _FAKE_URL_PW, _FAKE_BEARER, _FAKE_SK)


def _assert_no_secrets(text: str) -> None:
    for secret in _SECRETS:
        assert secret not in text


# ── AST guard: allowlist shape + exception taint ─────────────────────
#
# A detail expression is allowed only in these shapes:
#   * a constant;
#   * a http_errors helper call (client_error_detail /
#     internal_error_detail / scrubbed_client_text) whose keyword
#     values (fallback/context) are constants — the positional input
#     is what the helper scrubs, so it may be raw;
#   * a dict/list/tuple/set of allowed shapes (dict values may also
#     be a structured ``exc.<attr>`` field other than ``args`` —
#     e.g. replay's ``exc.gate`` dict of booleans/blocked-by names,
#     operator-facing by design; the message beside it is scrubbed;
#     Phase 46 F: or a provably non-text structured field — ``len()``
#     of a non-tainted value, an ``enumerate`` index, or an own-id
#     ``<obj>.event_id``/``*_id`` attribute of a non-tainted object,
#     e.g. the feed-ingest partial-failure 503 returning the ids the
#     client itself supplied so it can retry only the remainder);
#   * an f-string / ``+`` concatenation / conditional of allowed
#     shapes, provided no exception-tainted name appears in it and
#     it contains no str()/repr()/format()/.get("error")-style call
#     (own-id echoes like f"Unknown flag {flag_id!r}." stay legal:
#     that is the caller's own input echoed back to the caller);
#   * a name whose every assignment in scope is an allowed shape
#     (module constants, local constant/helper assignments).
# Taint: names bound by ``except ... as name`` plus anything assigned
# from a tainted expression (str(exc), f"{exc}", repr(exc),
# exc.args[0], another alias, ...) — helper/scrubber call results
# are clean. Taint is conservative: reassigning a tainted name to a
# constant does not clear it within the function.

_HELPERS = {"client_error_detail", "internal_error_detail", "scrubbed_client_text"}
_SCRUB_CALLS = _HELPERS | {"scrub_db_error_text"}
_BANNED_TEXT_CALLS = {"str", "repr", "format"}


def _call_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name):
            return node.func.id
        if isinstance(node.func, ast.Attribute):
            return node.func.attr
    return None


def _contains_taint(node: ast.AST, tainted: set[str]) -> bool:
    """True if *node* references a tainted name outside a scrub call."""
    if _call_name(node) in _SCRUB_CALLS:
        return False
    if isinstance(node, ast.Name):
        return node.id in tainted
    return any(
        _contains_taint(child, tainted) for child in ast.iter_child_nodes(node)
    )


class _Scope:
    """Assignments + taint for one module/function body."""

    def __init__(self, body: list[ast.stmt], parent: "_Scope | None" = None):
        self.parent = parent
        self.assignments: dict[str, list[ast.AST | None]] = {}
        self.except_names: set[str] = set()
        self.enumerate_index_names: set[str] = set()
        self.calls: list[ast.Call] = []
        for stmt in body:
            self._collect(stmt)
        self.tainted = set(self.except_names)
        changed = True
        while changed:
            changed = False
            for name, values in self.assignments.items():
                if name in self.tainted:
                    continue
                if any(
                    value is not None and _contains_taint(value, self.tainted)
                    for value in values
                ):
                    self.tainted.add(name)
                    changed = True

    def _bind(self, target: ast.AST, value: ast.AST | None) -> None:
        if isinstance(target, ast.Name):
            self.assignments.setdefault(target.id, []).append(value)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                self._bind(elt, None)  # unpacked: unverifiable

    def _collect(self, node: ast.AST) -> None:
        # Nested function/class bodies are their own scopes.
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
        ):
            return
        if isinstance(node, ast.ExceptHandler) and node.name:
            self.except_names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                self._bind(target, node.value)
        elif isinstance(node, ast.AnnAssign):
            self._bind(node.target, node.value)
        elif isinstance(node, ast.AugAssign):
            self._bind(node.target, node.value)
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            self._bind(node.target, None)
            # ``for index, item in enumerate(...)``: index is an int
            # the interpreter produced, never exception/client text.
            if (
                isinstance(node.target, (ast.Tuple, ast.List))
                and node.target.elts
                and isinstance(node.target.elts[0], ast.Name)
                and isinstance(node.iter, ast.Call)
                and _call_name(node.iter) == "enumerate"
            ):
                self.enumerate_index_names.add(node.target.elts[0].id)
        elif isinstance(node, ast.withitem) and node.optional_vars is not None:
            self._bind(node.optional_vars, None)
        elif isinstance(node, ast.NamedExpr):
            self._bind(node.target, node.value)
        if isinstance(node, ast.Call):
            self.calls.append(node)
        for child in ast.iter_child_nodes(node):
            self._collect(child)

    def lookup(self, name: str) -> list[ast.AST | None] | None:
        if name in self.assignments:
            return self.assignments[name]
        if self.parent is not None:
            return self.parent.lookup(name)
        return None

    def is_tainted(self, name: str) -> bool:
        if name in self.tainted:
            return True
        return self.parent is not None and self.parent.is_tainted(name)

    def is_enumerate_index(self, name: str) -> bool:
        if name in self.enumerate_index_names:
            return True
        return self.parent is not None and self.parent.is_enumerate_index(name)

    def tainted_names(self) -> set[str]:
        names = set(self.tainted)
        if self.parent is not None:
            names |= self.parent.tainted_names()
        return names


def _text_safe(node: ast.AST, scope: _Scope) -> bool:
    """F-string/concatenation content: no taint, no raw-text calls."""
    if _contains_taint(node, scope.tainted_names()):
        return False
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            name = _call_name(sub)
            if name in _BANNED_TEXT_CALLS or name == "get":
                return False
        elif isinstance(sub, ast.Subscript) and isinstance(
            sub.slice, ast.Constant
        ):
            if sub.slice.value in ("error", "detail"):
                return False
    return True


def _constantish(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.IfExp):
        return _constantish(node.body) and _constantish(node.orelse)
    return False


def _structured_safe(node: ast.AST, scope: _Scope) -> bool:
    """Dict value that provably cannot carry exception text (46 F).

    ``len(<non-tainted>)`` is an int; an enumerate index is an int;
    ``<non-tainted>.event_id``/``*_id`` is an own-id echo (the same
    principle that already allows f"Unknown flag {flag_id!r}.").
    ``result.error`` and ``len(str(exc))`` stay
    banned — see the synthetic controls below.
    """
    if isinstance(node, ast.Call) and _call_name(node) == "len":
        return (
            len(node.args) == 1
            and not node.keywords
            and _text_safe(node.args[0], scope)
        )
    if isinstance(node, ast.Name):
        # QA fix: an enumerate index that is REASSIGNED anywhere in
        # the scope (index = secret) is no longer provably an int.
        values = scope.lookup(node.id)
        return (
            scope.is_enumerate_index(node.id)
            and not scope.is_tainted(node.id)
            and bool(values)
            and all(value is None for value in values)
        )
    if isinstance(node, ast.Attribute):
        # QA fix: only the client-supplied event_id echo is allowed;
        # an arbitrary *_id attribute (result.secret_id) proves
        # nothing about its contents.
        return (
            node.attr == "event_id"
            and isinstance(node.value, ast.Name)
            and not scope.is_tainted(node.value.id)
        )
    return False


def _allowed(node: ast.AST, scope: _Scope, seen: frozenset[str] = frozenset()) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.JoinedStr):
        return _text_safe(node, scope)
    if isinstance(node, ast.Call):
        name = _call_name(node)
        if name in _HELPERS:
            # Positional input is scrubbed by the helper; keyword
            # values reach the client/log verbatim, so constants only.
            return all(
                keyword.arg is not None and _constantish(keyword.value)
                for keyword in node.keywords
            )
        if (
            name == "join"
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Constant)
        ):
            return all(_text_safe(arg, scope) for arg in node.args)
        return False
    if isinstance(node, ast.Dict):
        return all(
            isinstance(key, ast.Constant)
            and (
                _allowed(value, scope, seen)
                or _structured_safe(value, scope)
                or (
                    # Structured domain field (replay exc.gate), not
                    # exception text; exc.args stays banned.
                    isinstance(value, ast.Attribute)
                    and value.attr != "args"
                    and isinstance(value.value, ast.Name)
                    and scope.is_tainted(value.value.id)
                )
            )
            for key, value in zip(node.keys, node.values)
        )
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return all(_allowed(elt, scope, seen) for elt in node.elts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _allowed(node.left, scope, seen) and _allowed(
            node.right, scope, seen
        )
    if isinstance(node, ast.IfExp):
        return _allowed(node.body, scope, seen) and _allowed(
            node.orelse, scope, seen
        )
    if isinstance(node, ast.Name):
        if scope.is_tainted(node.id) or node.id in seen:
            return False
        values = scope.lookup(node.id)
        if not values:
            return False  # parameter/import/unknown: unverifiable
        return all(
            value is not None and _allowed(value, scope, seen | {node.id})
            for value in values
        )
    return False


def _detail_violations(tree: ast.Module, label: str) -> tuple[list[str], int]:
    """(violations, HTTPException detail sites) for one parsed module."""
    module_scope = _Scope(tree.body)
    scopes = [module_scope]
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scopes.append(_Scope(node.body, parent=module_scope))
    violations: list[str] = []
    sites = 0
    for scope in scopes:
        for call in scope.calls:
            name = _call_name(call)
            if name is None or not name.endswith("HTTPException"):
                continue
            details: list[ast.AST] = []
            for keyword in call.keywords:
                if keyword.arg == "detail":
                    details.append(keyword.value)
                elif keyword.arg is None:
                    violations.append(
                        f"{label}:{call.lineno}: HTTPException(**...) "
                        "detail is unverifiable"
                    )
            if len(call.args) >= 2:
                details.append(call.args[1])
            for detail in details:
                sites += 1
                if not _allowed(detail, scope):
                    violations.append(
                        f"{label}:{detail.lineno}: detail="
                        f"{ast.unparse(detail)[:100]!r} is not an "
                        "allowed (constant/helper/own-id) shape"
                    )
    return violations, sites


def test_http_exception_detail_shapes_in_backend_app():
    paths = sorted(_APP_ROOT.rglob("*.py"))
    assert len(paths) > 100, f"only scanned {len(paths)} files"
    violations: list[str] = []
    sites = 0
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        found, count = _detail_violations(
            tree, str(path.relative_to(_APP_ROOT))
        )
        violations.extend(found)
        sites += count
    assert sites > 100, f"only found {sites} HTTPException detail sites"
    assert violations == []


# Synthetic controls: the guard must catch every raw-text form and
# pass every legit form. (Sources are parsed, never executed.)

_BANNED_SOURCES = [
    # alias of str(exc) — the Phase 43 QA rundown/anti-cheat leak
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    message = str(exc)\n"
    "    raise HTTPException(status_code=422, detail=message)\n",
    # f-string interpolation of the exception, every common name
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    raise HTTPException(status_code=422, detail=f'bad: {exc}')\n",
    "try:\n    pass\nexcept ValueError as e:\n"
    "    raise HTTPException(status_code=422, detail=f'bad: {e}')\n",
    "try:\n    pass\nexcept ValueError as err:\n"
    "    raise HTTPException(status_code=422, detail=f'bad: {err!r}')\n",
    # dict-wrapped raw text
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    raise HTTPException(status_code=422, detail={'message': f'{exc}'})\n",
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    raise HTTPException(status_code=422, detail={'message': str(exc)})\n",
    # exc.args / repr / direct str
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    raise HTTPException(status_code=422, detail=exc.args[0])\n",
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    raise HTTPException(status_code=422, detail={'m': exc.args[0]})\n",
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    raise HTTPException(status_code=422, detail=repr(exc))\n",
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    raise HTTPException(status_code=422, detail=str(exc))\n",
    # variables assigned from raw-text forms, incl. chained alias
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    message = f'bad: {exc}'\n"
    "    raise HTTPException(status_code=422, detail=message)\n",
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    message = repr(exc)\n"
    "    raise HTTPException(status_code=422, detail=message)\n",
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    message = exc.args[0]\n"
    "    raise HTTPException(status_code=422, detail=message)\n",
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    message = str(exc)\n    other = message\n"
    "    raise HTTPException(status_code=422, detail=other)\n",
    # raw error dict access — the Phase 43 QA audio leak and kin
    "raise HTTPException(status_code=409, detail=result.get('error', 'x'))\n",
    "raise HTTPException(status_code=409, detail=result['error'])\n",
    "raise HTTPException(status_code=409, detail=f\"{result.get('error')}\")\n",
    # unverifiable name / positional detail / % and .format forms
    "def f(message):\n"
    "    raise HTTPException(status_code=422, detail=message)\n",
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    raise HTTPException(422, str(exc))\n",
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    raise HTTPException(status_code=422, detail='bad: %s' % exc)\n",
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    raise HTTPException(status_code=422, detail='bad: {}'.format(exc))\n",
    # structured dict fields that DO carry text stay banned (46 F)
    "raise HTTPException(status_code=503, detail={'m': result.error})\n",
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    raise HTTPException(status_code=503, detail={'n': len(str(exc))})\n",
    "def f(index):\n"
    "    raise HTTPException(status_code=503, detail={'i': index})\n",
    # helper with a tainted fallback still leaks
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    raise HTTPException(status_code=422, "
    "detail=client_error_detail(exc, fallback=f'{exc}'))\n",
]

_ALLOWED_SOURCES = [
    "raise HTTPException(status_code=404, detail='Not found.')\n",
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    raise HTTPException(status_code=422, "
    "detail=client_error_detail(exc, fallback='Invalid.'))\n",
    "raise HTTPException(status_code=409, "
    "detail=scrubbed_client_text(result.get('error'), fallback='No.'))\n",
    # own-id f-string (caller's own input echoed back)
    "raise HTTPException(status_code=404, "
    "detail=f'Unknown flag {flag_id!r}.')\n",
    # dict: scrubbed message + structured gate field
    "try:\n    pass\nexcept ValueError as exc:\n"
    "    raise HTTPException(status_code=409, detail={"
    "'message': client_error_detail(exc, fallback='Refused.'), "
    "'gate': exc.gate})\n",
    # module constant / local constant / local helper assignment
    "_DETAIL = 'Deprecated.'\n"
    "raise HTTPException(status_code=410, detail=_DETAIL)\n",
    "def f():\n    message = 'Invalid.'\n"
    "    raise HTTPException(status_code=422, detail=message)\n",
    "def f():\n    try:\n        pass\n    except ValueError as exc:\n"
    "        message = client_error_detail(exc, fallback='Invalid.')\n"
    "        raise HTTPException(status_code=422, detail=message)\n",
    # raw message used only for status branching (the fixed pattern)
    "def f():\n    try:\n        pass\n    except ValueError as exc:\n"
    "        message = str(exc)\n"
    "        code = 409 if 'already' in message else 422\n"
    "        raise HTTPException(status_code=code, "
    "detail=client_error_detail(exc, fallback='Invalid.'))\n",
    # Phase 46 F partial-failure shape: scrubbed message + len() +
    # own event_ids list + enumerate index + client-supplied event_id
    "def f(events):\n    event_ids = []\n"
    "    for index, event in enumerate(events):\n"
    "        try:\n            pass\n"
    "        except RuntimeError as e:\n"
    "            raise HTTPException(status_code=503, detail={"
    "'message': internal_error_detail(e, fallback='Down.', context='ingest'), "
    "'ingested': len(event_ids), 'event_ids': event_ids, "
    "'failed_index': index, 'failed_event_id': event.event_id})\n",
    # conditional constants, f-string + join, join inside f-string
    "raise HTTPException(status_code=401, "
    "detail='A.' if configured() else 'B.')\n",
    "raise HTTPException(status_code=422, "
    "detail=f\"Unknown mode '{mode}'. Valid: \" + ', '.join(modes))\n",
    "raise HTTPException(status_code=422, "
    "detail=f\"kind must be one of {', '.join(KINDS)}.\")\n",
]


@pytest.mark.parametrize("source", _BANNED_SOURCES)
def test_guard_catches_raw_detail_forms(source):
    violations, sites = _detail_violations(ast.parse(source), "<synthetic>")
    assert sites == 1
    assert violations != []


@pytest.mark.parametrize("source", _ALLOWED_SOURCES)
def test_guard_passes_legit_detail_forms(source):
    violations, sites = _detail_violations(ast.parse(source), "<synthetic>")
    assert sites == 1
    assert violations == []


# ── helper ───────────────────────────────────────────────────────────


def test_client_error_detail_preserves_domain_message_scrubbed():
    detail = client_error_detail(
        RundownError(f"Segment title rejected: {_SECRET_TEXT}"),
        fallback="Invalid rundown segment.",
    )
    assert detail.startswith("Segment title rejected:")
    assert "<redacted>" in detail
    _assert_no_secrets(detail)


@pytest.mark.parametrize(
    "text",
    [
        f"password={_FAKE_PW}",
        f"postgres://fakeuser:{_FAKE_URL_PW}@db.invalid/aegis",
        f"Bearer {_FAKE_BEARER}",
        _FAKE_SK,
    ],
)
def test_client_error_detail_redacts_each_credential_shape(text):
    detail = client_error_detail(ValueError(text), fallback="Invalid.")
    _assert_no_secrets(detail)


def test_client_error_detail_empty_message_uses_fallback():
    assert (
        client_error_detail(ValueError(""), fallback="Invalid thing.")
        == "Invalid thing."
    )
    assert (
        client_error_detail(ValueError("   "), fallback="Invalid thing.")
        == "Invalid thing."
    )


def test_client_error_detail_caps_length():
    detail = client_error_detail(
        ValueError("x" * 5000), fallback="Invalid."
    )
    assert len(detail) < 600
    assert detail.endswith("…[truncated]")


def test_internal_error_detail_generic_and_logs_scrubbed(caplog):
    with caplog.at_level(logging.WARNING, logger="app.api.http_errors"):
        detail = internal_error_detail(
            RuntimeError(_SECRET_TEXT),
            fallback="Feed ingest unavailable.",
            context="feed ingest",
        )
    assert detail == "Feed ingest unavailable."
    _assert_no_secrets(detail)
    # Operators keep a scrubbed diagnostic server-side.
    assert "feed ingest failed" in caplog.text
    assert "<redacted>" in caplog.text
    _assert_no_secrets(caplog.text)


# ── real endpoints ───────────────────────────────────────────────────


def _client(*routers, role: str = "operator") -> TestClient:
    app = FastAPI()
    for router in routers:
        app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: TokenPayload(
        user_id="u-operator", username="operator-user", role=role
    )
    return TestClient(app)


def test_rundown_domain_error_detail_scrubbed(monkeypatch):
    async def _raise(**_kwargs):
        raise RundownError(f"Segment rejected: {_SECRET_TEXT}")

    monkeypatch.setattr(
        rundown_router_module.rundown_service, "add_segment", _raise
    )
    resp = _client(rundown_router).post(
        "/api/v1/rundown/segments",
        json={"title": "Map 2", "planned_duration_s": 600},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"].startswith("Segment rejected:")
    _assert_no_secrets(resp.text)


def test_zone_domain_error_detail_scrubbed(monkeypatch):
    async def _raise(**_kwargs):
        raise InvalidZoneStateError(f"Cannot advance: {_SECRET_TEXT}")

    monkeypatch.setattr(zone_router_module.zone_service, "advance", _raise)
    resp = _client(zone_router).post("/api/v1/zone/advance")
    assert resp.status_code == 409
    assert resp.json()["detail"].startswith("Cannot advance:")
    _assert_no_secrets(resp.text)


def test_feed_vision_internal_error_detail_generic(monkeypatch):
    class _Adapter:
        async def connect(self, match_id=None):
            raise RuntimeError(_SECRET_TEXT)

    monkeypatch.setattr(
        feed_router_module, "_vision_adapter", lambda: _Adapter()
    )
    resp = _client(feed_router).post("/api/v1/feed/vision/start", json={})
    assert resp.status_code == 503
    assert resp.json()["detail"] == "Vision capture unavailable."
    _assert_no_secrets(resp.text)


def test_dossiers_key_error_detail_scrubbed():
    class _Service:
        async def ingest(self, _payload):
            raise KeyError(f"match not found: {_SECRET_TEXT}")

    app = FastAPI()
    app.include_router(dossiers_router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: TokenPayload(
        user_id="u-operator", username="operator-user", role="operator"
    )
    app.dependency_overrides[get_fight_service] = lambda: _Service()
    resp = TestClient(app).post(
        "/api/v1/dossiers/ingest/fight",
        json={
            "match_id": "m-1",
            "start_timestamp_ms": 0,
            "team_ids": ["t-1"],
        },
    )
    assert resp.status_code == 404
    assert "match not found:" in resp.json()["detail"]
    _assert_no_secrets(resp.text)


# ── helper: credential shapes (Phase 43 QA item 7) ───────────────────

_FAKE_JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiJmYWtlLXVzZXIifQ"
    ".ZZFAKESIGNATUREZZ"
)


@pytest.mark.parametrize(
    "text,leaks",
    [
        # quoted password with spaces: whole value, tail included
        ('password="alpha beta gamma" tail', ("alpha", "beta", "gamma")),
        ("password='alpha beta gamma' tail", ("alpha", "beta", "gamma")),
        # *_URL assignment: the whole URL goes, not just userinfo
        (
            f"DATABASE_URL=postgres://fakeuser:{_FAKE_URL_PW}@db.invalid/aegis",
            (_FAKE_URL_PW, "db.invalid"),
        ),
        (
            f'DATABASE_URL="postgres://fakeuser:{_FAKE_URL_PW}@db.invalid/aegis"',
            (_FAKE_URL_PW, "db.invalid"),
        ),
        # JWT shape, bare and after a credential key
        (f"token {_FAKE_JWT} end", (_FAKE_JWT, "ZZFAKESIGNATUREZZ")),
        (f"auth_token={_FAKE_JWT}", (_FAKE_JWT, "ZZFAKESIGNATUREZZ")),
    ],
)
def test_helpers_redact_credential_shapes(text, leaks):
    for detail in (
        client_error_detail(ValueError(text), fallback="Invalid."),
        scrubbed_client_text(text, fallback="Invalid."),
    ):
        for leak in leaks:
            assert leak not in detail
        assert "<redacted" in detail  # <redacted> or <redacted-token>


def test_scrubbed_client_text_fallback_and_cap():
    assert scrubbed_client_text(None, fallback="No.") == "No."
    assert scrubbed_client_text("", fallback="No.") == "No."
    assert scrubbed_client_text("   ", fallback="No.") == "No."
    detail = scrubbed_client_text("x" * 5000, fallback="No.")
    assert len(detail) < 600
    assert detail.endswith("…[truncated]")
    # Operator-useful text survives scrubbing.
    assert (
        scrubbed_client_text(
            "scrcpy exited immediately (rc=1). device offline",
            fallback="No.",
        )
        == "scrcpy exited immediately (rc=1). device offline"
    )


# ── real endpoints: Phase 43 QA alias / raw-error sites ──────────────


@pytest.mark.parametrize(
    "message,code",
    [
        (f"No rundown segment 's1': {_SECRET_TEXT}", 404),
        (f"Segment title rejected: {_SECRET_TEXT}", 422),
    ],
)
def test_rundown_patch_domain_error_detail_scrubbed(monkeypatch, message, code):
    async def _raise(*_args, **_kwargs):
        raise RundownError(message)

    monkeypatch.setattr(
        rundown_router_module.rundown_service, "update_segment", _raise
    )
    resp = _client(rundown_router).patch(
        "/api/v1/rundown/segments/s1", json={"title": "Map 2"}
    )
    assert resp.status_code == code
    _assert_no_secrets(resp.text)


@pytest.mark.parametrize(
    "message,code",
    [
        (f"flag already reviewed: {_SECRET_TEXT}", 409),
        (f"unknown review action: {_SECRET_TEXT}", 422),
    ],
)
def test_anti_cheat_review_error_detail_scrubbed(monkeypatch, message, code):
    class _Service:
        async def review(self, _flag_id, *, action, reviewer):
            raise ValueError(message)

    app = FastAPI()
    app.include_router(anti_cheat_router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: TokenPayload(
        user_id="u-admin", username="admin-user", role="admin"
    )
    app.dependency_overrides[get_flag_service] = lambda: _Service()
    resp = TestClient(app).post(
        "/api/v1/anti-cheat/flags/f1/review", json={"action": "confirm"}
    )
    assert resp.status_code == code
    _assert_no_secrets(resp.text)


def test_audio_game_start_raw_error_detail_scrubbed(monkeypatch):
    class _Capture:
        def start_scrcpy(self):
            return {
                "recording": False,
                "route": "none",
                "error": f"scrcpy exited immediately (rc=1). {_SECRET_TEXT}",
            }

    monkeypatch.setattr(
        audio_router_module, "get_game_audio_capture", lambda: _Capture()
    )
    resp = _client(audio_router).post("/api/v1/audio/game/start")
    assert resp.status_code == 409
    assert resp.json()["detail"].startswith("scrcpy exited immediately")
    _assert_no_secrets(resp.text)


def test_audio_game_start_missing_error_uses_fallback(monkeypatch):
    class _Capture:
        def start_scrcpy(self):
            return {"recording": False, "route": "none"}

    monkeypatch.setattr(
        audio_router_module, "get_game_audio_capture", lambda: _Capture()
    )
    resp = _client(audio_router).post("/api/v1/audio/game/start")
    assert resp.status_code == 409
    assert resp.json()["detail"] == "Cannot start game audio capture."


def test_game_audio_stderr_tail_scrubbed_at_producer(monkeypatch, tmp_path):
    """scrcpy stderr tail is scrubbed where _last_error is built, so
    the log line, the returned error dict, and status()["last_error"]
    all carry only the redacted form."""
    game_audio = importlib.import_module("app.audio.game_audio")

    class _Proc:
        def poll(self):
            return 1

        def communicate(self, timeout=None):
            return "", f"scrcpy: auth failed {_SECRET_TEXT}"

    capture = game_audio.GameAudioCapture(audio_dir=tmp_path)
    monkeypatch.setattr(
        capture, "probe", lambda: {"scrcpy_route_possible": True, "notes": []}
    )
    monkeypatch.setattr(game_audio.subprocess, "Popen", lambda *a, **k: _Proc())
    monkeypatch.setattr(game_audio.time, "sleep", lambda _s: None)
    result = capture.start_scrcpy()
    assert result["recording"] is False
    assert result["error"].startswith("scrcpy exited immediately (rc=1).")
    _assert_no_secrets(result["error"])
    _assert_no_secrets(capture._last_error)
