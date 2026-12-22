"""Phase 43 Batch B: bare exception f-string scrub guard.

Phase 42's guard (``test_phase42_b1_scrub_sweep.py``) covers the files
that batch owned, for both bare ``{e}``/``{exc}``/``{err}`` f-string
interpolations and ``str(e)``-style calls. This guard extends the
f-string half of that pattern to **every** module under ``backend/app``
after Batch B scrubbed the remaining 84 bare sites (vision 42, ml 20,
utils 12, agents 6, services 3, ai 1) through
``app.db.error_scrub.scrub_db_error_text``: a raw exception interpolated
into an f-string can embed a credential (connection URL, API key) in a
log line, a returned warning/error string, or a raised message, so the
bare form must not come back anywhere.

Scope note: ``str(e)`` outside/inside f-strings is deliberately NOT
asserted here — Phase 42 asserts it for its owned files, and the
remaining ``str(...)`` sites are owned by other sweeps. This guard
asserts exactly the bare-``FormattedValue`` shape Batch B eliminated,
plus (extending the Phase 42 import check to all of ``app``) that every
file calling a scrub helper actually imports it — the Phase 42
renderer NameError must not recur in the newly scrubbed files.

The allowlist is empty by design: every one of the 84 sites was an
emission channel (log, stderr print, returned warning list, or raised
message), so none qualified for an exemption. Adding an entry requires
a ``(relative path, line)`` key and a justification proving the string
is never emitted.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_APP_DIR = Path(__file__).resolve().parents[2] / "app"

_EXC_NAMES = {"e", "exc", "err"}

# (path relative to backend/app, line) -> justification. Empty: see
# module docstring. An entry here is a claim the interpolated string is
# provably never logged, returned, printed, or raised.
_ALLOWLIST: dict[tuple[str, int], str] = {}


def _bare_sites(source: str, rel: str) -> list[str]:
    """Bare ``{e}``/``{exc}``/``{err}`` f-string sites in *source*.

    A site is an ``ast.FormattedValue`` (i.e. inside a ``JoinedStr``)
    whose value is exactly the name ``e``, ``exc``, or ``err`` — with
    or without a conversion (``{e!r}``) or format spec (``{e:>10}``),
    since both still emit the raw exception text. Wrapped forms such
    as ``{scrub_db_error_text(e)}`` have a ``Call`` value, not a
    ``Name``, and pass.
    """
    tree = ast.parse(source, filename=rel)
    offenders = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.FormattedValue)
            and isinstance(node.value, ast.Name)
            and node.value.id in _EXC_NAMES
            and (rel, node.lineno) not in _ALLOWLIST
        ):
            offenders.append(f"{rel}:{node.lineno} bare {{{node.value.id}}}")
    return offenders


def test_no_bare_exception_fstring_sites_in_app_ast():
    files = sorted(_APP_DIR.rglob("*.py"))
    # Sanity: a wrong _APP_DIR must fail loudly, not pass vacuously.
    assert len(files) > 100, f"only {len(files)} files under {_APP_DIR}"
    offenders = []
    for path in files:
        rel = path.relative_to(_APP_DIR).as_posix()
        offenders.extend(
            _bare_sites(path.read_text(encoding="utf-8"), rel)
        )
    assert not offenders, (
        "bare exception f-string sites regressed; wrap with "
        "scrub_db_error_text(...) from app.db.error_scrub:\n"
        + "\n".join(offenders)
    )


def test_allowlist_entries_still_exist():
    # A stale allowlist entry would silently exempt a future site that
    # happens to land on the same line. With an empty allowlist this is
    # trivially true; it guards the day someone adds an entry.
    for (rel, lineno), justification in _ALLOWLIST.items():
        assert justification.strip(), f"{rel}:{lineno} has no justification"
        source = (_APP_DIR / rel).read_text(encoding="utf-8")
        tree = ast.parse(source, filename=rel)
        assert any(
            isinstance(node, ast.FormattedValue)
            and isinstance(node.value, ast.Name)
            and node.value.id in _EXC_NAMES
            and node.lineno == lineno
            for node in ast.walk(tree)
        ), f"stale allowlist entry {rel}:{lineno}"


def test_every_scrub_helper_call_is_imported_ast():
    # Phase 42 pattern, extended from its owned files to all of app:
    # renderer.py once called scrub_db_error_text with no import and
    # NameError'd on the error path. Batch B added this import to 38
    # files; none of them (or any other) may call it unimported.
    helpers = {"scrub_db_error_text", "scrubbed_exception"}
    offenders = []
    for path in sorted(_APP_DIR.rglob("*.py")):
        rel = path.relative_to(_APP_DIR).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        imported: set[str] = set()
        called: set[str] = set()
        defined: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    imported.add(alias.asname or alias.name)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                if node.func.id in helpers:
                    called.add(node.func.id)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                defined.add(node.name)
        for name in sorted(called - imported - defined):
            offenders.append(f"{rel}: calls {name} without importing it")
    assert not offenders, "\n".join(offenders)


# ── synthetic snippets: the guard itself ─────────────────────────────


@pytest.mark.parametrize(
    "source",
    [
        'log.error(f"failed: {e}")',
        'log.error(f"failed: {exc}")',
        'log.error(f"failed: {err}")',
        'log.error(f"failed: {e!r}")',  # conversion still emits raw text
        'log.error(f"failed: {exc:>40}")',  # format spec likewise
        'msg = f"outer {f\'inner {e}\'}"',  # nested f-string
        'warnings.append(f"unavailable ({e}); shown as 0")',
        'raise RuntimeError(f"boom: {err}") from err',
        'print(f"ERROR: {exc}", file=sys.stderr)',
    ],
)
def test_guard_catches_bare_sites(source):
    assert _bare_sites(source, "synthetic.py"), source


@pytest.mark.parametrize(
    "source",
    [
        'log.error(f"failed: {scrub_db_error_text(e)}")',
        'log.error(f"failed: {scrub_db_error_text(exc)}")',
        'raise RuntimeError(f"boom: {scrub_db_error_text(err)}") '
        "from scrubbed_exception(err)",
        'log.error(f"failed: {error}")',  # not an exception-name shape
        'log.error(f"failed: {e.__class__.__name__}")',
        'log.error("failed: {e}")',  # plain string, not an f-string
        'log.error(f"literal {{e}} braces")',  # escaped braces
        'log.error("failed", error=scrub_db_error_text(e))',
    ],
)
def test_guard_passes_scrubbed_and_benign_sites(source):
    assert _bare_sites(source, "synthetic.py") == [], source


def test_guard_reports_file_and_line():
    source = "x = 1\nlog.error(f'failed: {e}')\n"
    assert _bare_sites(source, "vision/example.py") == [
        "vision/example.py:2 bare {e}"
    ]


# ── behavioural proof on a representative Batch B site ───────────────


def test_file_utils_read_failure_log_scrubs(monkeypatch):
    # utils/file_utils.py was a Batch B file (5 sites). A credential
    # shaped OS error must not reach the log verbatim.
    from structlog.testing import capture_logs

    import app.utils.file_utils as file_utils_mod

    fake_a = "ZZFAKEALPHAZZ"
    fake_b = "ZZFAKEBETAZZ"

    def boom(*args, **kwargs):
        raise OSError(f'open failed password="{fake_a} {fake_b}"')

    monkeypatch.setattr(file_utils_mod, "open", boom, raising=False)
    with capture_logs() as logs:
        result = file_utils_mod.FileUtils.safe_read("/nonexistent/x.txt")
    assert result is None  # honest default unchanged
    assert fake_a not in repr(logs)
    assert fake_b not in repr(logs)
    assert any(
        "Failed to read file" in str(entry.get("event", "")) for entry in logs
    )
