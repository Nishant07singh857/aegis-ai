import asyncio
from .structured_logger import get_production_logger

logger = get_production_logger("replay")

class ReplayController:
    def __init__(self, ws_client, state, scene_router):
        self.ws = ws_client
        self.state = state
        self.router = scene_router

    async def trigger_instant_replay(self, duration: float = 8.0):
        if self.state.is_replay_active:
            return
        logger.info("Triggering Instant Replay", duration=duration)
        self.state.lock_for_replay(duration)
        try:
            await self.ws.send_command("SetCurrentProgramScene", {"sceneName": "REPLAY_BUFFER_A"})
            await asyncio.sleep(max(0.0, duration))
        finally:
            # Release even when the (dormant-mock) send raises or the
            # task is cancelled — previously is_replay_active stuck
            # True forever and every later switch was rejected.
            self.state.is_replay_active = False
        # Route back to live; critical so the min-scene-time guard
        # cannot strand the broadcast on the replay scene.
        await self.router.route_to_team("MAP", is_critical=True)
