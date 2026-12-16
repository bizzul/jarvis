"""Trascrizione di Jarvis: l'audio dello speaker va al server Jarvis, che lo fa trascrivere da ElevenLabs Scribe."""

import io
import logging
import wave
from collections.abc import AsyncIterable

import aiohttp

from homeassistant.components.stt import (
    AudioBitRates,
    AudioChannels,
    AudioCodecs,
    AudioFormats,
    AudioSampleRates,
    SpeechMetadata,
    SpeechResult,
    SpeechResultState,
    SpeechToTextEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_TOKEN, CONF_URL

_LOGGER = logging.getLogger(__name__)
_MAX_BYTES = 7_500_000  # circa quattro minuti: oltre, il server rifiuta la registrazione


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([JarvisSTTEntity(entry)])


class JarvisSTTEntity(SpeechToTextEntity):
    _attr_has_entity_name = True
    _attr_name = "Ascolto"

    def __init__(self, entry: ConfigEntry) -> None:
        self.entry = entry
        self._attr_unique_id = f"{entry.entry_id}_stt"

    @property
    def supported_languages(self) -> list[str]:
        return ["it", "it-IT", "it-CH"]

    @property
    def supported_formats(self) -> list[AudioFormats]:
        return [AudioFormats.WAV]

    @property
    def supported_codecs(self) -> list[AudioCodecs]:
        return [AudioCodecs.PCM]

    @property
    def supported_bit_rates(self) -> list[AudioBitRates]:
        return [AudioBitRates.BITRATE_16]

    @property
    def supported_sample_rates(self) -> list[AudioSampleRates]:
        return [AudioSampleRates.SAMPLERATE_16000]

    @property
    def supported_channels(self) -> list[AudioChannels]:
        return [AudioChannels.CHANNEL_MONO]

    async def async_process_audio_stream(self, metadata: SpeechMetadata, stream: AsyncIterable[bytes]) -> SpeechResult:
        pcm = bytearray()
        async for chunk in stream:
            if len(pcm) < _MAX_BYTES:
                pcm.extend(chunk)
        if not pcm:
            return SpeechResult(None, SpeechResultState.ERROR)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav:
            wav.setnchannels(int(metadata.channel))
            wav.setsampwidth(int(metadata.bit_rate) // 8)
            wav.setframerate(int(metadata.sample_rate))
            wav.writeframes(bytes(pcm))
        try:
            async with async_get_clientsession(self.hass).post(
                f"{self.entry.data[CONF_URL]}/v1/stt",
                data=buf.getvalue(),
                headers={"Authorization": f"Bearer {self.entry.data[CONF_TOKEN]}", "Content-Type": "audio/wav"},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                resp.raise_for_status()
                text = (await resp.json()).get("text") or ""
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            _LOGGER.error("Trascrizione di Jarvis non disponibile: %s", err)
            return SpeechResult(None, SpeechResultState.ERROR)
        return SpeechResult(text, SpeechResultState.SUCCESS)
