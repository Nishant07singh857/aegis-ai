from .structured_logger import get_production_logger
import time

logger = get_production_logger("guard")

class ProductionGuard:
    """Enforces broadcast stability rules."""
    def __init__(self, state):
        self.state = state
        self.MINIMUM_SCENE_TIME = 10.0

    def can_switch(self) -> bool:
        # Manual override / failsafe locks the AI out until a human
        # verifies (see FailSafeController). This guard gates the AI
        # scene router, so override must BLOCK, not bypass — the
        # previous `return True` let the AI keep switching scenes
        # during exactly the emergency the lock exists for.
        if self.state.manual_override_active:
            logger.warning("Switch rejected: manual override active (AI locked)")
            return False
        if self.state.is_replay_active:
            logger.warning("Switch rejected: Replay is active")
            return False
        if time.time() - self.state.last_switch_time < self.MINIMUM_SCENE_TIME:
            logger.warning("Switch rejected: Minimum scene time cooldown")
            return False
        return True
