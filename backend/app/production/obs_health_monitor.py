import asyncio
from .structured_logger import get_production_logger
from .production_state import ProductionState
from ..db.error_scrub import scrub_db_error_text

logger = get_production_logger("health")

class OBSHealthMonitor:
    def __init__(self, state: ProductionState, failsafe_controller):
        self.state = state
        self.failsafe = failsafe_controller
        self._failsafe_fired_for_episode = False

    async def ping_loop(self):
        while True:
            await asyncio.sleep(5)
            if self.state.is_obs_connected:
                self._failsafe_fired_for_episode = False
                continue
            if self._failsafe_fired_for_episode:
                continue  # one failsafe per disconnect episode, not every 5s
            self._failsafe_fired_for_episode = True
            logger.error("OBS Connection Lost! Triggering Failsafe.")
            try:
                await self.failsafe.trigger_emergency_recovery()
            except Exception as exc:
                # The dormant-mock ws raises ConnectionError on every
                # send; that must not kill the monitor loop.
                logger.error("Failsafe recovery failed", error=scrub_db_error_text(exc))
