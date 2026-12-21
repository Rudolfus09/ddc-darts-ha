import asyncio
import logging
import aiohttp
from datetime import timedelta
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from .const import DEFAULT_API_URL, DEFAULT_POLL_INTERVAL, PUSH_POLL_INTERVAL

_LOGGER = logging.getLogger(__name__)


class DDRDartsCoordinator(DataUpdateCoordinator):

    def __init__(self, hass: HomeAssistant, token: str):
        super().__init__(
            hass,
            _LOGGER,
            name="DDC Darts",
            update_interval=timedelta(seconds=DEFAULT_POLL_INTERVAL),
        )
        self._token = token
        self._last_id = 0
        self._lock = asyncio.Lock()
        self.push_connected = False

    def set_push(self, connected: bool) -> None:
        """Mit Push-Kanal reicht eine seltene Abfrage; ohne wie bisher alle 3 s."""
        self.push_connected = connected
        self.update_interval = timedelta(seconds=PUSH_POLL_INTERVAL if connected else DEFAULT_POLL_INTERVAL)

    async def _async_update_data(self):
        # Push („poll“) und Takt können gleichzeitig kommen — nie zweimal dieselben Ereignisse.
        async with self._lock:
            try:
                async with aiohttp.ClientSession() as session:
                    url = f"{DEFAULT_API_URL}?action=ha_events&token={self._token}&last_id={self._last_id}"
                    async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                        if resp.status == 401:
                            _LOGGER.error("DDC Darts: Ungültiger Token")
                            return {"events": [], "error": "invalid_token"}
                        data = await resp.json()
            except Exception as err:
                _LOGGER.warning("DDC Darts: API-Fehler: %s", err)
                return {"events": [], "error": str(err)}

            events = data.get("events", [])
            if events:
                self._last_id = max(e["id"] for e in events)

            return {"events": events, "error": None}
