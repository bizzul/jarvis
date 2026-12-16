"""Jarvis: agente conversazionale che inoltra la voce al server Jarvis."""

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.CONVERSATION, Platform.STT, Platform.TTS]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

CAST_DISPLAY_SCHEMA = vol.Schema({vol.Required(ATTR_ENTITY_ID): cv.entity_id, vol.Required("url"): cv.url})


def _cast_page(chromecast, url: str) -> None:
    """Apre una pagina web su un display Cast con DashCast, a tutto schermo.

    Se DashCast è già aperto lo si chiude prima: dopo il primo caricamento la pagina prende il posto del
    ricevitore DashCast, che quindi non sente più un secondo indirizzo mandato alla stessa sessione
    (e il display, a rilanciare l'app, risponde con la sessione che ha già).
    """
    import time

    from pychromecast.controllers.dashcast import DashCastController

    dash = DashCastController()
    if chromecast.app_id == dash.supporting_app_id:
        chromecast.quit_app()
        for _ in range(40):  # al massimo 10 secondi
            if chromecast.app_id != dash.supporting_app_id:
                break
            time.sleep(0.25)
        time.sleep(1)

    chromecast.register_handler(dash)

    def loaded(ok: bool, _response: dict | None) -> None:
        try:
            if ok:
                dash.send_message({"url": url, "force": True, "reload": False, "reload_time": 0}, inc_session_id=True)
            else:
                _LOGGER.warning("DashCast non è partito su %s", chromecast.name)
        except Exception as err:  # noqa: BLE001 - gira nel thread di pychromecast: un errore qui non deve fermarlo
            _LOGGER.warning("DashCast su %s non ha accettato la pagina: %s", chromecast.name, err)
        finally:
            chromecast.unregister_handler(dash)

    dash.launch(callback_function=loaded)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async def cast_display(call: ServiceCall) -> None:
        """jarvis.cast_display: mostra una pagina (di solito Jarvis in kiosk) su un display Google Cast."""
        from homeassistant.components.media_player import DATA_COMPONENT

        entity_id = call.data[ATTR_ENTITY_ID]
        entity = hass.data[DATA_COMPONENT].get_entity(entity_id)
        chromecast = getattr(entity, "_chromecast", None)
        if chromecast is None:
            raise ServiceValidationError(f"{entity_id} non è un dispositivo Google Cast raggiungibile")
        await hass.async_add_executor_job(_cast_page, chromecast, call.data["url"])

    hass.services.async_register(DOMAIN, "cast_display", cast_display, schema=CAST_DISPLAY_SCHEMA)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
