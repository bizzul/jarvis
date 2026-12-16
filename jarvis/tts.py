"""Voce: sintesi vocale espressiva in streaming (ElevenLabs) e suoni di pensiero in cache."""

import asyncio
import base64
import hashlib
import json
import logging
import random
import re
import time
from collections.abc import AsyncIterator
from pathlib import Path

import aiohttp

from . import net
from .config import Settings

log = logging.getLogger("jarvis.tts")

# Intercalari riprodotti mentre Jarvis pensa, prima che arrivi la risposta.
# Pochi e brevi: si sentono solo quando l'attesa è lunga (vedi `hum` nell'interfaccia).
# Solo parole asciutte: niente «mmh», «sì…», respiri o sospiri, che detti da soli suonano ammiccanti.
FILLERS = [
    "Un attimo.",
    "Guardo subito.",
    "Vediamo.",
    "Subito.",
    # da qui in poi: quando l'attesa continua (un'azione lenta, più passaggi)
    "Aspetta…",
    "Ancora un secondo.",
    "Ci sono quasi.",
    "Ci sta mettendo un po'…",
    "Ancora un attimo.",
]
FILLERS_EARLY = 4  # i primi: per il primo silenzio

# Dagli speaker di casa la voce la monta Home Assistant, frase per frase: lì il silenzio si riempie con parole
# infilate nel testo della risposta. Una sola chiusura di frase per ognuna, in fondo.
WAITS_FIRST = ["Un attimo…", "Aspetta…", "Vediamo…", "Guardo subito…"]
WAITS_MORE = {
    "tool": ["Ci sta mettendo un po', aspetta…", "Ancora un attimo, sta rispondendo…", "Aspetta, ci sono quasi…", "Ancora un secondo…"],
    "model": ["Ancora un secondo, ci sto pensando…", "Fammi vedere bene…", "Ci sono quasi…", "Aspetta, un attimo ancora…"],
}


async def fill_silences(deltas: AsyncIterator[str], phase, tags: bool = True, first: float = 4.0, most: int = 5) -> AsyncIterator[tuple[str, bool]]:
    """Il testo della risposta, con un «aspetta…» ogni volta che il silenzio si allunga: (testo, è un riempitivo).
    `phase()` dice cosa si sta aspettando ("tool" o "model"). Il riempitivo arriva già con gli spazi che servono
    a Home Assistant per farlo sentire subito (inizia a parlare dopo 60 caratteri, e le frasi valgono da 24 in su)."""
    queue: asyncio.Queue = asyncio.Queue()

    async def pump() -> None:
        try:
            async for delta in deltas:
                await queue.put(delta)
        except Exception as err:  # noqa: BLE001 - torna a chi legge
            await queue.put(err)
        finally:
            await queue.put(None)

    task = asyncio.create_task(pump())
    spoken_until, n, tail, last = time.monotonic(), 0, "", ""
    try:
        while True:
            # si aspetta che abbia finito di dire quello che c'è già (circa 14 caratteri al secondo), più una pausa che cresce
            wait = max(spoken_until - time.monotonic(), 0) + (first if n == 0 else 4 + 2 * n)
            try:
                delta = await asyncio.wait_for(queue.get(), wait if n < most else None)
            except asyncio.TimeoutError:
                pool = [w for w in (WAITS_FIRST if n == 0 else WAITS_MORE.get(phase(), WAITS_MORE["model"])) if w != last]
                last = random.choice(pool)
                n += 1
                lead = "" if not tail.strip() else " " if tail.rstrip()[-1] in ".!?…:;" else ". "
                spoken_until = time.monotonic() + len(strip_tags(last)) / 14 + 0.5
                yield lead + (last if tags else strip_tags(last)).rjust(26) + " " * 40, True
                tail = " "
                continue
            if delta is None:
                return
            if isinstance(delta, Exception):
                raise delta
            spoken_until = max(spoken_until, time.monotonic()) + len(delta) / 14
            tail = (tail + delta)[-8:]
            yield delta, False
    finally:
        task.cancel()

_TAG = re.compile(r"\[[^\[\]\n]{1,30}\]\s?")


def strip_tags(text: str) -> str:
    return _TAG.sub("", text)


async def strip_tags_stream(deltas: AsyncIterator[str]) -> AsyncIterator[str]:
    """Toglie le indicazioni [tra quadre] da un flusso di testo, anche se spezzate tra più pezzi."""
    held = ""
    async for delta in deltas:
        held += delta
        while held:
            start = held.find("[")
            if start < 0:
                yield held
                held = ""
                break
            if start > 0:
                yield held[:start]
                held = held[start:]
            end = held.find("]")
            if end < 0:
                if len(held) > 32 or "\n" in held:  # non è un'indicazione: lascialo passare
                    yield held[0]
                    held = held[1:]
                    continue
                break  # aspetta il resto
            if end <= 31:
                held = held[end + 1 :].removeprefix(" ")
            else:
                yield held[0]
                held = held[1:]
    if held:
        yield held


class Voice:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self.enabled = bool(settings.elevenlabs_api_key)
        self._session: aiohttp.ClientSession | None = None
        self._dir = Path(settings.data_dir) / "fillers"
        self._locks: dict[int, asyncio.Lock] = {}
        self._model = settings.tts_model
        self.on_chars = None  # (n): per il riepilogo dei costi, lo collega il server

    async def start(self) -> None:
        self._session = net.session(60)

    async def stop(self) -> None:
        if self._session:
            await self._session.close()

    async def stream(self, text: str) -> AsyncIterator[bytes]:
        """Audio (mp3) di una frase, a pezzi man mano che viene generato.

        I modelli turbo (tempo reale) passano dal WebSocket Text to Dialogue; gli altri dallo
        streaming HTTP. Se il turbo non è disponibile si ripiega sul modello HTTP.
        """
        if self.on_chars:
            self.on_chars(len(text))
        if "turbo" in self._model:
            sent = False
            try:
                async for chunk in self._stream_ws(text, self._model):
                    sent = True
                    yield chunk
                return
            except Exception as err:  # noqa: BLE001
                if sent:
                    raise
                log.warning("%s via WebSocket non disponibile (%s): passo a %s", self._model, err, self.s.tts_fallback_model)
                self._model = self.s.tts_fallback_model
        async for chunk in self._stream_http(text, self._model):
            yield chunk

    async def _stream_ws(self, text: str, model: str) -> AsyncIterator[bytes]:
        assert self._session
        voice = self.s.tts_voice_id
        url = self.s.tts_api_url.replace("http", "ws", 1) + "/text-to-dialogue/stream-input"
        async with self._session.ws_connect(
            url,
            params={"model_id": model, "output_format": self.s.tts_format},
            headers={"xi-api-key": self.s.elevenlabs_api_key},
            max_msg_size=0,
            timeout=aiohttp.ClientWSTimeout(ws_close=10),
        ) as ws:
            await ws.send_json({"voices": [voice], "voice_settings": {"stability": self.s.tts_stability}})
            await ws.send_json({"inputs": [{"text": text, "voice_id": voice, "new_turn": False}]})
            await ws.send_json({"close_socket": True})
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    break
                data = json.loads(msg.data)
                if data.get("error"):
                    raise RuntimeError(f"ElevenLabs: {str(data)[:300]}")
                if data.get("audio"):
                    yield base64.b64decode(data["audio"])
                if data.get("is_final"):
                    break

    async def _stream_http(self, text: str, model: str) -> AsyncIterator[bytes]:
        assert self._session
        async with self._session.post(
            f"{self.s.tts_api_url}/text-to-speech/{self.s.tts_voice_id}/stream",
            params={"output_format": self.s.tts_format},
            headers={"xi-api-key": self.s.elevenlabs_api_key},
            json={"text": text, "model_id": model, "voice_settings": {"stability": self.s.tts_stability}},
        ) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"ElevenLabs {resp.status}: {(await resp.text())[:300]}")
            async for chunk in resp.content.iter_chunked(8192):
                yield chunk

    async def filler(self, index: int) -> bytes:
        """Un intercalare, generato una volta sola con la voce attuale e poi letto da disco."""
        text = FILLERS[index % len(FILLERS)]
        key = hashlib.sha1(f"{self._model}|{self.s.tts_voice_id}|{text}".encode()).hexdigest()[:16]
        path = self._dir / f"{key}.mp3"
        async with self._locks.setdefault(index, asyncio.Lock()):
            if not path.exists():
                audio = b"".join([chunk async for chunk in self.stream(text)])
                self._dir.mkdir(parents=True, exist_ok=True)
                path.write_bytes(audio)
            return path.read_bytes()

    async def transcribe(self, audio: bytes, content_type: str, keyterms: list[str] | None = None) -> str:
        """Testo di una registrazione del microfono (ElevenLabs Scribe). `keyterms`: nomi di casa che deve
        riconoscere (stanze, persone, il gatto). Mai più di 100: oltre, ogni richiesta si paga almeno 20 secondi."""
        assert self._session
        ext = "mp4" if "mp4" in content_type else "ogg" if "ogg" in content_type else "wav" if "wav" in content_type else "webm"
        form = aiohttp.FormData()
        form.add_field("model_id", self.s.stt_model)
        form.add_field("language_code", self.s.stt_language)
        form.add_field("tag_audio_events", "false")
        for term in (keyterms or [])[:100]:
            form.add_field("keyterms", term)
        form.add_field("file", audio, filename=f"voce.{ext}", content_type=content_type.split(";")[0] or "audio/webm")
        async with self._session.post(
            f"{self.s.tts_api_url}/speech-to-text", headers={"xi-api-key": self.s.elevenlabs_api_key}, data=form
        ) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"ElevenLabs {resp.status}: {(await resp.text())[:300]}")
            return ((await resp.json()).get("text") or "").strip()

    async def voices(self) -> list[dict]:
        assert self._session
        async with self._session.get(f"{self.s.tts_api_url}/voices", headers={"xi-api-key": self.s.elevenlabs_api_key}) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"ElevenLabs {resp.status}: {(await resp.text())[:300]}")
            data = await resp.json()
        return [
            {"voice_id": v["voice_id"], "name": v.get("name"), "labels": v.get("labels"), "category": v.get("category")}
            for v in data.get("voices", [])
        ]
