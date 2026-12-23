from .structured_logger import get_production_logger

logger = get_production_logger("overlay")

class OverlayController:
    def __init__(self, ws_client):
        self.ws = ws_client

    async def toggle_overlay(self, source_name: str, visible: bool):
        logger.debug("Toggling overlay", source=source_name, visible=visible)
        # SetSceneItemEnabled requires the integer sceneItemId.
        lookup = await self.ws.send_command("GetSceneItemId", {
            "sceneName": "OVERLAYS_MASTER",
            "sourceName": source_name,
        })
        item_id = None
        if lookup is not None:
            data = getattr(lookup, "data", None) or (lookup if isinstance(lookup, dict) else {})
            item_id = data.get("sceneItemId")
        if item_id is None:
            logger.warning("Overlay source not found", source=source_name)
            return False
        resp = await self.ws.send_command("SetSceneItemEnabled", {
            "sceneName": "OVERLAYS_MASTER",
            "sceneItemId": item_id,
            "sceneItemEnabled": visible
        })
        return getattr(resp, "success", True) is not False
