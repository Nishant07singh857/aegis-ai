# backend/app/agents/observer_agents/__init__.py
"""
AEGIS AI - Observer Director Agents

SUPERSEDED STACK (Phase 41, M-8 — guard-test + labelling, kept
deliberately, NOT deleted): ObserverDirector, POVSelector,
SafetyController and PlaybookManager are the deprecated second
director, superseded by ``app/services/live_director`` (the one
live director). No production module may import them; that is
enforced by ``tests/unit/test_phase41_3d_dormant_pruning.py``.
They remain importable for reference and their existing tests.

CinematicController is NOT part of the superseded stack — it is
the only export the (itself dormant) orchestrator constructs.
Note importing this package loads the superseded modules as a
side effect; nothing constructs them outside tests.
"""

from .director_ai import ObserverDirector
from .pov_selector import POVSelector
from .cinematic_controller import CinematicController
from .safety_controller import SafetyController
from .playbook_manager import PlaybookManager

__all__ = [
    "ObserverDirector",
    "POVSelector",
    "CinematicController",
    "SafetyController",
    "PlaybookManager",
]