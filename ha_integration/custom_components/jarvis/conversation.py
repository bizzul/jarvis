"""Entità conversazione: inoltra il testo al server Jarvis e ne trasmette la risposta in streaming."""

import json
import logging
from collections.abc import AsyncGenerator
from typing import Any, Literal

import aiohttp

from homeassistant.components import conversation
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar, device_registry as dr, intent
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import CONF_TOKEN, CONF_URL

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([JarvisConversationEntity(entry)])


class JarvisConversationEntity(conversation.ConversationEntity):
    _attr_has_entity_name = True
    _attr_name = None
    _attr_supports_streaming = True

    def __init__(self, entry: ConfigEntry) -> None:
        self.entry = entry
        self._attr_unique_id = entry.entry_id
        self._continue = False

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        return MATCH_ALL

    def _room(self, device_id: str | None) -> str:
        if not device_id:
            return ""
        device = dr.async_get(self.hass).async_get(device_id)
        if device and device.area_id and (area := ar.async_get(self.hass).async_get_area(device.area_id)):
            return area.name
        return ""

    async def _stream(self, text: str, room: str, tags: bool) -> AsyncGenerator[dict[str, Any]]:
        yield {"role": "assistant"}
        session = async_get_clientsession(self.hass)
        try:
            async with session.post(
                f"{self.entry.data[CONF_URL]}/v1/converse",
                json={"text": text, "room": room, "audio_tags": tags},
                headers={"Authorization": f"Bearer {self.entry.data[CONF_TOKEN]}"},
                timeout=aiohttp.ClientTimeout(total=300, sock_read=120),
            ) as resp:
                resp.raise_for_status()
                event = ""
                async for raw in resp.content:
                    line = raw.decode().rstrip("\n")
                    if line.startswith("event: "):
                        event = line[7:]
                    elif line.startswith("data: "):
                        data = json.loads(line[6:])
                        if event == "delta":
                            self._spoke = True
                            yield {"content": data["text"]}
                        elif event == "done":
                            self._continue = bool(data.get("continue_conversation"))
        except (aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.error("Server Jarvis non raggiungibile: %s", err)
            self._spoke = True
            yield {"content": "Non riesco a raggiungere il mio server."}

    async def _async_handle_message(
        self, user_input: conversation.ConversationInput, chat_log: conversation.ChatLog
    ) -> conversation.ConversationResult:
        self._continue = False
        self._spoke = False
        async for _ in chat_log.async_add_delta_content_stream(
            user_input.agent_id,
            # da uno speaker parla la voce di Jarvis, che sa recitare le indicazioni [tra quadre]
            self._stream(user_input.text, self._room(user_input.device_id), bool(user_input.device_id)),
        ):
            pass
        response = intent.IntentResponse(language=user_input.language)
        # Se Jarvis ha taciuto (la frase non era per lei) l'ultima voce del registro è quella di chi ha parlato: non va letta.
        last = chat_log.content[-1]
        response.async_set_speech((last.content or "") if self._spoke and last.role == "assistant" else "")
        return conversation.ConversationResult(
            response=response, conversation_id=chat_log.conversation_id, continue_conversation=self._continue
        )
