"""Video in diretta dalle telecamere e voce al campanello.

Il video passa per Home Assistant (WebRTC): la pagina manda la sua offerta, qui la si gira a HA e si
riporta la risposta; il video poi viaggia diretto tra lo schermo e HA, in casa. Per parlare: Jarvis
pronuncia una frase dall'altoparlante del campanello, oppure la pagina registra la voce e la si fa
suonare lì. L'audio viene tenuto in memoria per pochi minuti, sotto un indirizzo a caso che HA va a leggere.
"""

import asyncio
import logging
import secrets
import time

import aiohttp

log = logging.getLogger("jarvis.live")

# Le risposte pronte quando suonano e lui non è in casa. Nessuna dice che la casa è vuota.
QUICK = {
    "PACCO": ("Lasci il pacco", "Buongiorno, può lasciare il pacco qui davanti. Grazie mille."),
    "ARRIVO": ("Arrivo tra poco", "Arrivo tra poco, un momento per favore."),
    "DOPO": ("Ripassi più tardi", "In questo momento non posso venire alla porta. Può ripassare più tardi? Grazie."),
}
LIVE_SECONDS = 180  # dopo tanto il video si chiude da solo
CLIP_SECONDS = 300
CLIP_BYTES = 3_000_000


class Live:
    def __init__(self, settings, ha, bus, voice, video) -> None:
        self.s, self.ha, self.bus, self.voice, self.video = settings, ha, bus, voice, video
        self.sessions: dict[str, asyncio.Task] = {}
        self.clips: dict[str, tuple[bytes, str, float]] = {}
        self.notify = None  # notifica sul telefono (la collega il server)
        ha.event_listeners.append(self._on_event)
        self.last = ""  # l'ultima telecamera aperta in diretta: lì va la frase quando non si dice dove

    def camera(self, name: str) -> tuple[str, str]:
        """Il nome detto a voce → (nome in elenco, entità). Vuoto se non c'è."""
        key = name.strip().lower()
        for n, e in self.s.cameras.items():
            if key and (key == n or key in n or n in key):
                return n, e
        return "", ""

    # ---------- Video ----------

    async def offer(self, name: str, sdp: str) -> dict:
        cam, entity = self.camera(name)
        if not entity:
            raise LookupError("telecamera non trovata")
        session = aiohttp.ClientSession()
        try:
            ws = await session.ws_connect(self.ha.url.replace("http", "ws", 1) + "/api/websocket", heartbeat=30, timeout=15)
            await ws.receive_json()
            await ws.send_json({"type": "auth", "access_token": self.ha.token})
            if (await ws.receive_json()).get("type") != "auth_ok":
                raise RuntimeError("Home Assistant ha rifiutato l'accesso")
            await ws.send_json({"id": 1, "type": "camera/webrtc/offer", "entity_id": entity, "offer": sdp})
            answer, candidates, until = "", [], time.monotonic() + 15
            while time.monotonic() < until:
                try:
                    data = await ws.receive_json(timeout=max(0.05, until - time.monotonic()))
                except (TimeoutError, asyncio.TimeoutError, TypeError):
                    break
                if data.get("type") == "result" and not data.get("success"):
                    raise RuntimeError(str((data.get("error") or {}).get("message") or "video rifiutato"))
                ev = data.get("event") or {}
                if ev.get("type") == "answer":
                    answer, until = ev.get("answer") or "", time.monotonic() + 0.7  # ancora un attimo per i candidati
                elif ev.get("type") == "candidate":
                    candidates.append(ev.get("candidate"))
                elif ev.get("type") == "error":
                    raise RuntimeError(str(ev.get("message") or "video non disponibile"))
            if not answer:
                raise RuntimeError("la telecamera non ha risposto")
        except BaseException:
            await session.close()
            raise
        sid = secrets.token_urlsafe(9)

        async def hold() -> None:  # finché questo collegamento resta aperto, HA tiene vivo il video
            try:
                async with asyncio.timeout(LIVE_SECONDS + 30):
                    async for _ in ws:
                        pass
            except (TimeoutError, asyncio.CancelledError):
                pass
            finally:
                await ws.close()
                await session.close()
                self.sessions.pop(sid, None)

        self.sessions[sid] = asyncio.create_task(hold())
        log.info("video in diretta: %s", cam)
        return {"id": sid, "answer": answer, "candidates": [c for c in candidates if c]}

    def close(self, sid: str) -> None:
        if task := self.sessions.get(sid):
            task.cancel()

    async def frame(self, name: str) -> bytes:
        _cam, entity = self.camera(name)
        if not entity:
            raise LookupError("telecamera non trovata")
        return await self.ha.fetch(f"/api/camera_proxy/{entity}")

    def speaker(self, name: str) -> str:
        cam, _entity = self.camera(name)
        return self.s.door_speakers.get(cam, "")

    async def open(self, name: str) -> str:
        """Strumento: apre il video in diretta sullo schermo di chi ha chiesto."""
        cam, entity = self.camera(name or "portone")
        if not entity:
            return "telecamera non trovata; ci sono: " + ", ".join(self.s.cameras)
        self.show(cam)
        return (f"video in diretta di «{cam}» aperto sullo schermo" + (": lì può tenere premuto il microfono per parlare con chi è alla porta, oppure dirti cosa riferire (door_say)" if self.speaker(cam) else " (questa telecamera non ha un altoparlante: solo video)")
                + ". Non descrivere cosa si vede: non l'hai guardato.")

    def show(self, name: str, label: str = "", seconds: int = LIVE_SECONDS) -> bool:
        """Apre il video su tutti gli schermi di Jarvis insieme; chi si collega dopo lo ritrova aperto."""
        cam, entity = self.camera(name)
        if not entity:
            return False
        self.last = cam
        self.current = {"type": "live", "id": int(time.time() * 1000), "camera": cam, "name": label or cam.capitalize(), "talk": bool(self.speaker(cam)), "until": int(time.time()) + seconds}
        self.bus.publish(self.current)
        return True

    def now(self) -> dict | None:
        cur = getattr(self, "current", None)
        return cur if cur and cur["until"] > time.time() + 3 else None

    def hide(self, live_id: int) -> None:
        """Chiuso su uno schermo: si chiude su tutti."""
        cur = getattr(self, "current", None)
        if cur and cur["id"] == live_id:
            self.current = None
            self.bus.publish({"type": "live", "id": live_id, "close": True})

    async def listen(self, name: str, room: str) -> None:
        """Dal display a parete: lo speaker di quella stanza ascolta una frase, che poi va dritta al campanello."""
        cam, _entity = self.camera(name)
        if not self.speaker(cam):
            raise LookupError("qui non c'è un altoparlante")
        key = room.strip().lower()
        sats = [e for e, s in self.ha.states.items() if e.startswith("assist_satellite.") and s["state"] not in ("unavailable", "unknown")
                and (self.ha.entity_area.get(e) or "").lower() == key]
        if not sats:
            raise LookupError("in questa stanza non c'è uno speaker che ascolta")
        sat = self.s.ring_satellite if self.s.ring_satellite in sats else sats[0]
        self.relay = (cam, time.time() + 30)
        await self.ha.call_service("assist_satellite", "start_conversation", {"entity_id": sat, "start_message": "Dimmi."})

    def take_relay(self) -> str:
        """La telecamera a cui riferire la prossima frase detta a uno speaker, se è stata chiesta da poco."""
        cam, until = getattr(self, "relay", ("", 0))
        self.relay = ("", 0)
        return cam if time.time() < until else ""

    # ---------- Risposte pronte dal telefono ----------

    def quick_actions(self, name: str) -> list[dict]:
        """I bottoni della notifica «hanno suonato»: un tocco e Jarvis lo dice dal campanello."""
        cam, _entity = self.camera(name)
        if not self.speaker(cam):
            return []
        return [{"action": f"JARVIS_DOOR_{key}_{cam.replace(' ', '-')}", "title": title} for key, (title, _phrase) in QUICK.items()]

    async def _on_event(self, event_type: str, data: dict) -> None:
        action = str(data.get("action") or "")
        if event_type != "mobile_app_notification_action" or not action.startswith("JARVIS_DOOR_"):
            return
        key, _, cam = action[len("JARVIS_DOOR_"):].partition("_")
        if key not in QUICK:
            return
        out = await self.say(QUICK[key][1], cam.replace("-", " "))
        log.info("risposta pronta al campanello (%s): %s", key, out)
        if self.notify:
            await self.notify("Jarvis", f"Ho detto fuori: «{QUICK[key][1]}»" if out.startswith("detto") else "Non sono riuscito a farlo sentire fuori.")

    # ---------- Voce ----------

    def clip(self, key: str) -> tuple[bytes, str] | None:
        item = self.clips.get(key)
        return (item[0], item[1]) if item else None

    async def _play(self, name: str, audio: bytes, kind: str) -> None:
        speaker = self.speaker(name)
        if not speaker:
            raise LookupError("qui non c'è un altoparlante")
        if not audio or len(audio) > CLIP_BYTES:
            raise ValueError("audio vuoto o troppo lungo")
        now = time.time()
        for old in [k for k, v in self.clips.items() if now - v[2] > CLIP_SECONDS]:
            self.clips.pop(old, None)
        key = secrets.token_urlsafe(18)
        self.clips[key] = (audio, kind, now)
        ext = "mp3" if "mpeg" in kind else "mp4" if "mp4" in kind else "ogg" if "ogg" in kind else "webm"
        await self.ha.call_service("media_player", "play_media", {
            "entity_id": speaker, "media_content_type": "music", "media_content_id": f"{self.s.local_url.rstrip('/')}/v1/door/clip/{key}.{ext}"})

    async def talk(self, name: str, audio: bytes, kind: str) -> None:
        """La voce registrata dalla pagina, fatta suonare al campanello."""
        await self._play(name, audio, kind or "audio/webm")
        log.info("voce al campanello (%s): %d kB", name, len(audio) // 1000)

    async def say(self, text: str, door: str = "") -> str:
        """Strumento: Jarvis pronuncia una frase dall'altoparlante del campanello."""
        text = text.strip()[:400]
        cam = door or (self.last if self.speaker(self.last) else "") or next(iter(self.s.door_speakers), "")
        if not text:
            return "manca la frase da dire"
        if not self.speaker(cam):
            return "non c'è un altoparlante lì; si può parlare da: " + (", ".join(self.s.door_speakers) or "nessun posto")
        if not self.voice.enabled:
            return "la voce non è configurata"
        try:
            audio = b"".join([chunk async for chunk in self.voice.stream(text)])
            await self._play(cam, audio, "audio/mpeg")
        except Exception as err:  # noqa: BLE001
            log.warning("frase al campanello non riuscita: %s", err)
            return f"non sono riuscito a farlo sentire fuori: {err}"
        log.info("frase al campanello (%s)", cam)
        return f"detto dall'altoparlante di «{self.camera(cam)[0]}»"
