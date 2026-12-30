import logging
import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from .const import (
    DOMAIN,
    VERSION,
    CONF_TOKEN,
    CONF_LIGHTS,
    CONF_WLED_HOST,
    CONF_IDLE_PRESET,
    CONF_ANGLE_OFFSET,
    STREAM_INFO_URL,
)
from .band import Band
from .wled import clean_host
from .coordinator import DDRDartsCoordinator
from .light_controller import LightController
from .room import RoomLight
from .stream import StreamClient

_LOGGER = logging.getLogger(__name__)
PLATFORMS = ["sensor"]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})

    token = entry.data[CONF_TOKEN]
    lights = entry.options.get(CONF_LIGHTS, [])
    session = async_get_clientsession(hass)

    coordinator = DDRDartsCoordinator(hass, token)
    controller = LightController(hass, lights)
    room = RoomLight(hass, lights)

    # LED-Band an der Scheibe (WLED), optional.
    host = clean_host(entry.options.get(CONF_WLED_HOST) or "")
    band = None
    if host:
        band = Band(session, host, entry.options.get(CONF_IDLE_PRESET, 0), entry.options.get(CONF_ANGLE_OFFSET, 0.0))
        await band.load()

    def _on_update():
        events = coordinator.data.get("events", []) if coordinator.data else []
        for event in events:
            effect = event.get("effect", {})
            rgb = event.get("rgb")
            effect_type = effect.get("effect_type", "solid")
            if room.active:
                continue  # Siegerehrung läuft: die Lampen gehören ihr
            if effect_type == "off" or rgb or effect.get("color_sequence"):
                _LOGGER.info("DDC Darts event: %s by %s → %s", event.get("event_type"), event.get("player"), effect_type)
                hass.async_create_task(controller.execute_effect(rgb, effect))

    coordinator.async_add_listener(_on_update)

    async def _send_info():
        try:
            await session.post(
                STREAM_INFO_URL,
                json={"version": VERSION, "wled": band.info() if band else None},
                headers={"Authorization": f"Bearer {token}"},
                timeout=aiohttp.ClientTimeout(total=10),
            )
        except Exception as err:
            _LOGGER.debug("DDC Darts: Info an den Server fehlgeschlagen: %s", err)

    async def _on_stream(event: str, payload: dict):
        if event == "hello":
            await _send_info()
        elif event == "poll":
            # Nicht abwarten: Lichtbefehle dahinter sollen nicht auf die Website warten.
            hass.async_create_task(coordinator.async_refresh())
        elif event == "room":
            # Nicht abwarten: Merken der Szene soll das Band nicht aufhalten (Reihenfolge sichert room.py).
            hass.async_create_task(room.run(payload.get("cmds") or []))
        elif event == "light":
            if band is None:
                _LOGGER.debug("DDC Darts: Lichtbefehl, aber kein LED-Band eingerichtet")
                return
            cmds = payload.get("cmds") or []
            await band.light(cmds)
            # Nach dem Kalibrieren die frisch gelesene Belegung melden.
            if any(c.get("op") == "calibrate" for c in cmds):
                await _send_info()

    stream = StreamClient(session, token, _on_stream, coordinator.set_push)

    hass.data[DOMAIN][entry.entry_id] = {
        "coordinator": coordinator,
        "controller": controller,
        "band": band,
        "room": room,
        "stream": stream,
    }

    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    await coordinator.async_config_entry_first_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    stream.start()
    return True


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry):
    # Band, Preset oder Winkel geändert → alles neu aufbauen.
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        data = hass.data[DOMAIN].pop(entry.entry_id, None) or {}
        if data.get("stream"):
            await data["stream"].stop()
        if data.get("room"):
            await data["room"].close()
        if data.get("band"):
            await data["band"].close()
    return unload_ok
