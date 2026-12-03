"""Voce di Jarvis: la sintesi la fa il server Jarvis (ElevenLabs), frase per frase, in streaming."""

import logging
import re
from collections.abc import AsyncGenerator
from typing import Any

import aiohttp

from homeassistant.components.tts import TextToSpeechEntity, TtsAudioType, TTSAudioRequest, TTSAudioResponse
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_TOKEN, CONF_URL

_LOGGER = logging.getLogger(__name__)
_END = re.compile(r"(?<=[.!?…:;])\s+|\n+")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([JarvisTTSEntity(entry)])


class JarvisTTSEntity(TextToSpeechEntity):
    _attr_has_entity_name = True
    _attr_name = "Voce"
    _attr_supported_languages = ["it", "it-IT", "it-CH", "en", "de", "fr"]
    _attr_default_language = "it"

    def __init__(self, entry: ConfigEntry) -> None:
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_tts"

    async def _speak(self, text: str) -> AsyncGenerator[bytes]:
        if not re.search(r"\w", text):
            return
        session = async_get_clientsession(self.hass)
        try:
            async with session.post(
                f"{self.entry.data[CONF_URL]}/v1/tts",
                json={"text": text},
                headers={"Authorization": f"Bearer {self.entry.data[CONF_TOKEN]}"},
                timeout=aiohttp.ClientTimeout(total=120, sock_read=30),
            ) as resp:
                resp.raise_for_status()
                async for chunk in resp.content.iter_chunked(8192):
                    yield chunk
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.error("Voce di Jarvis non disponibile: %s", err)

    async def async_get_tts_audio(self, message: str, language: str, options: dict[str, Any]) -> TtsAudioType:
        audio = b"".join([chunk async for chunk in self._speak(message)])
        return ("mp3", audio) if audio else (None, None)

    async def async_stream_tts_audio(self, request: TTSAudioRequest) -> TTSAudioResponse:
        async def audio() -> AsyncGenerator[bytes]:
            held = ""
            async for piece in request.message_gen:
                held += piece
                while (cut := _END.search(held, 24)) is not None:  # frasi di almeno ~24 caratteri
                    sentence, held = held[: cut.start()], held[cut.end() :]
                    async for chunk in self._speak(sentence):
                        yield chunk
            async for chunk in self._speak(held):
                yield chunk

        return TTSAudioResponse(extension="mp3", data_gen=audio())
