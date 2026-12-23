"""Phase 44 Batch A: dummy/dead/placeholder sweep guard.

The sweep (see workspace drafts/phase44-batchA-hits.md) classified every
TODO/FIXME, pass-only body, NotImplementedError, mock/fake/dummy hit and
unused import in ``backend/app`` + ``frontend``. Real defects in Batch A
scope were: 18 unused imports in non-``__init__`` modules, 5 unused
frontend imports/dead state, an unlabelled dormant standalone script
(``app/live_production_integration.py`` — simulated teams + simulated
kill, previously titled "FULL PRODUCTION INTEGRATION"), and 5 re-export
``__init__.py`` files with no ``__all__`` (re-export intent implicit).

This guard locks in the backend half:

* no unused top-level imports in non-``__init__`` modules outside the
  dirs owned by the parallel Batch B worker (broadcast/vision/ml/api/
  core — 15 known report-only hits there at sweep time);
* the 5 fixed packages keep an explicit ``__all__``;
* ``live_production_integration.py`` keeps its DORMANT label, so its
  simulated data can never be mistaken for the live path.

``__init__.py`` re-exports are exempt from the unused-import check by
design (595 of 627 sweep hits were that pattern); ``__all__`` is the
honesty mechanism there. A name mentioned only in a docstring/comment
does not count as used.
"""

from __future__ import annotations

import ast
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "app"
BATCH_B_DIRS = {"broadcast", "vision", "ml", "api", "core"}


def _unused_imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported[(alias.asname or alias.name).split(".")[0]] = node.lineno
        elif isinstance(node, ast.ImportFrom) and node.module != "__future__":
            for alias in node.names:
                if alias.name != "*":
                    imported[alias.asname or alias.name] = node.lineno
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    # Attribute roots (e.g. ``os.path``) and annotation names are Name
    # nodes too, so the set above already covers them.
    return [
        f"{path.relative_to(APP)}:{line}: {name}"
        for name, line in sorted(imported.items(), key=lambda kv: kv[1])
        if name not in used
    ]


def test_no_unused_imports_in_batch_a_scope() -> None:
    offenders: list[str] = []
    for path in sorted(APP.rglob("*.py")):
        rel = path.relative_to(APP)
        if rel.parts[0] in BATCH_B_DIRS or path.name == "__init__.py":
            continue
        offenders.extend(_unused_imports(path))
    assert offenders == [], "unused imports:\n" + "\n".join(offenders)


def test_fixed_packages_declare_all() -> None:
    for rel in (
        "dossiers/__init__.py",
        "services/director_learning/__init__.py",
        "services/live_director/__init__.py",
        "services/vision_intelligence/__init__.py",
        "db/models/__init__.py",
    ):
        tree = ast.parse((APP / rel).read_text(encoding="utf-8"))
        assigned = {
            target.id
            for node in tree.body
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        assert "__all__" in assigned, f"{rel} lost its __all__"


def test_live_production_integration_labelled_dormant() -> None:
    text = (APP / "live_production_integration.py").read_text(encoding="utf-8")
    header = text[:2000]
    assert "DORMANT" in header
    assert "NOT the production path" in header
