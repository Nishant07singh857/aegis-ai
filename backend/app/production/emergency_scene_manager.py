from .structured_logger import get_production_logger
from ..db.error_scrub import scrub_db_error_text

logger = get_production_logger("emergency")

class EmergencySceneManager:
    def __init__(self, ws_client):
        self.ws = ws_client
        self.safe_scenes = ["SAFE_MAP", "SAFE_CROWD_CAM", "TOURNAMENT_LOGO"]

    async def fallback_to_safe(self):
        logger.warning("Activating Safe Fallback Scene")
        last_exc = None
        for scene in self.safe_scenes:
            try:
                resp = await self.ws.send_command("SetCurrentProgramScene", {"sceneName": scene})
                # Real OBSClient reports failure via success=False, not
                # an exception — that must also fall through to next scene.
                if getattr(resp, "success", True) is False:
                    raise RuntimeError(
                        f"OBS rejected safe scene {scene}: "
                        f"{getattr(resp, 'error', 'unknown error')}")
                return scene
            except Exception as exc:
                last_exc = exc
                logger.warning("Safe scene failed, trying next", scene=scene,
                               error=scrub_db_error_text(exc))
        if last_exc is not None:
            raise last_exc
        return None
