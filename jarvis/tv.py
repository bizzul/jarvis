"""Film, serie e video sulle TV di casa (le Apple TV), attraverso Home Assistant.

- YouTube: la ricerca la fa Jarvis (yt-dlp, come per i display), il video parte sulla TV con un link
  `youtube://watch/<id>`; la pagina dei risultati si apre con il link del sito.
- Netflix: si può aprire un titolo solo conoscendone il numero (netflix.com/title/<numero>); altrimenti
  si apre l'app sulla ricerca. Da qui non si vede il catalogo: lo si dice.
- Infuse: se sulla TV c'è Infuse (collegato al server Plex), i titoli di Plex partono da lì, con i link
  ufficiali `infuse://movie/<id TMDB>?play` e `infuse://series/<id>-<stagione>-<episodio>?play`. Il numero
  di TMDB si cerca per titolo (TMDB con la chiave JARVIS_TMDB_KEY, altrimenti Wikidata): esce solo il titolo.
- Jellyfin: se in Home Assistant c'è l'integrazione Jellyfin, film e serie di casa partono da lì: il titolo
  si cerca nelle librerie sfogliate da Home Assistant e si avvia sull'app Swiftfin della TV, che Home
  Assistant vede come lettore e che accetta comandi. Si controlla che il lettore riproduca proprio quel titolo.
- Plex: il titolo si cerca nelle librerie che Home Assistant vede (integrazione Plex, sfogliata da un
  lettore qualsiasi che la offre) e si apre sulla TV con un link `plex://play/?metadataKey=...`. L'app Plex
  della Apple TV non si fa comandare da Home Assistant come lettore.

Ogni comando viene controllato sullo stato che Home Assistant riporta per la TV: la risposta dice che cosa
risulta davvero, non che cosa è stato chiesto.
"""

import asyncio
import difflib
import logging
import re
import time
from urllib.parse import quote, quote_plus

from . import net
from .ha import HomeAssistant
from .media import Video, _norm

log = logging.getLogger("jarvis.tv")

APPS = {  # servizio -> (nome dell'app, identificativo su tvOS)
    "youtube": ("YouTube", "com.google.ios.youtube"),
    "netflix": ("Netflix", "com.netflix.Netflix"),
    "plex": ("Plex", "com.plexapp.plex"),
    "infuse": ("Infuse", "com.firecore.infuse"),
    "jellyfin": ("Swiftfin", "org.jellyfin.swiftfin"),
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
    def __init__(self, ha: HomeAssistant, tmdb_key: str = "") -> None:
        self.ha, self.tmdb_key = ha, tmdb_key
        self.room = ""  # stanza da cui arriva la richiesta in corso (la imposta il server)
        self.results: list[dict] = []  # ultima ricerca su YouTube
        self._tvs: list[dict] = []
        self._read = 0.0
        self._library: tuple[float, list[dict]] | None = None  # i titoli di Plex, riletti ogni quarto d'ora
        self._door = ""  # il lettore da cui si sfoglia Plex
        self._ids: dict[tuple[str, str], tuple[int, str]] = {}  # (tipo, titolo) -> numero e titolo su TMDB
        self._jf: list[str] = []  # i lettori dell'integrazione Jellyfin (le app Swiftfin e simili)
        self._jf_library: tuple[float, list[dict]] | None = None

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
        self._jf = [e["entity_id"] for e in registry if e.get("platform") == "jellyfin" and not e.get("disabled_by") and e["entity_id"].startswith("media_player.")]
        tvs = []
        for d in devices.values():
            player = d.get("media_player")
            if player and player in self.ha.states:
                name = str(self.ha.states[player].get("attributes", {}).get("friendly_name") or player)
                tvs.append({"name": name, "player": player, "remote": d.get("remote"), "room": self.ha.entity_area.get(player, "")})
        tvs.sort(key=self._rank)  # prima quelle che Home Assistant raggiunge
        self._tvs = tvs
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

        # gli OK servono alla conferma di tvOS e alla scelta del profilo di YouTube e Netflix; in Plex farebbero
        # partire il titolo che capita sotto il cursore e in Infuse aprono la ricerca, quindi lì non si preme mai
        for press in range(0 if inside or not tv["remote"] or service in ("plex", "infuse") else 2 if plays else 1):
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
        return now["app_id"] == bundle or _norm(name) in _norm(str(now["app"] or "")) or str(now["app_id"] or "").startswith(bundle)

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

    # ---------- Jellyfin ----------

    def _jf_state(self, entity: str) -> dict:
        s = self.ha.states.get(entity, {})
        return {"state": s.get("state"), **{k: s.get("attributes", {}).get(k) for k in ("media_content_id", "media_title", "media_series_title", "media_position_updated_at")}}

    def _jf_player(self, tv: dict) -> str | None:
        """Il lettore Jellyfin che è l'app di questa TV: quello collegato, col nome della TV o di una Apple TV."""
        live = [e for e in self._jf if self._jf_state(e)["state"] not in GONE]
        def named(e: str) -> bool:
            name = _norm(e.split(".", 1)[1] + str(self.ha.states.get(e, {}).get("attributes", {}).get("friendly_name") or ""))
            return "appletv" in name or _norm(tv["name"]) in name
        return next((e for e in live if named(e)), None)

    async def _jf_items(self) -> list[dict]:
        """Film e serie di Jellyfin, come li vede Home Assistant (sfogliati da un lettore Jellyfin collegato)."""
        if self._jf_library and time.time() - self._jf_library[0] < 900:
            return self._jf_library[1]
        door = next((e for e in self._jf if self._jf_state(e)["state"] not in GONE), None)
        if not door:
            raise RuntimeError("nessuna app Jellyfin è collegata in questo momento")
        items: list[dict] = []
        async def walk(kind: str, content: str, library: str, depth: int) -> None:
            page = await self._browse(door, kind, content)
            for c in page.get("children") or []:
                what, cid = c.get("media_content_type"), str(c.get("media_content_id") or "")
                if what in ("movie", "tvshow") and c.get("title") and cid:
                    items.append({"title": c["title"], "type": "movie" if what == "movie" else "show", "key": cid, "library": library})
                elif c.get("can_expand") and depth < 2 and c.get("media_class") == "directory":  # una cartella con dentro i film (una trilogia)
                    try:
                        await walk(str(what), cid, library, depth + 1)
                    except (RuntimeError, asyncio.TimeoutError) as err:  # una cartella che Jellyfin non apre non ferma le altre
                        log.info("tv: cartella Jellyfin %s saltata: %s", c.get("title"), err)
        root = await self._browse(door)
        for lib in root.get("children") or []:
            if lib.get("media_content_type") == "collection" and _norm(str(lib.get("title") or "")) not in ("music", "musica"):
                try:
                    await walk("collection", str(lib["media_content_id"]), str(lib.get("title") or ""), 0)
                except (RuntimeError, asyncio.TimeoutError) as err:
                    log.warning("tv: libreria Jellyfin %s non letta: %s", lib.get("title"), err)
        log.info("tv: Jellyfin, %d titoli letti da %s", len(items), door)
        if items:
            self._jf_library = (time.time(), items)
        return items

    async def _jf_episode(self, door: str, show: dict, season: int, episode: int) -> tuple[str, str] | str:
        """(numero in Jellyfin, descrizione) dell'episodio chiesto, oppure perché non lo trovo."""
        number = lambda title: int((re.findall(r"\d+", str(title)) or ["0"])[-1])  # noqa: E731
        seasons = [c for c in (await self._browse(door, "tvshow", show["key"])).get("children") or [] if c.get("media_content_id")]
        chosen = next((c for c in seasons if number(c.get("title")) == (season or 1)), None)
        if not chosen:
            return f"di '{show['title']}' non trovo la stagione {season or 1} (ci sono: " + ", ".join(str(c.get("title")) for c in seasons[:12]) + ")"
        episodes = [c for c in (await self._browse(door, str(chosen.get("media_content_type")), str(chosen["media_content_id"]))).get("children") or [] if c.get("media_content_id")]
        if not 1 <= (episode or 1) <= len(episodes):
            return f"la stagione {season or 1} di '{show['title']}' ha {len(episodes)} episodi: il {episode} non c'è"
        ep = episodes[(episode or 1) - 1]  # Home Assistant li dà in ordine
        return str(ep["media_content_id"]), f"{show['title']}, {chosen.get('title')}, episodio {episode or 1}: {ep.get('title')}"

    async def _jf_play(self, tv: dict, query: str, season: int = 0, episode: int = 0) -> str:
        query = query.strip()
        if not query:
            return "manca il titolo (query)"
        if not await self._wake(tv):
            return self._unreachable(tv)
        player = self._jf_player(tv)
        cold = player is None
        # Swiftfin va portato in primo piano comunque: Jellyfin tiene «collegata» per un po' anche un'app rimasta dietro, che non riproduce
        source = next((s for s in self._now(tv)["sources"] if _norm(s) in ("swiftfin", "jellyfin")), None)
        if source and not (self._now(tv)["app"] and self._front(tv, "jellyfin")):
            await self.ha.call_service("media_player", "select_source", {"entity_id": tv["player"], "source": source})
        elif not source and not player:
            return f"su {tv['name']} non trovo l'app Swiftfin (quella di Jellyfin): va installata e collegata al server. Non ho avviato niente"
        if not player:  # l'app era chiusa: ci mette un po' a collegarsi al server
            began = time.time()
            await self._until(lambda: self._jf_player(tv) is not None, 75, *self._jf)
            player = self._jf_player(tv)
            log.info("tv: Swiftfin %s dopo %.0f s", "collegato" if player else "non collegato", time.time() - began)
            if not player:
                return (f"ho aperto Swiftfin su {tv['name']}, ma dopo più di un minuto Jellyfin non vede ancora la TV come lettore (forse l'app chiede l'utente). "
                        "Non ho avviato niente")
        await asyncio.sleep(4 if cold else 1.5)  # appena aperta, l'app non ascolta ancora i comandi
        try:
            items = await asyncio.wait_for(self._jf_items(), 60)
        except (RuntimeError, asyncio.TimeoutError) as err:
            return f"non sono riuscito a leggere le librerie di Jellyfin da Home Assistant: {err or 'tempo scaduto'}. Non ho avviato niente"
        found = self._match(items, query)
        if not found:
            close = difflib.get_close_matches(query.lower(), [i["title"].lower() for i in items], 4, 0.5)
            return f"in Jellyfin non trovo '{query}'" + (f". Titoli simili: {', '.join(close)}" if close else "") + ". Non ho avviato niente"
        item = found[0]
        note = ""
        if len(found) > 1 and _norm(item["title"]) != _norm(query):
            note = " (in Jellyfin ci sono anche: " + ", ".join(f["title"] for f in found[1:4]) + ")"
        key, what, kind = item["key"], item["title"], "movie"
        if item["type"] == "show":
            try:
                ep = await self._jf_episode(player, item, season, episode)
            except (RuntimeError, asyncio.TimeoutError) as err:
                return f"non sono riuscito a leggere gli episodi di '{item['title']}': {err or 'tempo scaduto'}. Non ho avviato niente"
            if isinstance(ep, str):
                return ep + ". Non ho avviato niente"
            (key, what), kind = ep, "episode"
        if self._jf_state(player)["state"] in (*ACTIVE, "paused"):  # prima si chiude quello che sta andando: un comando sopra l'altro confonde l'app
            await self.ha.call_service("media_player", "media_stop", {"entity_id": player})
            await self._until(lambda: self._jf_state(player)["state"] not in (*ACTIVE, "paused"), 8, player)
            await asyncio.sleep(1.5)
        try:
            await self.ha.call_service("media_player", "play_media", {"entity_id": player, "media_content_type": kind, "media_content_id": key})
        except RuntimeError as err:
            return f"Swiftfin su {tv['name']} non ha accettato il comando ({err}). Non è partito niente. " + self._describe(tv)
        on_air = lambda: self._jf_state(player)["state"] in ACTIVE and self._jf_state(player)["media_content_id"] == key  # noqa: E731
        if not await self._until(on_air, 12, player, tv["player"]):  # un comando arrivato troppo presto va perso: lo si ripete una volta
            log.info("tv: Jellyfin, %s non partito al primo comando, riprovo", what)
            try:
                await self.ha.call_service("media_player", "play_media", {"entity_id": player, "media_content_type": kind, "media_content_id": key})
            except RuntimeError as err:
                log.info("tv: secondo comando rifiutato: %s", err)
        if await self._until(on_air, 20, player, tv["player"]):
            await asyncio.sleep(4)  # deve restare in riproduzione, non solo passarci
            try:
                await self.ha.call_service("homeassistant", "update_entity", {"entity_id": [player, tv["player"]]})
            except RuntimeError:
                pass
            await asyncio.sleep(1)
            front = self._now(tv)["app"]
            if on_air() and (not front or self._front(tv, "jellyfin")):
                return f"partito da Jellyfin su {tv['name']}: {what}{note}"
            return (f"'{what}' era partito da Jellyfin su {tv['name']} ma dopo pochi secondi non risulta più in riproduzione"
                    + (f" (in primo piano c'è {front})" if front else "") + f"{note}. Non dire che è partito. " + self._describe(tv))
        now = self._jf_state(player)
        return (f"ho mandato '{what}' a Swiftfin su {tv['name']}, ma Jellyfin non lo riporta in riproduzione (stato: {now['state']}"
                + (f", titolo: {now['media_title']}" if now["media_title"] else "") + f"){note}. Non dire che è partito")

    # ---------- Plex ----------

    async def _browse(self, entity: str, kind: str = "", content: str = "") -> dict:
        data = {"entity_id": entity, **({"media_content_type": kind, "media_content_id": content} if kind else {})}
        return await self.ha.command("media_player/browse_media", **data) or {}

    async def _plex_door(self) -> str | None:
        """Un lettore di Home Assistant da cui si può sfogliare Plex (i display Cast lo offrono): serve solo a leggere le librerie."""
        if self._door and self.ha.states.get(self._door, {}).get("state") not in (None, "unavailable"):
            return self._door
        for entity, state in self.ha.states.items():
            if not entity.startswith("media_player.") or state.get("state") in (None, "unavailable") or not int(state.get("attributes", {}).get("supported_features") or 0) & 131072:
                continue
            try:
                root = await self._browse(entity)
            except (RuntimeError, asyncio.TimeoutError):
                continue
            if any(c.get("media_content_type") == "plex" for c in root.get("children") or []):
                self._door = entity
                return entity
        return None

    async def _plex_items(self) -> list[dict]:
        """Film e serie delle librerie Plex, come li vede Home Assistant: titolo, tipo, numero in Plex, server."""
        if self._library and time.time() - self._library[0] < 900:
            return self._library[1]
        door = await self._plex_door()
        if not door:
            raise RuntimeError("Home Assistant non offre Plex da nessun lettore (integrazione Plex scollegata?)")
        root = await self._browse(door, "plex", "")
        items: list[dict] = []
        for lib in root.get("children") or []:
            if lib.get("media_content_type") != "library" or lib.get("children_media_class") not in ("movie", "tv_show"):
                continue
            try:
                page = await self._browse(door, "library", lib["media_content_id"])
            except (RuntimeError, asyncio.TimeoutError) as err:
                log.warning("tv: libreria Plex %s non letta: %s", lib.get("title"), err)
                continue
            for c in page.get("children") or []:
                found = re.fullmatch(r"plex://([^/]+)/(\d+)", str(c.get("media_content_id") or ""))
                if found and c.get("title") and c.get("media_content_type") in ("movie", "show"):
                    items.append({"title": c["title"], "type": c["media_content_type"], "server": found.group(1), "key": found.group(2), "library": lib.get("title") or ""})
        log.info("tv: Plex, %d titoli letti da %s", len(items), door)
        if items:
            self._library = (time.time(), items)
        return items

    @staticmethod
    def _match(items: list[dict], query: str) -> list[dict]:
        """I titoli che corrispondono, dal migliore: uguale, contenuto, simile."""
        want = _norm(query)
        words = lambda text: set(re.findall(r"[a-z0-9]+", text.lower()))  # noqa: E731
        asked = words(query)
        scored = []
        for it in items:
            have = _norm(it["title"])
            whole = bool(asked) and asked <= words(it["title"])  # tutte le parole chieste, anche in un nome di file («The.Matrix.4.Resurrections.2021…»)
            score = 1.0 if have == want else 0.95 if want and (want in have or whole) else 0.85 if have and have in want else difflib.SequenceMatcher(None, want, have).ratio()
            if score >= 0.72:
                scored.append((score, -abs(len(have) - len(want)), it))
        scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
        return [x[2] for x in scored]

    async def _plex_play(self, tv: dict, query: str, season: int = 0, episode: int = 0) -> str:
        query = query.strip()
        if not query:
            return "manca il titolo (query)"
        try:
            items = await asyncio.wait_for(self._plex_items(), 60)
        except (RuntimeError, asyncio.TimeoutError) as err:
            return f"non sono riuscito a leggere le librerie di Plex da Home Assistant: {err or 'tempo scaduto'}. Non ho avviato niente"
        if not items:
            return "Home Assistant non mi ha dato nessun film o serie dalle librerie di Plex. Non ho avviato niente"
        found = self._match(items, query)
        if not found:
            close = difflib.get_close_matches(query.lower(), [i["title"].lower() for i in items], 4, 0.5)
            return f"in Plex non trovo '{query}'" + (f". Titoli simili: {', '.join(close)}" if close else "") + ". Non ho avviato niente"
        item = found[0]
        note = ""
        if len(found) > 1 and _norm(item["title"]) != _norm(query):
            note = " (in Plex ci sono anche: " + ", ".join(f["title"] for f in found[1:4]) + ")"
        if not await self._wake(tv):
            return self._unreachable(tv)
        def on_air() -> bool:  # la TV sta riproducendo proprio quel titolo, da Plex
            now = self._now(tv)
            said = _norm(" ".join(str(x) for x in (now["title"], now["series"], now["artist"]) if x))
            return self._front(tv, "plex") and now["state"] in ACTIVE and bool(said) and (_norm(item["title"]) in said or said in _norm(item["title"]))

        tried = []
        # 0) Infuse, se c'è: è l'unico che oggi si lascia indicare un titolo preciso su Apple TV
        if any(_norm(src).startswith("infuse") for src in self._now(tv)["sources"]):
            ok, said = await self._infuse(tv, item["title"], item["type"], season, episode)
            if ok:
                return said + note
            if "Infuse è aperto" in said or "ha accettato il link di Infuse" in said:  # Infuse è sullo schermo: non lo si copre con Plex
                return f"'{item['title']}' c'è in Plex{note}, ma non risulta partito su {tv['name']}: {said}. Non dire che è partito. " + self._describe(tv)
            tried.append(said)
        elif season or episode:
            tried.append("senza Infuse sulla TV non posso scegliere stagione ed episodio")
        # 1) l'app Plex della TV, quando Home Assistant la vede come lettore e accetta comandi
        client = next((e for e, st in self.ha.states.items() if e.startswith("media_player.plex_") and "apple_tv" in e and st.get("state") not in GONE), None)
        if client:
            try:
                await self.ha.call_service("media_player", "play_media", {"entity_id": client, "media_content_type": item["type"], "media_content_id": '{"plex_key": %s}' % item["key"]})
                if await self._until(on_air, 20, tv["player"], client):
                    return f"partito da Plex su {tv['name']}: " + self._describe(tv) + note
                tried.append("l'app Plex ha ricevuto il comando ma il titolo non è partito")
            except RuntimeError as err:
                log.info("tv: l'app Plex non accetta comandi: %s", err)
                tried.append("l'app Plex della TV non accetta comandi da fuori")
        # 2) il link diretto (alcune versioni dell'app Plex per Apple TV lo ignorano)
        url = f"plex://play/?metadataKey={quote('/library/metadata/' + item['key'], safe='')}&server={item['server']}"
        try:
            await self._open(tv, url, "plex", True)
        except RuntimeError as err:
            tried.append(f"la TV ha rifiutato il link di Plex ({err})")
        else:
            if await self._until(on_air, 15, tv["player"]):
                return f"partito da Plex su {tv['name']}: " + self._describe(tv) + note
            tried.append("la TV ha accettato il link di Plex ma il titolo non è partito")
        return (f"'{item['title']}' c'è in Plex{note}, ma non sono riuscito a farlo partire su {tv['name']}: " + "; ".join(tried) + ". Il titolo va "
                "avviato col telecomando. Non dire che è partito. " + self._describe(tv))

    # ---------- Infuse ----------

    async def _tmdb(self, title: str, kind: str) -> tuple[int, str] | None:
        """Il numero che TMDB dà a un film («movie») o a una serie («show»), cercato per titolo. Esce solo il titolo."""
        key = (kind, _norm(title))
        if key in self._ids:
            return self._ids[key]
        dated = re.fullmatch(r"(.+?)\s*\((\d{4})\)\s*", title)  # in Plex molti titoli hanno l'anno: «The Matrix (1999)»
        title, year = (dated.group(1), dated.group(2)) if dated else (title, "")
        found = None
        async with net.session(12) as http:
            if self.tmdb_key:
                bearer = "." in self.tmdb_key  # la chiave lunga («token di lettura») va nell'intestazione, quella corta nell'indirizzo
                params = {"query": title, "language": "it-IT", **({"year": year} if year else {}), **({} if bearer else {"api_key": self.tmdb_key})}
                async with http.get(f"https://api.themoviedb.org/3/search/{'movie' if kind == 'movie' else 'tv'}", params=params,
                                    headers={"Authorization": f"Bearer {self.tmdb_key}"} if bearer else {}) as resp:
                    if resp.status >= 400:
                        raise RuntimeError(f"TMDB ha risposto {resp.status}")
                    results = (await resp.json()).get("results") or []
                names = lambda r: [_norm(str(r.get(k) or "")) for k in ("title", "name", "original_title", "original_name")]  # noqa: E731
                best = next((r for r in results if _norm(title) in names(r)), results[0] if results else None)
                if best:
                    found = (int(best["id"]), str(best.get("title") or best.get("name") or title))
            else:
                agent = {"User-Agent": "home-assistant-helper/1.0"}
                api = "https://www.wikidata.org/w/api.php"
                async with http.get(api, params={"action": "wbsearchentities", "search": title, "language": "en", "uselang": "en", "format": "json", "limit": "10"}, headers=agent) as resp:
                    hits = (await resp.json()).get("search") or []
                if len(hits) < 3:
                    async with http.get(api, params={"action": "wbsearchentities", "search": title, "language": "it", "uselang": "it", "format": "json", "limit": "10"}, headers=agent) as resp:
                        hits += (await resp.json()).get("search") or []
                if hits:
                    async with http.get(api, params={"action": "wbgetentities", "ids": "|".join(h["id"] for h in hits), "props": "claims", "format": "json"}, headers=agent) as resp:
                        entities = (await resp.json()).get("entities") or {}
                    prop = "P4947" if kind == "movie" else "P4983"
                    for h in sorted(hits, key=lambda h: not (year and year in str(h.get("description") or ""))):  # prima quello dell'anno giusto
                        claim = (entities.get(h["id"], {}).get("claims") or {}).get(prop)
                        if claim:
                            found = (int(claim[0]["mainsnak"]["datavalue"]["value"]), str(h.get("label") or title))
                            break
        if found:
            self._ids[key] = found
        return found

    async def _infuse(self, tv: dict, title: str, kind: str, season: int, episode: int) -> tuple[bool, str]:
        """Fa partire da Infuse un film o un episodio. (partito davvero?, che cosa dire)."""
        try:
            hit = await self._tmdb(title, kind)
        except (RuntimeError, asyncio.TimeoutError, OSError, ValueError, KeyError) as err:
            log.warning("tv: numero TMDB di %r non trovato: %r", title, err)
            return False, f"non sono riuscito a cercare il numero di '{title}' nel catalogo dei film ({err or type(err).__name__})"
        if not hit:
            return False, f"non trovo '{title}' nel catalogo dei film (TMDB), quindi non posso indicarlo a Infuse"
        number, label = hit
        if kind == "movie":
            url, what = f"infuse://movie/{number}?play", label
        elif season and episode:
            url, what = f"infuse://series/{number}-{season}-{episode}?play", f"{label}, stagione {season} episodio {episode}"
        elif season:
            url, what = f"infuse://series/{number}-{season}?play", f"{label}, stagione {season}"
        else:
            url, what = f"infuse://series/{number}?play", label
        try:
            how = await self._open(tv, url, "infuse", True)
        except RuntimeError as err:
            return False, f"la TV ha rifiutato il link di Infuse ({err})"
        now = self._now(tv)
        if how == "playing":
            said = _norm(" ".join(str(x) for x in (now["title"], now["series"], now["artist"]) if x))
            same = bool(said) and any(_norm(t) and (_norm(t) in said or said in _norm(t)) for t in (re.sub(r"\s*\(\d{4}\)\s*$", "", title), label))
            return True, f"partito da Infuse su {tv['name']}: " + self._describe(tv) + ("" if same else f" (chiesto: {what}; controlla che il titolo riportato sia quello)")
        if how == "front":
            return False, f"Infuse è aperto su '{what}' ma non risulta in riproduzione"
        return False, f"la TV ha accettato il link di Infuse per '{what}' ma non risulta partito (di solito Infuse mostra la scheda del film con «Cerca»: vuol dire che nella sua libreria quel titolo non è ancora abbinato al catalogo)"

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

    async def run(self, action: str, service: str = "", query: str = "", index: int = 0, app: str = "", where: str = "", volume: int | None = None, title_id: str = "",
                  season: int = 0, episode: int = 0) -> str:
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
            if service in ("plex", "jellyfin") and self._jf:  # con Jellyfin in casa, film e serie partono da lì
                if action == "search":
                    try:
                        items = await asyncio.wait_for(self._jf_items(), 60)
                    except (RuntimeError, asyncio.TimeoutError) as err:
                        return f"non riesco a leggere le librerie di Jellyfin adesso ({err or 'tempo scaduto'}): le vedo solo con Swiftfin aperto sulla TV"
                    found = self._match(items, query) if query.strip() else []
                    if not found:
                        return f"in Jellyfin non trovo '{query}' ({len(items)} titoli tra film e serie)"
                    return "In Jellyfin: " + "; ".join(f"{f['title']} ({'film' if f['type'] == 'movie' else 'serie'})" for f in found[:8])
                return await self._jf_play(tv, query, season, episode)
            if service in ("plex", "jellyfin"):
                if action == "search":  # solo guardare che cosa c'è, senza toccare la TV
                    try:
                        items = await asyncio.wait_for(self._plex_items(), 60)
                    except (RuntimeError, asyncio.TimeoutError) as err:
                        return f"non sono riuscito a leggere le librerie di Plex da Home Assistant: {err or 'tempo scaduto'}"
                    found = self._match(items, query) if query.strip() else []
                    if not found:
                        return f"in Plex non trovo '{query}' ({len(items)} titoli tra film e serie)"
                    return "In Plex: " + "; ".join(f"{f['title']} ({'film' if f['type'] == 'movie' else 'serie'})" for f in found[:8])
                return await self._plex_play(tv, query, season, episode)
            return "manca il servizio (service): plex, youtube o netflix"
        return f"azione sconosciuta: {action}"
