"""Musica e video a richiesta.

- Music: Spotify sugli speaker di casa, attraverso Spotcast in Home Assistant. Ogni comando viene
  controllato: se dopo qualche secondo Spotify non suona dove deve, si riprova e poi lo si dice.
- Video: ricerca su YouTube (yt-dlp, solo i dati dei risultati) e riproduzione sui display di Jarvis.
  Eventi «video» sul canale live:
      {"type": "video", "for": "<client o vuoto>", "query": "...", "results": [{"id", "title", "channel", "duration", "live"}]}
      {"type": "video", "for": "...", "play": {"id", "title", "channel"}}
      {"type": "video", "for": "...", "stop": true}
  `for` è la pagina che l'ha chiesto; vuoto (richiesta fatta a voce da uno speaker) = i display a parete.
  In quel caso `room` dice in quale stanza: il display di quella stanza, se ce n'è uno collegato; se non
  c'è (`room` vuoto) lo mostrano tutti.
"""

import asyncio
import logging
import time

from .events import Bus
from .ha import HomeAssistant

log = logging.getLogger("jarvis.media")



def _search(query: str, kind: str) -> dict:
    """Parametri di ricerca per Spotcast. Sui gruppi di Echo il «contesto artista» di Spotify non parte
    (suona un brano consigliato qualsiasi): per un artista si mettono in fila i suoi brani."""
    if kind == "album":
        return {"search_term": query, "item_types": ["album"]}
    if kind == "playlist":
        return {"search_term": query, "item_types": ["playlist"]}
    if kind == "track":
        return {"search_term": query, "item_types": ["track"]}
    if kind == "artist":
        return {"search_term": query, "item_types": ["track"], "filters": {"artist": query}, "data": {"limit": 25}}
    return {"search_term": query, "item_types": ["track"], "data": {"limit": 20}}  # non si sa: i brani che corrispondono meglio


_ROOMS = {"bagno": "bathroom", "cucina": "kitchen", "salotto": "living", "soggiorno": "living", "sala": "living",
          "camera": "bedroom", "ufficio": "office", "studio": "office"}


def _norm(text: str) -> str:
    return "".join(c for c in text.lower() if c.isalnum())


class Music:
    def __init__(self, ha: HomeAssistant, default: str = "Everywhere") -> None:
        self.ha, self.default = ha, default

    # ---------- Cosa c'è in casa ----------

    def devices(self) -> dict[str, str]:
        """Nome -> entità Spotcast (i dispositivi su cui Spotify può suonare)."""
        out = {}
        for entity_id, s in self.ha.states.items():
            if entity_id.startswith("media_player.") and entity_id.endswith("_spotcast"):
                a = s.get("attributes", {})
                name = str(a.get("friendly_name") or entity_id).split(" - ", 1)[-1].strip()
                out[name] = (self._cast(name) if str(a.get("type") or "").startswith("Cast") else None) or entity_id
        return out

    def _cast(self, name: str) -> str | None:
        """Il display Google Cast con quel nome. A Spotcast va dato lui: solo così apre Spotify sul display,
        mentre con la sua entità «_spotcast» si limita a cercarlo tra i dispositivi già accesi su Spotify."""
        for entity_id, s in self.ha.states.items():
            if entity_id.startswith("media_player.") and not entity_id.endswith("_spotcast") and not entity_id.startswith("media_player.spotify_"):
                if str(s.get("attributes", {}).get("friendly_name") or "").strip() == name:
                    return entity_id
        return None

    def player(self) -> str | None:
        """L'entità Spotify di Home Assistant (stato, sorgente, comandi)."""
        return next((e for e in self.ha.states if e.startswith("media_player.spotify_")), None)

    @property
    def enabled(self) -> bool:
        return bool(self.devices())

    def _pick(self, where: str) -> tuple[str, str] | None:
        devices = self.devices()
        want = _norm(where or "")
        if not want:
            now = self._now()
            if now.get("state") == "playing" and now.get("source") in devices:
                return now["source"], devices[now["source"]]
            want = _norm(self.default)
        if want in ("ovunque", "dappertutto", "tuttalacasa", "tuttelealexa", "tutti", "everywhere"):
            want = _norm(self.default)
        for name, entity_id in devices.items():
            if _norm(name) == want:
                return name, entity_id
        for name, entity_id in devices.items():
            if want in _norm(name) or _norm(name) in want:
                return name, entity_id
        # Detto in italiano o alla buona («il Nest del bagno»): le stanze tradotte, e «nest/hub/google» per i display Cast.
        words = _norm(" ".join(_ROOMS.get(w, w) for w in (where or "").lower().split()))
        casts = [n for n in devices if n in self._casts()]
        named = [n for n in devices if any(r in words and r in _norm(n) for r in set(_ROOMS.values()))]
        if any(k in words for k in ("nest", "hub", "google")):
            named = [n for n in named if n in casts] or (casts if len(casts) == 1 else [])
        return (named[0], devices[named[0]]) if len(named) == 1 else None

    def _casts(self) -> set[str]:
        """I nomi dei display e degli speaker Google Cast tra i dispositivi di Spotify."""
        return {str(s.get("attributes", {}).get("name") or "") for e, s in self.ha.states.items()
                if e.endswith("_spotcast") and str(s.get("attributes", {}).get("type") or "").startswith("Cast")}

    def _now(self) -> dict:
        s = self.ha.states.get(self.player() or "", {})
        a = s.get("attributes", {})
        return {"state": s.get("state"), "source": a.get("source"), "title": a.get("media_title"), "artist": a.get("media_artist")}

    def _describe(self, on: str = "") -> str:
        """Che cosa suona e dove. `on` = lo speaker su cui si è appena visto partire: Home Assistant rilegge Spotify
        solo ogni mezzo minuto, e fino ad allora direbbe ancora quello di prima."""
        now = self._now()
        now["source"] = on or now["source"]
        if now["state"] not in ("playing", "paused"):
            return "Spotify è fermo"
        what = " - ".join(x for x in (now["title"], now["artist"]) if x) or "qualcosa"
        return f"{'suona' if now['state'] == 'playing' else 'in pausa'}: {what}" + (f" su {now['source']}" if now["source"] else "")

    async def _settled(self, name: str, entity_id: str, seconds: float, changed_from: str | None = None) -> bool:
        """Aspetta che Spotify suoni davvero su `name` (e, se dato, che il brano sia cambiato).

        Home Assistant rilegge Spotify solo ogni mezzo minuto: qui glielo si fa rileggere subito."""
        def there() -> bool:
            now = self._now()
            on_device = self.ha.states.get(entity_id, {}).get("state") == "playing"
            return now["state"] == "playing" and (now["source"] == name or on_device)

        end, tick = time.time() + seconds, 0
        while time.time() < end:
            if tick % 4 == 2:
                try:
                    await self.ha.call_service("homeassistant", "update_entity", {"entity_id": [e for e in (self.player(), entity_id) if e]})
                except RuntimeError:
                    pass
            if there() and (changed_from is None or self._now()["title"] != changed_from):
                return True
            await asyncio.sleep(0.5)
            tick += 1
        return there()

    async def _volume(self, level: int, where: str = "") -> str:
        """Regola il volume. Un display Cast lo si regola direttamente, anche a musica ferma; gli altri speaker solo
        attraverso Spotify, che lo accetta soltanto per lo speaker su cui sta suonando (e non per tutti)."""
        devices, player = self.devices(), self.player()
        target = self._pick(where) if where.strip() else None
        if where.strip() and not target:
            return f"non conosco lo speaker '{where}'. Disponibili: " + ", ".join(devices)
        for _ in range(16):  # chiesto insieme a «metti…»: si aspetta che la musica parta, fino a 8 secondi
            if target or self._now()["state"] == "playing":
                break
            await asyncio.sleep(0.5)
        now = self._now()
        name = target[0] if target else (now["source"] or "")
        if name in self._casts() and not devices.get(name, "").endswith("_spotcast"):
            await self.ha.call_service("media_player", "volume_set", {"entity_id": devices[name], "volume_level": level / 100})
            return f"volume a {level} su {name}"
        if now["state"] not in ("playing", "paused"):
            return "Spotify è fermo: il volume si può regolare solo mentre suona"
        if target and name != now["source"]:
            return f"Spotify sta suonando su {now['source']}, non su {name}: posso regolare solo lo speaker su cui suona"
        try:
            await self.ha.call_service("media_player", "volume_set", {"entity_id": player, "volume_level": level / 100})
        except RuntimeError as err:
            log.warning("spotify: volume non accettato su %s: %s", name, err)
            return f"{name or 'questo speaker'} non lascia regolare il volume da Spotify: va cambiato sullo speaker"
        return f"volume a {level}" + (f" su {name}" if name else "")

    # ---------- Comandi ----------

    async def run(self, action: str, query: str = "", kind: str = "any", where: str = "", volume: int | None = None) -> str:
        devices = self.devices()
        if not devices:
            return "Spotify non è collegato a nessuno speaker (manca Spotcast in Home Assistant)"
        if action == "devices":
            casts = self._casts()
            return "Speaker per Spotify: " + ", ".join(f"{n} (display Google Nest)" if n in casts else n for n in devices) + f". Predefinito: {self.default}. " + self._describe()
        if action == "status":
            return self._describe()
        player = self.player()
        if action in ("pause", "resume", "next", "previous", "volume"):
            if not player:
                return "non trovo il lettore Spotify in Home Assistant"
            if action == "volume":
                if volume is None:
                    return "manca il volume (0-100)"
                return await self._volume(max(0, min(100, volume)), where)
            service = {"pause": "media_pause", "resume": "media_play", "next": "media_next_track", "previous": "media_previous_track"}[action]
            await self.ha.call_service("media_player", service, {"entity_id": player})
            await asyncio.sleep(1.5)
            return "fatto. " + self._describe()
        target = self._pick(where)
        if not target:
            return f"non conosco lo speaker '{where}'. Disponibili: " + ", ".join(devices)
        name, entity_id = target
        if action == "move":
            if self._now()["state"] not in ("playing", "paused"):
                return "Spotify non sta suonando niente da spostare: usa play con cosa mettere"
            for attempt in (1, 2):
                await self.ha.call_service("spotcast", "transfer_playback", {"media_player": {"entity_id": entity_id}})
                if await self._settled(name, entity_id, 9):
                    return f"spostato su {name}. " + self._describe(name)
                log.warning("spotify: trasferimento su %s non riuscito (tentativo %d)", name, attempt)
            return f"non sono riuscito a spostare la musica su {name}: lo speaker non risponde a Spotify. " + self._describe()
        if action == "play":
            if not query.strip():
                return "manca cosa mettere (query)"
            before = self._now()["title"]
            for attempt in (1, 2):
                try:
                    log.info("spotify: play %r (%s) su %s", query, kind, name)
                    await self.ha.call_service("spotcast", "play_from_search", {"media_player": {"entity_id": entity_id}, **_search(query.strip(), kind)})
                except RuntimeError as err:
                    log.warning("spotify: play_from_search fallito (tentativo %d): %s", attempt, err)
                    if attempt == 2:
                        return f"Spotify non ha accettato la richiesta: {err}"
                    await asyncio.sleep(2)
                    continue
                if await self._settled(name, entity_id, 11, before if attempt == 1 else None):
                    loud = f" {await self._volume(max(0, min(100, volume)), name)}." if volume is not None else ""
                    return f"in riproduzione su {name}.{loud} " + self._describe(name)
                log.warning("spotify: dopo play_from_search niente musica su %s (tentativo %d)", name, attempt)
            return f"ho chiesto a Spotify di suonare '{query}' su {name}, ma non risulta partito. " + self._describe()
        return f"azione sconosciuta: {action}"


class Video:
    def __init__(self, bus: Bus) -> None:
        self.bus = bus
        self.results: list[dict] = []
        self.origin = ""  # pagina che ha fatto la richiesta in corso; vuoto = speaker di casa
        self.room = ""  # stanza da cui arriva la richiesta in corso
        self.displays: dict[str, int] = {}  # stanza (normalizzata) -> display a parete collegati adesso

    def display(self, room: str, delta: int) -> None:
        """Un display a parete si è collegato (+1) o scollegato (-1)."""
        key = _norm(room)
        if key:
            self.displays[key] = max(0, self.displays.get(key, 0) + delta)

    def _to(self) -> dict:
        """A chi va l'evento: la pagina che ha chiesto, oppure il display della stanza di chi ha parlato."""
        if self.origin:
            return {"for": self.origin}
        return {"for": "", "room": self.room if self.displays.get(_norm(self.room)) else ""}

    @staticmethod
    def _search(query: str, limit: int) -> list[dict]:
        import yt_dlp  # import pigro: serve solo qui

        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True}) as ydl:
            info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
        out = []
        for e in (info or {}).get("entries") or []:
            if not e or not e.get("id"):
                continue
            out.append({
                "id": e["id"], "title": e.get("title") or "", "channel": e.get("channel") or e.get("uploader") or "",
                "duration": int(e.get("duration") or 0), "live": e.get("live_status") == "is_live",
            })
        return out

    async def run(self, action: str, query: str = "", index: int = 0) -> str:
        if action == "search":
            if not query.strip():
                return "manca cosa cercare (query)"
            try:
                self.results = await asyncio.wait_for(asyncio.to_thread(self._search, query.strip(), 6), 25)
            except ImportError:
                return "ricerca YouTube non installata sul server (manca yt-dlp)"
            except Exception as err:  # noqa: BLE001 - l'errore torna al modello
                log.warning("youtube: ricerca fallita: %r", err)
                return f"la ricerca su YouTube non è riuscita: {err or type(err).__name__}"
            if not self.results:
                return "nessun video trovato"
            self.bus.publish({"type": "video", **self._to(), "query": query.strip(), "results": self.results})
            rows = [f"{i}. {r['title']} | {r['channel']} | " + ("in diretta" if r["live"] else f"{r['duration'] // 60} min" if r["duration"] else "durata ignota")
                    for i, r in enumerate(self.results, 1)]
            return "La lista è sullo schermo, numerata. Risultati:\n" + "\n".join(rows)
        if action == "play":
            if not 1 <= index <= len(self.results):
                return "numero non valido: fai prima una ricerca, poi scegli un numero della lista" if not self.results else f"scegli un numero da 1 a {len(self.results)}"
            r = self.results[index - 1]
            self.bus.publish({"type": "video", **self._to(), "play": {"id": r["id"], "title": r["title"], "channel": r["channel"]}})
            return f"video avviato sullo schermo: {r['title']}"
        if action == "stop":
            self.bus.publish({"type": "video", **self._to(), "stop": True})
            return "video chiuso"
        return f"azione sconosciuta: {action}"
