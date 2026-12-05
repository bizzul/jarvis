"""Film, serie e video sulle TV di casa (le Apple TV), attraverso Home Assistant.

- YouTube: la ricerca la fa Jarvis (yt-dlp, come per i display), il video parte sulla TV con un link
  `youtube://watch/<id>`; la pagina dei risultati si apre con il link del sito.
- Netflix: si può aprire un titolo solo conoscendone il numero (netflix.com/title/<numero>); altrimenti
  si apre l'app sulla ricerca. Da qui non si vede il catalogo: lo si dice.
- Plex: il titolo si cerca nelle librerie che Home Assistant vede (integrazione Plex) e si fa partire
  sull'app Plex della TV, che Home Assistant vede come un lettore a sé quando l'app è aperta.

Ogni comando viene controllato sullo stato che Home Assistant riporta per la TV: la risposta dice che cosa
risulta davvero, non che cosa è stato chiesto.
"""

import asyncio
import difflib
import json
import logging
import re
import time
from urllib.parse import quote, quote_plus

from .ha import HomeAssistant
from .media import Video, _norm

log = logging.getLogger("jarvis.tv")

APPS = {  # servizio -> (nome dell'app, identificativo su tvOS)
    "youtube": ("YouTube", "com.google.ios.youtube"),
    "netflix": ("Netflix", "com.netflix.Netflix"),
    "plex": ("Plex", "com.plexapp.plex"),
}
GONE = (None, "off", "unknown", "unavailable")  # Home Assistant non è collegato alla TV
ACTIVE = ("playing", "buffering")
KEYS = {"forward": "skip_forward", "back": "skip_backward"}
SERVICES = {"pause": "media_pause", "resume": "media_play", "stop": "media_stop", "next": "media_next_track", "previous": "media_previous_track"}


def _clock(seconds: object) -> str:
    try:
        s = int(float(seconds))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return ""
    return f"{s // 3600}h{s % 3600 // 60:02d}" if s >= 3600 else f"{s // 60} min"


class TV:
    def __init__(self, ha: HomeAssistant) -> None:
        self.ha = ha
        self.room = ""  # stanza da cui arriva la richiesta in corso (la imposta il server)
        self.results: list[dict] = []  # ultima ricerca su YouTube
        self._tvs: list[dict] = []
        self._plex: list[str] = []  # i lettori Plex che Home Assistant conosce
        self._read = 0.0
        self._library: dict[str, tuple[float, list[dict]]] = {}

    # ---------- Cosa c'è in casa ----------

    async def _load(self) -> None:
        """Le Apple TV e i lettori Plex, dal registro di Home Assistant (riletto ogni cinque minuti)."""
        if self._tvs and time.time() - self._read < 300:
            return
        try:
            registry = await self.ha.command("config/entity_registry/list") or []
        except (RuntimeError, asyncio.TimeoutError) as err:
            log.warning("tv: registro di Home Assistant non letto: %s", err)
            return
        devices: dict[str, dict] = {}
        for e in registry:
            if e.get("platform") == "apple_tv" and not e.get("disabled_by") and e.get("device_id"):
                devices.setdefault(e["device_id"], {})[e["entity_id"].split(".")[0]] = e["entity_id"]
        tvs = []
        for d in devices.values():
            player = d.get("media_player")
            if player and player in self.ha.states:
                name = str(self.ha.states[player].get("attributes", {}).get("friendly_name") or player)
                tvs.append({"name": name, "player": player, "remote": d.get("remote"), "room": self.ha.entity_area.get(player, "")})
        tvs.sort(key=self._rank)  # prima quelle che Home Assistant raggiunge
        self._tvs = tvs
        self._plex = [e["entity_id"] for e in registry if e.get("platform") == "plex" and e["entity_id"].startswith("media_player.") and not e.get("disabled_by")]
        self._read = time.time()

    def _rank(self, tv: dict) -> int:
        """0 accesa, 1 spenta ma collegata, 2 mai raggiunta (una vecchia voce rimasta in Home Assistant)."""
        state = self.ha.states.get(tv["player"], {}).get("state")
        return 2 if state in (None, "unknown", "unavailable") else 1 if state == "off" else 0

    def _pick(self, where: str) -> dict | str:
        """La TV chiesta per nome o stanza; senza indicazioni quella della stanza da cui parla, o l'unica che c'è."""
        if not self._tvs:
            return "in Home Assistant non c'è nessuna Apple TV"
        names = ", ".join(f"{t['name']} ({t['room'] or 'senza stanza'})" for t in self._tvs)
        want = _norm(where or "")
        for word in ("appletv", "apple", "tv", "televisione", "tele"):
            want = want.replace(word, "") if want != word else ""
        if want:
            for t in sorted(self._tvs, key=self._rank):  # prima quelle collegate
                keys = (_norm(t["name"]), _norm(t["room"]))
                if any(k and (want in k or k in want) for k in keys):
                    return t
            if len(self._tvs) > 1:
                return f"non conosco la TV '{where}'. Ci sono: {names}"
            return f"non c'è una TV '{where}': in casa c'è solo {names}. Chiedi se va bene quella"
        here = [t for t in self._tvs if self.room and _norm(t["room"]) == _norm(self.room)]
        if len(here) == 1:
            return here[0]
        live = [t for t in self._tvs if self._rank(t) < 2]
        if len(self._tvs) == 1 or len(live) == 1:
            return (live or self._tvs)[0]
        return f"su quale TV? Ci sono: {names}"

    def _now(self, tv: dict) -> dict:
        s = self.ha.states.get(tv["player"], {})
        a = s.get("attributes", {})
        return {
            "state": s.get("state"), "app": a.get("app_name"), "app_id": a.get("app_id"), "title": a.get("media_title"),
            "series": a.get("media_series_title"), "artist": a.get("media_artist"), "position": a.get("media_position"),
            "duration": a.get("media_duration"), "stamp": a.get("media_position_updated_at"), "volume": a.get("volume_level"), "sources": a.get("source_list") or [],
        }

    def _describe(self, tv: dict) -> str:
        now = self._now(tv)
        if now["state"] in GONE:
            return f"{tv['name']}: spenta o non collegata a Home Assistant"
        if now["state"] == "standby":
            return f"{tv['name']}: in standby"
        what = " - ".join(str(x) for x in (now["series"], now["title"], now["artist"]) if x)
        where = f" a {_clock(now['position'])} di {_clock(now['duration'])}" if now["position"] and now["duration"] else ""
        word = {"playing": "in riproduzione", "buffering": "sta caricando", "paused": "in pausa", "idle": "accesa, niente in riproduzione"}.get(str(now["state"]), str(now["state"]))
        return f"{tv['name']}: {word}" + (f", app {now['app']}" if now["app"] else "") + (f": {what}{where}" if what else "")

    # ---------- Controlli ----------

    async def _until(self, test, seconds: float, *entities: str) -> bool:
        """Aspetta che `test()` diventi vero, facendo rileggere ogni tanto lo stato a Home Assistant."""
        end, tick = time.time() + seconds, 0
        while time.time() < end:
            if test():
                return True
            if tick % 4 == 3:
                try:
                    await self.ha.call_service("homeassistant", "update_entity", {"entity_id": [e for e in entities if e in self.ha.states]})
                except RuntimeError:
                    pass
            await asyncio.sleep(0.5)
            tick += 1
        return bool(test())

    async def _wake(self, tv: dict) -> bool:
        """Collega Home Assistant alla TV e la accende. Vero se alla fine la TV è accesa."""
        state = lambda: self._now(tv)["state"]  # noqa: E731
        if state() in GONE:
            for domain, entity in (("remote", tv["remote"]), ("media_player", tv["player"])):
                if entity:
                    try:
                        await self.ha.call_service(domain, "turn_on", {"entity_id": entity})
                    except RuntimeError as err:
                        log.warning("tv: %s.turn_on su %s rifiutato: %s", domain, entity, err)
            if not await self._until(lambda: state() not in GONE, 20, tv["player"]):
                return False
        if state() == "standby":
            await self.ha.call_service("media_player", "turn_on", {"entity_id": tv["player"]})
            await self._until(lambda: state() != "standby", 12, tv["player"])
        return state() not in (*GONE, "standby")

    async def _open(self, tv: dict, url: str, service: str, plays: bool) -> str:
        """Apre un link sulla TV e dice com'è andata: «playing» (l'app giusta sta riproducendo qualcosa di nuovo),
        «front» (l'app giusta risulta aperta), «sent» (la TV ha accettato il link, ma non riporta altro).

        Quando l'app non è già in primo piano tvOS chiede conferma («Aprire in YouTube?») e alcune app chiedono
        poi il profilo: lo schermo da qui non si vede, quindi se non parte niente si preme OK, al massimo due volte.
        La TV dice quale app è aperta solo mentre riproduce qualcosa."""
        before = self._now(tv)
        inside = self._front(tv, service) and before["state"] in (*ACTIVE, "paused")  # già dentro l'app: nessuna conferma
        log.info("tv: apro %s su %s", url, tv["name"])
        await self.ha.call_service("media_player", "play_media", {"entity_id": tv["player"], "media_content_type": "url", "media_content_id": url})

        def fresh() -> bool:
            now = self._now(tv)
            return self._front(tv, service) and (now["title"], now["stamp"]) != (before["title"], before["stamp"])

        for press in range(0 if inside or not tv["remote"] else 2 if plays else 1):
            if await self._until(fresh, 4 if press == 0 else 6, tv["player"]):
                break
            log.info("tv: nessun segno da %s, premo OK (%d)", tv["name"], press + 1)
            await self.ha.call_service("remote", "send_command", {"entity_id": tv["remote"], "command": ["select"]})
        if not plays:
            await self._until(fresh, 4, tv["player"])
            return "front" if self._front(tv, service) else "sent"
        if not await self._until(fresh, 12, tv["player"]):
            return "front" if self._front(tv, service) else "sent"
        if self._now(tv)["state"] == "paused":  # un OK di troppo può aver messo in pausa
            await self.ha.call_service("media_player", "media_play", {"entity_id": tv["player"]})
        return "playing" if await self._until(lambda: self._now(tv)["state"] in ACTIVE, 8, tv["player"]) else "front"

    def _front(self, tv: dict, service: str) -> bool:
        name, bundle = APPS[service]
        now = self._now(tv)
        return now["app_id"] == bundle or _norm(str(now["app"] or "")) == _norm(name)

    def _unreachable(self, tv: dict) -> str:
        return f"{tv['name']} non risponde a Home Assistant: non sono riuscito ad accenderla (spenta dalla corrente, fuori rete, o da ricollegare in Home Assistant)"

    # ---------- YouTube ----------

    async def _youtube(self, tv: dict, action: str, query: str, index: int) -> str:
        query = query.strip()
        if action == "search" or (action == "play" and query):
            if not query:
                return "manca cosa cercare (query)"
            try:
                self.results = await asyncio.wait_for(asyncio.to_thread(Video._search, query, 6), 25)
            except ImportError:
                return "ricerca YouTube non installata sul server (manca yt-dlp)"
            except Exception as err:  # noqa: BLE001 - l'errore torna al modello
                log.warning("tv: ricerca YouTube fallita: %r", err)
                return f"la ricerca su YouTube non è riuscita: {err or type(err).__name__}"
            if not self.results:
                return "nessun video trovato"
            index = index or 1
        if action == "search":
            rows = "\n".join(f"{i}. {r['title']} | {r['channel']} | " + ("in diretta" if r["live"] else _clock(r["duration"]) or "durata ignota") for i, r in enumerate(self.results, 1))
            if not await self._wake(tv):
                return self._unreachable(tv) + ". Risultati trovati comunque:\n" + rows
            try:
                await self._open(tv, "youtube://results?search_query=" + quote_plus(query), "youtube", False)
            except RuntimeError as err:
                return f"{tv['name']} non ha accettato la ricerca su YouTube ({err}). Risultati trovati comunque:\n" + rows
            return (f"ho mandato a {tv['name']} la ricerca di '{query}' su YouTube e la TV l'ha accettata; da qui non vedo lo schermo, quindi non posso confermare che la "
                    "lista sia visibile. Questi sono i risultati che ho trovato io, numerati (play con index per avviarne uno):\n" + rows)
        if not 1 <= index <= len(self.results):
            return "numero non valido: fai prima una ricerca (search), poi scegli un numero della lista" if not self.results else f"scegli un numero da 1 a {len(self.results)}"
        video = self.results[index - 1]
        if not await self._wake(tv):
            return self._unreachable(tv)
        try:
            how = await self._open(tv, f"youtube://watch/{video['id']}", "youtube", True)
        except RuntimeError as err:
            return f"{tv['name']} non ha accettato il video '{video['title']}': {err}"
        if how == "playing":
            return f"partito su {tv['name']}. " + self._describe(tv) + f" (chiesto: {video['title']}; se il titolo è diverso è la pubblicità prima del video)"
        if how == "front":
            return f"YouTube è aperto su {tv['name']} sul video '{video['title']}', ma non risulta in riproduzione. " + self._describe(tv)
        return f"ho mandato a {tv['name']} il video '{video['title']}' e la TV l'ha accettato, ma non risulta partito: YouTube può essere fermo sulla scelta del profilo, da fare col telecomando. " + self._describe(tv)

    # ---------- Netflix ----------

    async def _netflix(self, tv: dict, query: str, title_id: str) -> str:
        number = re.search(r"\d{5,}", title_id or "")
        query = query.strip()
        if not number and not query:
            return await self._app(tv, "Netflix")
        if not await self._wake(tv):
            return self._unreachable(tv)
        try:
            if number:
                how = await self._open(tv, f"https://www.netflix.com/title/{number.group()}", "netflix", True)
                if how == "playing":
                    return f"Netflix è partito su {tv['name']}. " + self._describe(tv)
                return (f"ho mandato a {tv['name']} quel titolo di Netflix e la TV l'ha accettato, ma non risulta in riproduzione: Netflix di solito si ferma sulla scelta del "
                        "profilo o sulla pagina del titolo, e lì serve il telecomando. " + self._describe(tv))
            await self._open(tv, "https://www.netflix.com/search?q=" + quote(query), "netflix", False)
        except RuntimeError as err:
            return f"{tv['name']} non ha accettato il link di Netflix ({err}). Non ho aperto niente"
        return (f"ho mandato a {tv['name']} Netflix con la ricerca di '{query}' e la TV l'ha accettato. Da qui non vedo lo schermo né il catalogo di Netflix: non posso scegliere "
                "né avviare il titolo, va scelto col telecomando (se Netflix chiede il profilo, la ricerca può non comparire). Non dire che il titolo è partito.")

    # ---------- Plex ----------

    def _plex_player(self, tv: dict) -> str | None:
        """Il lettore Plex di questa TV: quello dell'app per Apple TV che Home Assistant vede acceso."""
        alive = [e for e in self._plex if e in self.ha.states and self.ha.states[e].get("state") not in GONE]
        apple = [e for e in alive if "apple_tv" in e or "appletv" in _norm(str(self.ha.states[e].get("attributes", {}).get("friendly_name") or ""))]
        return (apple or [None])[0]

    async def _browse(self, entity: str, kind: str = "", content: str = "") -> dict:
        data = {"entity_id": entity, **({"media_content_type": kind, "media_content_id": content} if content else {})}
        return await self.ha.command("media_player/browse_media", **data) or {}

    async def _plex_items(self, entity: str) -> list[dict]:
        """Film e serie delle librerie Plex: titolo, tipo e riferimento per farli partire."""
        cached = self._library.get(entity)
        if cached and time.time() - cached[0] < 900:
            return cached[1]
        root = await self._browse(entity)
        libraries = [c for c in root.get("children") or [] if c.get("media_content_type") == "library" or c.get("media_class") == "directory" and c.get("can_expand")]
        items: list[dict] = []
        for lib in libraries:
            try:
                page = await self._browse(entity, lib["media_content_type"], lib["media_content_id"])
            except (RuntimeError, asyncio.TimeoutError) as err:
                log.warning("tv: libreria Plex %s non letta: %s", lib.get("title"), err)
                continue
            for c in page.get("children") or []:
                if c.get("media_content_type") in ("movie", "show") and c.get("title"):
                    items.append({"title": c["title"], "type": c["media_content_type"], "id": c["media_content_id"], "library": lib.get("title") or ""})
        if items:
            self._library[entity] = (time.time(), items)
        return items

    @staticmethod
    def _match(items: list[dict], query: str) -> list[dict]:
        """I titoli che corrispondono, dal migliore: uguale, contenuto, simile."""
        want = _norm(query)
        scored = []
        for it in items:
            have = _norm(it["title"])
            score = 1.0 if have == want else 0.9 if want and (want in have or have in want) else difflib.SequenceMatcher(None, want, have).ratio()
            if score >= 0.72:
                scored.append((score, -abs(len(have) - len(want)), it))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [x[2] for x in scored]

    async def _plex_play(self, tv: dict, query: str) -> str:
        query = query.strip()
        if not query:
            return "manca il titolo (query)"
        if not self._plex:
            return "Home Assistant non vede nessun lettore Plex: l'integrazione Plex non è attiva. Non ho avviato niente"
        if not await self._wake(tv):
            return self._unreachable(tv)
        if not self._plex_player(tv):  # l'app Plex va aperta: solo allora Home Assistant la vede e la può comandare
            try:
                await self.ha.call_service("media_player", "select_source", {"entity_id": tv["player"], "source": APPS["plex"][0]})
            except RuntimeError as err:
                return f"non sono riuscito ad aprire Plex su {tv['name']}: {err}"
            if not await self._until(lambda: self._plex_player(tv) is not None, 30, *self._plex):
                return (f"ho chiesto a {tv['name']} di aprire Plex, ma Home Assistant non vede l'app Plex di {tv['name']} come lettore (l'integrazione Plex di Home Assistant deve essere collegata al server, "
                        f"e nell'app Plex va lasciata attiva l'opzione per farsi comandare da altri dispositivi). Non ho avviato '{query}'")
        player = self._plex_player(tv)
        assert player
        try:
            items = await self._plex_items(player)
        except (RuntimeError, asyncio.TimeoutError) as err:
            return f"non sono riuscito a leggere le librerie di Plex da Home Assistant: {err}"
        if not items:
            return "Home Assistant non mi ha dato nessun film o serie dalle librerie di Plex. Non ho avviato niente"
        found = self._match(items, query)
        if not found:
            close = difflib.get_close_matches(query.lower(), [i["title"].lower() for i in items], 4, 0.5)
            return f"in Plex non trovo '{query}'" + (f". Titoli simili: {', '.join(close)}" if close else "")
        item = found[0]
        if len(found) > 1 and _norm(found[0]["title"]) != _norm(query) and _norm(found[1]["title"]) != _norm(found[0]["title"]):
            others = ", ".join(f["title"] for f in found[1:4])
            note = f" (in Plex ci sono anche: {others})"
        else:
            note = ""
        before = self.ha.states.get(player, {}).get("attributes", {}).get("media_title")
        payload = json.dumps({"library_name": item["library"], "title": item["title"], "resume": True}) if item["library"] else item["id"]
        try:
            await self.ha.call_service("media_player", "play_media", {"entity_id": player, "media_content_type": item["type"], "media_content_id": payload})
        except RuntimeError as err:
            log.warning("tv: Plex ha rifiutato %s, riprovo col riferimento diretto: %s", payload, err)
            try:
                await self.ha.call_service("media_player", "play_media", {"entity_id": player, "media_content_type": item["type"], "media_content_id": item["id"]})
            except RuntimeError as err2:
                return f"Plex non ha accettato la richiesta per '{item['title']}': {err2}"

        def playing() -> bool:
            s = self.ha.states.get(player, {})
            return s.get("state") in ACTIVE and (s.get("attributes", {}).get("media_title") != before or before is None or self._now(tv)["state"] in ACTIVE)

        if await self._until(playing, 25, player, tv["player"]):
            a = self.ha.states.get(player, {}).get("attributes", {})
            what = " - ".join(str(x) for x in (a.get("media_series_title"), a.get("media_title")) if x) or item["title"]
            return f"partito da Plex su {tv['name']}: {what}{note}"
        return f"ho chiesto a Plex di avviare '{item['title']}' su {tv['name']}, ma non risulta partito{note}. " + self._describe(tv)

    # ---------- App e comandi ----------

    async def _app(self, tv: dict, app: str) -> str:
        if not app.strip():
            return "manca quale app aprire (app)"
        if not await self._wake(tv):
            return self._unreachable(tv)
        sources = self._now(tv)["sources"]
        want = _norm(app)
        source = next((s for s in sources if _norm(s) == want), None) or next((s for s in sources if want in _norm(s) or _norm(s) in want), None)
        if not source:
            return f"su {tv['name']} non trovo l'app '{app}'. App installate: " + (", ".join(sources) or "nessuna riportata da Home Assistant")
        await self.ha.call_service("media_player", "select_source", {"entity_id": tv["player"], "source": source})
        return f"ho chiesto a {tv['name']} di aprire {source} e la TV ha accettato; da qui non vedo lo schermo (la TV dice quale app è aperta solo mentre riproduce qualcosa)"

    async def _command(self, tv: dict, action: str, volume: int | None) -> str:
        now = self._now(tv)
        if now["state"] in GONE or now["state"] == "standby":
            return f"niente da comandare. {self._describe(tv)}"
        if action == "volume":
            if volume is None:
                return "manca il volume (0-100)"
            level = max(0, min(100, volume)) / 100
            await self.ha.call_service("media_player", "volume_set", {"entity_id": tv["player"], "volume_level": level})
            if await self._until(lambda: self._now(tv)["volume"] is not None and abs(float(self._now(tv)["volume"]) - level) < 0.03, 5, tv["player"]):
                return f"volume di {tv['name']} a {round(level * 100)}"
            if self._now(tv)["volume"] is None:
                return f"ho mandato il volume a {tv['name']}, ma questa Apple TV non riporta il volume (lo regola il televisore o l'impianto audio): non posso dire se è cambiato"
            return f"ho chiesto il volume a {round(level * 100)}, ma {tv['name']} riporta {round(float(self._now(tv)['volume']) * 100)}"
        if action in KEYS:
            if not tv["remote"]:
                return f"{tv['name']} non ha un telecomando in Home Assistant"
            before = now["position"]
            await self.ha.call_service("remote", "send_command", {"entity_id": tv["remote"], "command": [KEYS[action]]})
            moved = await self._until(lambda: self._now(tv)["position"] != before, 5, tv["player"])
            return ("fatto. " if moved else "comando mandato, ma la posizione non risulta cambiata. ") + self._describe(tv)
        title = now["title"]
        await self.ha.call_service("media_player", SERVICES[action], {"entity_id": tv["player"]})
        test = {
            "pause": lambda: self._now(tv)["state"] not in ACTIVE,
            "resume": lambda: self._now(tv)["state"] in ACTIVE,
            "stop": lambda: self._now(tv)["state"] not in ACTIVE,
        }.get(action, lambda: self._now(tv)["title"] != title)
        if await self._until(test, 6, tv["player"]):
            return "fatto. " + self._describe(tv)
        if action == "stop":  # molte app della Apple TV ignorano lo stop: almeno si ferma il video
            await self.ha.call_service("media_player", "media_pause", {"entity_id": tv["player"]})
            if await self._until(test, 6, tv["player"]):
                return "questa app non accetta lo stop: ho messo in pausa, il video è fermo ma l'app resta aperta. " + self._describe(tv)
        return "comando mandato, ma lo stato della TV non è cambiato. " + self._describe(tv)

    async def run(self, action: str, service: str = "", query: str = "", index: int = 0, app: str = "", where: str = "", volume: int | None = None, title_id: str = "") -> str:
        await self._load()
        if action == "devices":
            return "TV: " + "; ".join(self._describe(t) + (f" [{t['room']}]" if t["room"] else "") for t in self._tvs) if self._tvs else "in Home Assistant non c'è nessuna Apple TV"
        tv = self._pick(where)
        if isinstance(tv, str):
            return tv
        if action == "status":
            return self._describe(tv)
        if action == "on":
            return f"{tv['name']} è accesa. " + self._describe(tv) if await self._wake(tv) else self._unreachable(tv)
        if action == "off":
            if self._now(tv)["state"] in (*GONE, "standby"):
                return "già spenta. " + self._describe(tv)
            await self.ha.call_service("media_player", "turn_off", {"entity_id": tv["player"]})
            off = await self._until(lambda: self._now(tv)["state"] in (*GONE, "standby"), 12, tv["player"])
            return ("spenta. " if off else "ho chiesto di spegnerla, ma risulta ancora accesa. ") + self._describe(tv)
        if action in SERVICES or action in KEYS or action == "volume":
            return await self._command(tv, action, volume)
        if action == "open":
            return await self._app(tv, app or APPS.get(service, ("",))[0])
        if action in ("play", "search"):
            if service == "youtube":
                return await self._youtube(tv, action, query, index)
            if service == "netflix":
                return await self._netflix(tv, query, title_id)
            if service == "plex":
                if action == "search":
                    return "su Plex usa play con il titolo: se non c'è ti dico i titoli simili"
                return await self._plex_play(tv, query)
            return "manca il servizio (service): plex, youtube o netflix"
        return f"azione sconosciuta: {action}"
