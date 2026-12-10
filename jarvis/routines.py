"""Le cose che Jarvis fa di sua iniziativa durante la giornata.

- Partenze: per ogni impegno con un luogo calcola il tragitto col traffico e avverte quando è ora.
- Coach: la sera chiede degli esercizi se l'obiettivo del giorno non è raggiunto.
- Uscita: se si esce lasciando qualcosa acceso o aperto, lo scrive sul telefono.
- Rientro e buongiorno: dà al modello i fatti utili (chi ha suonato, come si è dormito, quando partire).
- Buonanotte: andando a letto dice cosa è rimasto acceso o aperto.

Tutto ciò che è un fatto (orari, minuti, cosa è acceso) è calcolato qui; il modello serve solo
dove conta il tono (coach, buongiorno, rientro).
"""

import asyncio
import logging
import time
from datetime import datetime, timedelta

from .travel import Travel

log = logging.getLogger("jarvis.routines")
# App dell'Apple TV da cui si guardano film e serie (YouTube, Twitch e la TV in diretta no).
FILM_APPS = {"infuse", "netflix", "plex", "swiftfin", "jellyfin", "disney+", "prime video", "tv", "playsuisse", "stremio"}

# A ogni notifica sul telefono si può rispondere scrivendo: la riga torna a Jarvis (reminders.py).
REPLY = {"action": "JARVIS_REPLY", "title": "Rispondi a Jarvis", "behavior": "textInput", "textInputButtonTitle": "Invia", "textInputPlaceholder": "Scrivi a Jarvis…"}


class Routines:
    def __init__(self, bg, travel: Travel) -> None:
        self.bg, self.travel = bg, travel
        self.s, self.ha, self.memory, self.brain = bg.s, bg.ha, bg.memory, bg.brain
        self._told: set[str] = set()
        self._left_at = 0.0
        self.extra = None  # House.morning: altri fatti per il buongiorno
        self._media: dict = {"state": "idle"}  # cosa sta suonando, come lo vedono i display
        self._task: asyncio.Task | None = None
        self.ha.listeners.append(self._on_state)

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()

    # ---------- Utilità ----------

    def _state(self, entity_id: str) -> str:
        return str(self.ha.states.get(entity_id, {}).get("state", "")) if entity_id else ""

    def _number(self, entity_id: str) -> float | None:
        try:
            return float(self._state(entity_id))
        except ValueError:
            return None

    def home(self) -> bool:
        return self._state(self.s.person_entity) == "home"

    def guests(self) -> bool:
        return self._state(self.s.guests_entity) == "on"

    def _once(self, key: str) -> bool:
        """True la prima volta che si vede questa chiave oggi (resiste ai riavvii)."""
        key = f"{self.brain.now():%Y-%m-%d}:{key}"
        if key in self._told or self.memory.get(f"told:{key}"):
            return False
        self._told.add(key)
        self.memory.set(f"told:{key}", "1")
        return True

    async def _notify(self, title: str, message: str, actions: list[dict] | None = None, tag: str = "", image: str = "") -> None:
        if not self.s.notify_service:
            return
        extra = {"actions": [*(actions or []), REPLY], **({"tag": tag} if tag else {}), **({"image": image} if image else {})}
        try:
            await self.ha.call_service("notify", self.s.notify_service, {"title": title, "message": message, "data": extra})
        except Exception as err:  # noqa: BLE001
            log.warning("notifica non inviata: %s", err)

    def left_on(self, skip_area: str = "") -> list[str]:
        """Cosa è acceso o aperto adesso: luci, porte, finestre, basculanti, serrature."""
        return [i["text"] for i in self.left_items(skip_area)]

    def left_items(self, skip_area: str = "") -> list[dict]:
        """Le stesse cose, una per una, con ciò che Jarvis può fare per sistemarle (fix; None = da fare a mano)."""
        out = []
        for eid, s in self.ha.states.items():
            dom, value, attrs = eid.split(".")[0], s.get("state"), s.get("attributes", {})
            if "linus_dashboard" in eid or "entity_id" in attrs or eid in self.ha.ignore or self.ha.stale(eid):
                continue
            if skip_area and self.ha.entity_area.get(eid) == skip_area:
                continue
            name = attrs.get("friendly_name") or eid
            if dom == "light" and value == "on" and not name.lower().startswith(("ventola", "channel", "output")):
                out.append({"text": f"luce {name}", "icon": "light", "entity": eid, "fix": ("light", "turn_off")})
            elif dom == "binary_sensor" and value == "on" and attrs.get("device_class") in ("door", "window", "garage_door"):
                out.append({"text": f"{name} aperta", "icon": "window" if attrs.get("device_class") == "window" else "door", "entity": eid, "fix": None})
            elif dom == "cover" and value == "open" and attrs.get("device_class") in ("garage", "door", "gate"):
                out.append({"text": f"{name} aperto", "icon": "garage", "entity": eid, "fix": ("cover", "close_cover") if eid == self.s.car_garage_entity else None})
            elif dom == "lock" and value == "unlocked":
                out.append({"text": f"{name} non chiusa a chiave", "icon": "lock", "entity": eid, "fix": ("lock", "lock")})
        return out

    # ---------- Partenze ----------

    def position(self) -> str:
        """Dov'è lui adesso, 'lat, lon' arrotondato a un centinaio di metri; vuoto se il telefono non lo dice."""
        a = self.ha.states.get(self.s.person_entity, {}).get("attributes", {})
        try:
            return f"{float(a['latitude']):.3f}, {float(a['longitude']):.3f}"
        except (KeyError, TypeError, ValueError):
            return ""

    async def upcoming(self, hours: float = 4, origin: str = "") -> list[dict]:
        """Gli impegni con un luogo raggiungibile nelle prossime ore, col tragitto di adesso: da casa, o da `origin`."""
        now = self.brain.now()
        calendars = [e for e in self.ha.states if e.startswith("calendar.")]
        if not calendars:
            return []
        data = await self.ha.service_response(
            "calendar", "get_events",
            {"entity_id": calendars, "start_date_time": now.isoformat(), "end_date_time": (now + timedelta(hours=hours)).isoformat()},
        )
        out, seen = [], set()
        for body in data.values():
            for ev in body.get("events", []):
                start, where = str(ev.get("start", "")), str(ev.get("location") or "").strip()
                if "T" not in start or not where or (start, where) in seen:
                    continue  # impegni di tutto il giorno o senza luogo: niente da calcolare
                seen.add((start, where))
                when = datetime.fromisoformat(start).astimezone(now.tzinfo)
                if when <= now:
                    continue
                route = await self.travel.route(where, origin)
                if not route or route["minutes"] < 4:
                    continue  # online, introvabile o praticamente a casa
                leave = when - timedelta(minutes=route["minutes"] + self.s.departure_margin_minutes)
                out.append({"what": str(ev.get("summary") or "un impegno"), "where": where, "start": when, "leave": leave, **route})
        return sorted(out, key=lambda e: e["leave"])

    async def _departures(self) -> None:
        if not self.bg.tools.skills.on("leave"):
            return
        home = self.home()
        origin = "" if home else self.position()  # fuori casa: il tragitto parte da dove si trova, e l'avviso va sul telefono
        if not home and not origin:
            return
        now = self.brain.now()
        for ev in await self.upcoming(origin=origin):
            key = f"{ev['what']}:{ev['start']:%H%M}"
            ahead = (ev["leave"] - now).total_seconds() / 60
            place = ev["where"].split(",")[0]
            if 5 < ahead <= self.s.departure_notice_minutes and self._once(f"dep1:{key}"):
                text = (
                    f"{self.s.user_name}, alle {ev['start']:%H:%M} hai {ev['what']} a {place}. Col traffico di adesso "
                    f"ci vogliono {ev['minutes']} minuti: devi partire entro le {ev['leave']:%H:%M}."
                )
                if home and self.s.car_climate_entity and self._state(self.s.car_location_entity) == "home":
                    text += f" {self.s.car_preheat_minutes} minuti prima accendo il clima dell'auto."
            elif ahead <= 0 and self._once(f"dep2:{key}"):
                arrive = now + timedelta(minutes=ev["minutes"])
                late = round((arrive - ev["start"]).total_seconds() / 60)
                text = (
                    f"{self.s.user_name}, devi partire adesso per {ev['what']}: ci vogliono {ev['minutes']} minuti. "
                    + (f"Partendo ora arrivi alle {arrive:%H:%M}, {late} minuti dopo l'inizio." if late > 0 else "Se parti subito arrivi giusto in tempo.")
                )
            else:
                continue
            log.info("partenza: %s", text)
            if home:
                await self.bg._speak(text, False)
            else:
                text = text.removeprefix(f"{self.s.user_name}, ")
                await self._notify("Jarvis: è ora di partire", text[0].upper() + text[1:], tag="partenza")

    # ---------- Coach ----------

    def exercise(self) -> tuple[float, float] | None:
        done, goal = self._number(self.s.exercise_time_entity), self._number(self.s.exercise_goal_entity)
        return (done, goal or 30) if done is not None else None

    async def _coach(self) -> None:
        now, ex = self.brain.now(), self.exercise()
        if ex is None:
            return
        self.memory.set(f"exercise:{now:%Y-%m-%d}", f"{ex[0]:.0f}/{ex[1]:.0f}")  # per il buongiorno di domani
        if not self.bg.tools.skills.on("coach"):
            return
        if now.hour < self.s.coach_hour or now.hour >= self.s.quiet_start_hour or not self.home() or self.guests() or ex[0] >= ex[1]:
            return
        if self.bg._may_speak(priority=True) or not self._once("coach"):
            return
        week = [self.memory.get(f"exercise:{now - timedelta(days=d):%Y-%m-%d}") or "nessun dato" for d in range(1, 6)]
        await self.bg.proactive_tick(
            f"sei il coach di {self.s.user_name} per l'attività fisica. Oggi ha fatto {ex[0]:.0f} minuti di esercizio su un "
            f"obiettivo di {ex[1]:.0f} (dato dell'orologio). Giorni precedenti, dal più recente (fatti/obiettivo): {', '.join(week)}. "
            "Chiedigli con speak (expects_reply true) se oggi si allena o cosa lo ha fermato: una o due frasi, diretto e "
            "umano, senza prediche; se sta andando bene nella settimana riconoscilo. Devi parlare.",
            priority=True,
        )

    # ---------- Uscita, rientro, letto ----------

    def now_playing(self) -> dict:  # «kind»: video se è un film o una serie (l'Apple TV dice solo da quale app)
        """La musica (o altro) in riproduzione adesso, per il mini player sui display."""
        if (local := getattr(self.brain.tools, "local", None)) and (own := local.now()):
            return own  # la musica di casa su una cassa: titolo e copertina li sa Jarvis
        best = None
        for eid, s in self.ha.states.items():
            if not eid.startswith("media_player.") or s.get("state") != "playing" or "linus_dashboard" in eid or eid in self.ha.voice_players:
                continue
            a = s.get("attributes", {})
            if not a.get("media_title") or "entity_id" in a:
                continue
            rank = (bool(a.get("entity_picture")), bool(a.get("media_duration")), eid.startswith("media_player.spotify"))
            if best is None or rank > best[0]:
                best = (rank, eid, a)
        if best is None:
            return {"state": "idle"}
        _, eid, a = best
        pic = str(a.get("entity_picture") or "")
        try:
            updated = datetime.fromisoformat(str(a.get("media_position_updated_at"))).timestamp()
        except ValueError:
            updated = time.time()
        return {
            "state": "playing", "entity": eid, "title": str(a.get("media_title")), "artist": str(a.get("media_artist") or ""),
            "kind": "video" if str(a.get("media_content_type") or "") in ("movie", "tvshow", "episode") or str(a.get("app_name") or "").lower() in FILM_APPS else "music",
            "album": str(a.get("media_album_name") or ""), "where": str(a.get("source") or self.ha.entity_area.get(eid) or a.get("friendly_name") or ""),
            "duration": a.get("media_duration") or 0, "position": a.get("media_position") or 0, "updated": updated,
            "art": pic if pic.startswith("http") else (f"/v1/media/art?e={eid}&v={abs(hash(pic)) % 100000}" if pic else ""),
        }

    async def _on_state(self, entity_id: str, old: dict | None, new: dict | None) -> None:
        if entity_id.startswith("media_player."):
            media = self.now_playing()
            if {k: v for k, v in media.items() if k != "updated"} != {k: v for k, v in self._media.items() if k != "updated"}:
                self._media = media
                self.brain.bus.publish({"type": "media", **media})
        if not old or not new or old["state"] == new["state"] or "unavailable" in (old["state"], new["state"]):
            return
        if entity_id == self.s.person_entity:
            if old["state"] == "home":
                self._left_at = time.time()
                asyncio.create_task(self._guard(self._away()))
            return
        if entity_id == self.s.bed_presence_entity and new["state"] == "on":
            asyncio.create_task(self._guard(self._bedtime()))

    async def _guard(self, coro) -> None:
        try:
            await coro
        except Exception:  # noqa: BLE001
            log.exception("routine fallita")

    async def _away(self) -> None:
        await asyncio.sleep(120)  # un giro in giardino non è un'uscita
        if self.home():
            return
        left = self.left_on()
        if left:
            log.info("uscita con %d cose lasciate", len(left))
            await self._notify("Jarvis: sei uscito", "A casa è rimasto: " + ", ".join(left[:8]) + ("…" if len(left) > 8 else "") + ".")

    async def _bedtime(self) -> None:
        now = self.brain.now()
        if not (now.hour >= 21 or now.hour < 4) or not self.home():
            return
        await asyncio.sleep(180)  # il tempo di spegnere ciò che si stava già spegnendo
        if self._state(self.s.bed_presence_entity) != "on" or not self._once("bedtime"):
            return
        left = self.left_on(skip_area=self.ha.entity_area.get(self.s.bed_presence_entity, ""))
        if not left:
            return
        text = "Prima di dormire: " + ", ".join(left[:6]) + ("e altro" if len(left) > 6 else "") + "."
        log.info("buonanotte: %s", text)
        await self._notify("Jarvis: prima di dormire", text)
        if (house := self.bg.tools.house):
            await house.out.night_round(False, "Prima di dormire")  # l'elenco anche sugli schermi
        await self.bg._speak(f"{self.s.user_name}, {text[0].lower() + text[1:]} Vuoi che sistemi io?", True)

    async def facts(self, reason: str) -> str:
        """Fatti da aggiungere a un'attivazione del modello (buongiorno, rientro)."""
        now, lines = self.brain.now(), []
        if "mattina" in reason:
            if (score := self._number(self.s.sleep_score_entity)) is not None:
                lines.append(f"Punteggio del sonno di stanotte: {score:.0f} su 100.")
            if (y := self.memory.get(f"exercise:{now - timedelta(days=1):%Y-%m-%d}")):
                lines.append(f"Esercizio di ieri (minuti fatti/obiettivo): {y}.")
            try:
                for ev in (await self.upcoming(hours=14))[:2]:
                    lines.append(f"{ev['what']} alle {ev['start']:%H:%M} a {ev['where']}: {ev['minutes']} minuti di strada ora, partenza entro le {ev['leave']:%H:%M}.")
            except Exception as err:  # noqa: BLE001
                log.warning("impegni del mattino non disponibili: %s", err)
            if self.extra:
                lines += await self.extra()
        if "rientrato" in reason and self._left_at:
            visits = self.bg.tools.visitors.since(self._left_at) if self.bg.tools.visitors.enabled else ""
            lines.append(f"È stato fuori {round((time.time() - self._left_at) / 60)} minuti. " + (f"Mentre era fuori hanno suonato: {visits}." if visits else "Nessuno ha suonato."))
        if "rientrato" in reason and (house := self.bg.tools.house) and (parcel := house.out.parcel_line()):
            lines.append(parcel + " Diglielo.")
        return (" Fatti utili: " + " ".join(lines)) if lines else ""

    # ---------- Ciclo ----------

    async def _loop(self) -> None:
        n = 0
        while True:
            await asyncio.sleep(60)
            n += 1
            if not self.s.proactive or not self.ha.connected:
                continue
            try:
                if n % 5 == 0:
                    await self._departures()
                if n % 10 == 0:
                    await self._coach()
            except Exception:  # noqa: BLE001
                log.exception("routine periodica fallita")
