"""
AEGIS AI - ORM Models package.

Import modules here so `Base.metadata` is fully populated when the app initializes.
"""

from .enums import (  # noqa: F401
    BroadcastMode,
    EventType,
    FightIntensity,
    HighlightType,
    MatchMap,
    MatchStatus,
    PlayerRole,
    TournamentFormat,
    TournamentStatus,
    UserRole,
)
from .tournament import Tournament  # noqa: F401
from .match import Match  # noqa: F401
from .team import Team  # noqa: F401
from .player import Player  # noqa: F401
from .match_event import MatchEvent  # noqa: F401
from .fight_event import FightEvent  # noqa: F401
from .kill_event import KillEvent  # noqa: F401
from .utility_event import UtilityEvent  # noqa: F401
from .rotation_event import RotationEvent  # noqa: F401
from .highlight import Highlight  # noqa: F401
from .commentary import Commentary  # noqa: F401
from .prediction import Prediction  # noqa: F401
from .team_intelligence import TeamIntelligence  # noqa: F401
from .broadcast_session import BroadcastSession  # noqa: F401
from .user import User  # noqa: F401
from .api_key import ApiKey  # noqa: F401
# Phase 36 (N-4): durable revoked-static-key records (digest-only).
from .revoked_api_key import RevokedApiKey  # noqa: F401
from .audit_log import AuditLog  # noqa: F401
from .observer_slot import ObserverSlot  # noqa: F401
from .event_store import EventStore  # noqa: F401
from .story import Story, StorySetting  # noqa: F401
from .anti_cheat_flag import AntiCheatFlag  # noqa: F401
# Phase 27 (W1): director-learning tables live with their service
# package (app/services/director_learning/models.py); imported here so
# Base.metadata is fully populated at app init like every other model.
from app.services.director_learning.models import (  # noqa: F401,E402
    DirectorDecision,
    DirectorDecisionLabel,
    DirectorLearningAdjustment,
    DirectorLearningState,
    DirectorShadowDivergence,
    DirectorSuggestionFate,
)
# Phase 29 (W4): POV pilot journal table lives with its service package
# (app/services/observer_pilot/models.py); imported here so
# Base.metadata is fully populated at app init like every other model.
from app.services.observer_pilot.models import POVPilotDecision  # noqa: F401,E402

__all__ = [
    "BroadcastMode",
    "EventType",
    "FightIntensity",
    "HighlightType",
    "MatchMap",
    "MatchStatus",
    "PlayerRole",
    "TournamentFormat",
    "TournamentStatus",
    "UserRole",
    "Tournament",
    "Match",
    "Team",
    "Player",
    "MatchEvent",
    "FightEvent",
    "KillEvent",
    "UtilityEvent",
    "RotationEvent",
    "Highlight",
    "Commentary",
    "Prediction",
    "TeamIntelligence",
    "BroadcastSession",
    "User",
    "ApiKey",
    "RevokedApiKey",
    "AuditLog",
    "ObserverSlot",
    "EventStore",
    "Story",
    "StorySetting",
    "AntiCheatFlag",
    "DirectorDecision",
    "DirectorDecisionLabel",
    "DirectorLearningAdjustment",
    "DirectorLearningState",
    "DirectorShadowDivergence",
    "DirectorSuggestionFate",
    "POVPilotDecision",
]
