# backend/tests/unit/test_phase41_3d_dormant_pruning.py
"""
Phase 41 Batch 3D — dormant/dead pruning guards.

- M-8: the superseded second-director stack (ObserverDirector,
  POVSelector, SafetyController, PlaybookManager) is KEPT for
  reference/tests by decision, but no production module under
  ``backend/app`` may import it. The only permitted package-level
  import is ``CinematicController`` (not part of the stack), which
  the dormant orchestrator constructs. Construction in the
  orchestrator is separately pinned by
  ``test_integrity_dormant_layer.py`` (H33).
- M-9: ContentPublisher never publishes — jobs are recorded as
  ``not_implemented``, pending is honestly zero, and the
  orchestrator does not construct it.
- L-16: XTTSTrainer carries its dormant/not-wired label and no
  hardcoded developer-machine path.
"""

import ast
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]
APP_ROOT = BACKEND_ROOT / "app"
OBSERVER_AGENTS_DIR = APP_ROOT / "agents" / "observer_agents"

SUPERSEDED_MODULES = {
    "director_ai",
    "pov_selector",
    "safety_controller",
    "playbook_manager",
}
SUPERSEDED_SYMBOLS = {
    "ObserverDirector",
    "POVSelector",
    "SafetyController",
    "PlaybookManager",
}


def _production_python_files():
    for path in sorted(APP_ROOT.rglob("*.py")):
        if OBSERVER_AGENTS_DIR in path.parents:
            continue  # the stack itself + its package __init__
        yield path


class TestM8SupersededDirectorStackGuard:
    def test_no_production_module_imports_superseded_stack(self):
        violations = []
        for path in _production_python_files():
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        parts = alias.name.split(".")
                        # NOTE: bare ``director_ai`` is NOT banned —
                        # ``app.intelligence.director_ai`` is a
                        # different, live module. Only the
                        # observer_agents stack is superseded.
                        if "observer_agents" in parts and (
                            parts[-1] in SUPERSEDED_MODULES
                            or parts[-1] == "observer_agents"
                        ):
                            violations.append(
                                f"{path.relative_to(BACKEND_ROOT)}:"
                                f"{node.lineno} import {alias.name}"
                            )
                elif isinstance(node, ast.ImportFrom):
                    module = node.module or ""
                    parts = module.split(".")
                    imported = {alias.name for alias in node.names}
                    if "observer_agents" in parts and (
                        parts[-1] in SUPERSEDED_MODULES
                    ):
                        violations.append(
                            f"{path.relative_to(BACKEND_ROOT)}:"
                            f"{node.lineno} from {module} import ..."
                        )
                    elif parts[-1] == "observer_agents":
                        # Only CinematicController may cross this
                        # boundary; it is not part of the stack.
                        bad = imported - {"CinematicController"}
                        if bad:
                            violations.append(
                                f"{path.relative_to(BACKEND_ROOT)}:"
                                f"{node.lineno} from {module} import "
                                f"{sorted(bad)}"
                            )
                    bad_symbols = imported & SUPERSEDED_SYMBOLS
                    if bad_symbols and "observer_agents" in parts:
                        violations.append(
                            f"{path.relative_to(BACKEND_ROOT)}:"
                            f"{node.lineno} imports superseded "
                            f"{sorted(bad_symbols)}"
                        )
        assert violations == [], (
            "production code imports the superseded second-director "
            f"stack (M-8): {violations}"
        )

    def test_superseded_modules_carry_honest_labelling(self):
        for name in sorted(SUPERSEDED_MODULES):
            text = (OBSERVER_AGENTS_DIR / f"{name}.py").read_text(
                encoding="utf-8"
            )
            assert "SUPERSEDED" in text[:2000], name
            assert "live_director" in text[:2000], name
        package_init = (OBSERVER_AGENTS_DIR / "__init__.py").read_text(
            encoding="utf-8"
        )
        assert "SUPERSEDED STACK" in package_init
        assert "CinematicController is NOT part of the superseded stack" in (
            package_init
        )


class TestM9ContentPublisherHonesty:
    def _publisher(self):
        from app.agents.base_agent import AgentConfig
        from app.agents.highlight_agents.content_publisher import (
            ContentPublisher,
        )
        from app.core.event_bus import EventBus

        return ContentPublisher(
            AgentConfig(
                agent_id="content_publisher",
                agent_type="content_publisher",
            ),
            EventBus(),
        )

    def test_queue_publish_records_not_implemented_never_published(self):
        from app.agents.highlight_agents.content_publisher import (
            Platform,
            PublishStatus,
        )

        publisher = self._publisher()
        job_ids = publisher.queue_publish(
            {"clip_id": "clip1234", "title": "Ace", "duration_seconds": 30},
            [Platform.YOUTUBE_SHORTS, Platform.TIKTOK],
            scheduled_at=1234567890.0,
        )
        assert len(job_ids) == 2
        for job_id in job_ids:
            job = publisher.jobs[job_id]
            assert job.status is PublishStatus.NOT_IMPLEMENTED
            assert job.published_at is None
        # Nothing is pending, because nothing will ever be sent.
        assert publisher.get_pending_jobs() == []
        assert publisher.get_stats()["pending_jobs"] == 0

    def test_publish_best_to_all_also_never_publishes(self):
        from app.agents.highlight_agents.content_publisher import (
            PublishStatus,
        )

        publisher = self._publisher()
        job_ids = publisher.publish_best_to_all(
            {
                "clip_id": "clip5678",
                "title": "Clutch",
                "duration_seconds": 30,
                "excitement_score": 95,
                "platform_suitability": {"youtube_shorts": 90},
            }
        )
        assert job_ids
        assert all(
            publisher.jobs[j].status is PublishStatus.NOT_IMPLEMENTED
            for j in job_ids
        )

    def test_orchestrator_does_not_construct_content_publisher(self):
        tree = ast.parse(
            (APP_ROOT / "agents" / "orchestrator.py").read_text(
                encoding="utf-8"
            )
        )
        called = set()
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                if isinstance(func, ast.Name):
                    called.add(func.id)
                elif isinstance(func, ast.Attribute):
                    called.add(func.attr)
            elif isinstance(node, ast.ImportFrom):
                imported.update(alias.name for alias in node.names)
        assert "ContentPublisher" not in called
        assert "ContentPublisher" not in imported

    def test_module_header_labels_dormant_never_publishes(self):
        text = (
            APP_ROOT
            / "agents"
            / "highlight_agents"
            / "content_publisher.py"
        ).read_text(encoding="utf-8")
        assert "DORMANT — NEVER PUBLISHES" in text[:2000]


class TestL16XttsLabelling:
    def test_xtts_trainer_labelled_dormant_no_hardcoded_dev_path(self):
        text = (APP_ROOT / "training" / "xtts_trainer.py").read_text(
            encoding="utf-8"
        )
        assert "DORMANT / NOT WIRED" in text[:2000]
        assert "/Users/" not in text
        assert "Downloads" not in text
