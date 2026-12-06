"""Musica di casa: i brani della libreria Jellyfin, sulle casse Chromecast oppure nella pagina di Jarvis.

Home Assistant fa da porta: elenca artisti, album e brani (media-source://jellyfin/…) e manda il brano alla cassa.
La coda la tiene Jarvis: finito un brano manda il successivo. Ogni comando è verificato dallo stato vero.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import logging
import re
import secrets
import time
from datetime import datetime
from pathlib import Path

from .events import Bus
from .ha import HomeAssistant

log = logging.getLogger("jarvis.local_music")

SOURCE = "media-source://jellyfin"
WEB_WORDS = ("web", "browser", "pagina", "qui", "schermo", "jarvis", "telefono", "computer", "pc", "tablet", "display")
ROOMS = {"soggiorno": "living", "salotto": "living", "bagno": "bath", "cucina": "kitchen", "camera": "bedroom", "giardino": "yard", "ingresso": "entry", "atrio": "atrio"}
QUEUE_MAX = 300


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text).lower())


def _score(query: str, title: str) -> float:
    """Quanto un titolo corrisponde a ciò che è stato chiesto: uguale, contenuto, simile."""
    want, have = _norm(query), _norm(title)
    if not want or not have:
        return 0.0
    if have == want:
        return 1.0
    asked, there = set(re.findall(r"[a-z0-9]+", query.lower())), set(re.findall(r"[a-z0-9]+", title.lower()))
    if want in have or (asked and asked <= there):
        return 0.95 - min(0.1, (len(have) - len(want)) / 400)  # tra due che lo contengono vince il più corto
    if len(have) >= 4 and have in want:
        return 0.85
    return difflib.SequenceMatcher(None, want, have).ratio()


class LocalMusic:
    def __init__(self, ha: HomeAssistant, bus: Bus, data_dir: str) -> None:
        self.picks = None  # Picks: le scelte sullo schermo (lo collega il server)
        self.ha, self.bus = ha, bus
        self.origin = ""  # pagina che ha fatto la richiesta in corso; vuoto = speaker di casa
        self.room = ""  # stanza da cui arriva la richiesta in corso
        self.has_display = lambda room: False  # c'è un display a parete collegato in quella stanza? (lo collega il server)
        self.key = secrets.token_urlsafe(18)  # chi ha questa chiave può ascoltare i brani in coda (la pagina di Jarvis)
        self._file = Path(data_dir) / "local_music.json"
        self._session_file = Path(data_dir) / "local_music_session.json"
        self._lib: dict | None = None
        self._building: asyncio.Task | None = None
        self._speakers: list[dict] = []
        self._read = 0.0
        self.queue: list[dict] = []
        self.index = 0
        self.target: dict | None = None  # {"kind": "cast", "entity", "name"} oppure {"kind": "web", "for", "room", "name"}
        self.state = "idle"  # idle, playing, paused
        self._pos, self._at, self._dur = 0.0, 0.0, 0.0  # punto del brano, quando è stato letto, durata
        self._seen = asyncio.Event()  # la pagina ha detto che il brano suona
        self._web_error = ""
        self._watch: asyncio.Task | None = None
        self._base = ""  # indirizzo di Jellyfin, letto dal primo brano
        self._covers: dict[str, str] = {}  # album -> indirizzo della copertina (vuoto = non c'è)
        self.restore()

    # ---------- Ciò che suona resta anche se Jarvis si riavvia ----------

    def _save(self) -> None:
        try:
            self._session_file.write_text(json.dumps({"key": self.key, "queue": self.queue, "index": self.index, "target": self.target, "state": self.state,
                                                      "pos": self._pos, "at": self._at, "dur": self._dur, "base": self._base}, ensure_ascii=False))
        except OSError as err:
            log.info("musica di casa: coda non salvata: %s", err)

    def restore(self) -> None:
        """Dopo un riavvio: la coda, dove suonava e la chiave con cui la pagina sta leggendo il brano."""
        try:
            d = json.loads(self._session_file.read_text())
        except (OSError, ValueError):
            return
        if not d.get("queue") or d.get("state") == "idle" or not d.get("target"):
            return
        self.key, self.queue, self.index, self.target, self.state = d["key"], d["queue"], int(d["index"]), d["target"], d["state"]
        self._pos, self._at, self._dur, self._base = float(d.get("pos") or 0), float(d.get("at") or 0), float(d.get("dur") or 0), str(d.get("base") or "")
        log.info("musica di casa: ripresa la coda di prima del riavvio (%d brani, su %s)", len(self.queue), self.target["name"])

    # ---------- Libreria ----------

    async def _browse(self, content: str) -> list[dict]:
        return (await self.ha.command("media_source/browse_media", media_content_id=content) or {}).get("children") or []

    @staticmethod
    def _id(child: dict) -> str:
        return str(child.get("media_content_id") or "").rsplit("/", 1)[-1]

    async def _artists(self) -> list[dict]:
        """Gli artisti delle librerie di musica (una chiamata sola: è veloce)."""
        out = []
        for lib in await self._browse(SOURCE):
            kids = await self._browse(str(lib["media_content_id"]))
            if kids and kids[0].get("media_class") == "artist":
                out += [{"id": self._id(k), "title": str(k.get("title") or "")} for k in kids if k.get("media_class") == "artist"]
        return out

    async def _artist_tracks(self, artist: dict, sem: asyncio.Semaphore | None = None) -> tuple[list[dict], list[dict]]:
        """(album, brani) di un artista, nell'ordine di Jellyfin."""
        sem = sem or asyncio.Semaphore(4)
        albums, tracks = [], []

        async def kids(cid: str) -> list[dict]:
            async with sem:
                try:
                    return await self._browse(f"{SOURCE}/{cid}")
                except (RuntimeError, asyncio.TimeoutError) as err:
                    log.info("musica di casa: %s non letto: %s", cid, err)
                    return []

        for k in await kids(artist["id"]):
            if k.get("media_class") == "album":
                album = {"id": self._id(k), "title": str(k.get("title") or ""), "artist": artist["title"]}
                albums.append(album)
                for t in await kids(album["id"]):
                    if t.get("can_play"):
                        tracks.append({"id": self._id(t), "title": str(t.get("title") or ""), "album": album["title"], "album_id": album["id"], "artist": artist["title"]})
            elif k.get("can_play"):
                tracks.append({"id": self._id(k), "title": str(k.get("title") or ""), "album": "", "album_id": "", "artist": artist["title"]})
        return albums, tracks

    async def _build(self) -> None:
        """Legge tutta la libreria (artisti, album, brani) e la tiene su disco: serve per cercare album e brani."""
        started = time.time()
        try:
            artists = await self._artists()
            sem = asyncio.Semaphore(4)
            parts = await asyncio.gather(*(self._artist_tracks(a, sem) for a in artists))
            lib = {"at": time.time(), "artists": artists, "albums": [x for p in parts for x in p[0]], "tracks": [x for p in parts for x in p[1]]}
            if lib["tracks"]:
                self._lib = lib
                self._file.write_text(json.dumps(lib, ensure_ascii=False))
            log.info("musica di casa: %d artisti, %d album, %d brani letti in %.0f s", len(artists), len(lib["albums"]), len(lib["tracks"]), time.time() - started)
        except (RuntimeError, asyncio.TimeoutError, OSError) as err:
            log.warning("musica di casa: libreria non letta: %s", err)

    def warm(self) -> None:
        """Carica la libreria salvata e, se manca o ha più di un giorno, la rilegge in sottofondo."""
        if self.target and self.target["kind"] == "cast" and self.state != "idle" and self._track() and self._watch is None:
            self._watch = asyncio.create_task(self._follow(self._track()["id"]))  # dopo un riavvio: si torna a seguire la cassa
        if self._lib is None and self._file.exists():
            try:
                self._lib = json.loads(self._file.read_text())
            except (OSError, ValueError):
                self._lib = None
        if (self._lib is None or time.time() - self._lib.get("at", 0) > 86400) and (self._building is None or self._building.done()):
            self._building = asyncio.create_task(self._build())

    async def _find(self, query: str, kind: str, artist: str) -> tuple[list[dict], str] | str:
        """(brani da suonare, descrizione) oppure perché non trovo niente."""
        self.warm()
        lib = self._lib
        artists = lib["artists"] if lib else await self._artists()
        by = max(artists, key=lambda a: _score(artist, a["title"]), default=None) if artist else None
        if by and _score(artist, by["title"]) < 0.72:
            by = None
        of = (lambda x: x["artist"] == by["title"]) if by else (lambda x: True)
        best: list[tuple[float, str, dict]] = []
        if kind in ("any", "artist"):
            best += [(_score(query, a["title"]) + 0.02, "artist", a) for a in artists]
        if lib and kind in ("any", "album"):
            best += [(_score(query, a["title"]) + 0.01, "album", a) for a in lib["albums"] if of(a)]
        if lib and kind in ("any", "track"):
            best += [(_score(query, t["title"]), "track", t) for t in lib["tracks"] if of(t)]
        best = [b for b in best if b[0] >= 0.72]
        if not best:
            if not lib and kind != "artist":
                return "sto ancora leggendo la libreria di casa (un paio di minuti, solo la prima volta): album e brani non li posso ancora cercare, gli artisti sì. Riprova tra poco."
            near = difflib.get_close_matches(query.lower(), [a["title"].lower() for a in artists], 4, 0.5)
            return f"nella musica di casa non trovo '{query}'" + (f" di {artist}" if artist else "") + (f". Artisti simili: {', '.join(near)}" if near else "")
        score, what, it = max(best, key=lambda b: b[0])
        if what == "artist":
            tracks = [t for t in lib["tracks"] if t["artist"] == it["title"]] if lib else (await self._artist_tracks(it))[1]
            return (tracks[:QUEUE_MAX], f"{it['title']} ({len(tracks)} brani)") if tracks else f"di {it['title']} non trovo brani"
        if what == "album":
            tracks = [t for t in lib["tracks"] if t["album_id"] == it["id"]]
            return (tracks, f"l'album {it['title']} di {it['artist']} ({len(tracks)} brani)") if tracks else f"l'album {it['title']} è vuoto"
        rest = [t for t in lib["tracks"] if t["album_id"] == it["album_id"]] if it["album_id"] else [it]
        start = next((i for i, t in enumerate(rest) if t["id"] == it["id"]), 0)
        return rest[start:], f"{it['title']} di {it['artist']}" + (f", dall'album {it['album']}" if it["album"] else "")

    # ---------- Dove ----------

    async def speakers(self) -> list[dict]:
        """Le casse che accettano un brano da Home Assistant, Chromecast e DLNA (rilette ogni minuto), prima quelle raggiungibili."""
        if self._speakers and time.time() - self._read < 60:
            return self._speakers
        try:
            registry = await self.ha.command("config/entity_registry/list") or []
        except (RuntimeError, asyncio.TimeoutError) as err:
            log.warning("musica di casa: registro di Home Assistant non letto: %s", err)
            return self._speakers
        out = []
        for e in registry:
            eid = e["entity_id"]
            if e.get("platform") in ("cast", "dlna_dmr") and not e.get("disabled_by") and eid.startswith("media_player.") and eid in self.ha.states:
                out.append({"kind": "cast", "via": e["platform"], "entity": eid, "name": str(self.ha.states[eid].get("attributes", {}).get("friendly_name") or eid), "room": str(self.ha.entity_area.get(eid) or "")})
        # Una cassa in standby sparisce da Home Assistant: se lo stesso apparecchio ha anche un'altra integrazione che lo accende
        # (l'amplificatore: stesso nome dentro il nome della cassa), quella è il suo interruttore.
        others = [e["entity_id"] for e in registry if e["entity_id"].startswith("media_player.") and e.get("platform") not in ("cast", "dlna_dmr", "spotcast")
                  and not e.get("disabled_by") and e["entity_id"] in self.ha.states]
        for sp in out:
            near = [(len(n), o) for o in others if len(n := _norm(str(self.ha.states[o].get("attributes", {}).get("friendly_name") or ""))) >= 5 and n in _norm(sp["name"])]
            if near:
                sp["power"] = max(near)[1]
        # l'Onkyo cambia nome a ogni riavvio del suo Chromecast e in Home Assistant resta anche quello vecchio, spento per sempre: prima le casse vive
        out.sort(key=lambda sp: (self.ha.states.get(sp["entity"], {}).get("state") in (None, "unavailable"), sp["via"] != "dlna_dmr"))
        self._speakers, self._read = out, time.time()
        return out

    def _web(self) -> dict | None:
        if self.origin:
            return {"kind": "web", "for": self.origin, "room": "", "name": "la pagina di Jarvis"}
        if self.room and self.has_display(self.room):
            return {"kind": "web", "for": "", "room": self.room, "name": f"il display di {self.room}"}
        return None

    async def _pick(self, where: str) -> dict | str:
        speakers = await self.speakers()
        want = _norm(where)
        if not want:
            if self.target and self.state != "idle":
                return self.target
            if web := self._web():
                return web
            here = [s for s in speakers if self.room and _norm(s["room"]) == _norm(self.room)]
            return here[0] if here else "non so dove farla suonare: chiedi dove (devices dà l'elenco)"
        if any(w in want for w in WEB_WORDS) and not any(want in _norm(s["name"]) for s in speakers):
            return self._web() or "questa richiesta non arriva da una pagina di Jarvis e nella stanza non c'è un display collegato: scegli una cassa (devices)"
        alias = next((en for it, en in ROOMS.items() if it in want), "")
        for s in speakers:
            hay = _norm(s["name"]) + " " + _norm(s["room"]) + " " + _norm(s["entity"])
            if want in hay or (len(_norm(s["name"])) >= 4 and _norm(s["name"]) in want) or (s["room"] and _norm(s["room"]) in want) or (alias and alias in hay):
                return s
        return f"non trovo la cassa '{where}'. Ci sono: " + ", ".join(self._label(s) for s in speakers) + ", oppure la pagina di Jarvis (where = pagina)"

    @staticmethod
    def _label(s: dict) -> str:
        return s["name"] + (f" ({s['room']})" if s.get("room") else "")

    # ---------- Stato ----------

    def _track(self) -> dict | None:
        return self.queue[self.index] if 0 <= self.index < len(self.queue) else None

    def _cast_state(self) -> tuple[str, dict]:
        st = self.ha.states.get(self.target["entity"], {}) if self.target else {}
        return str(st.get("state") or "unavailable"), st.get("attributes", {}) or {}

    def _cast_mine(self, track: dict | None = None) -> bool:
        track = track or self._track()
        return bool(track) and track["id"] in str(self._cast_state()[1].get("media_content_id") or "")

    def position(self) -> float:
        """A che punto è il brano, in secondi."""
        if self.target and self.target["kind"] == "cast":
            state, a = self._cast_state()
            if self._cast_mine() and a.get("media_position") is not None:
                pos = float(a["media_position"])
                try:
                    if state == "playing":
                        pos += max(0.0, time.time() - datetime.fromisoformat(str(a.get("media_position_updated_at"))).timestamp())
                except ValueError:
                    pass
                return pos
        return self._pos + (time.time() - self._at if self.state == "playing" and self._at else 0)

    def describe(self) -> str:
        t = self._track()
        if not t or not self.target or self.state == "idle":
            return "nessuna musica di casa in corso"
        pos = int(self.position())
        stale = self.target["kind"] == "web" and self.state == "playing" and time.time() - self._at > 40
        return (
            f"{'in pausa' if self.state == 'paused' else 'suona'} {t['title']} di {t['artist']}" + (f" (album {t['album']})" if t["album"] else "")
            + f" su {self.target['name']}, al minuto {pos // 60}:{pos % 60:02d}, brano {self.index + 1} di {len(self.queue)}"
            + (" (la pagina non dà notizie da un po': forse è stata chiusa)" if stale else "")
        )

    # ---------- Suonare ----------

    def _send(self, target: dict, **event: object) -> None:
        self.bus.publish({"type": "local", "for": target["for"], "room": target["room"], **event})

    async def _wake(self, target: dict) -> bool:
        """Accende una cassa in standby dal suo interruttore in Home Assistant (l'integrazione dell'amplificatore) e aspetta
        che torni raggiungibile. Vero se è comparsa."""
        entity, power = target["entity"], target.get("power")
        if not power or self.ha.states.get(power, {}).get("state") in (None, "unavailable"):
            return False
        try:  # anche se risulta già acceso: lo stato dell'amplificatore in Home Assistant a volte resta indietro
            await self.ha.call_service("media_player", "turn_on", {"entity_id": power})
        except Exception as err:  # noqa: BLE001 - il motivo torna a chi ha chiesto
            log.warning("musica di casa: %s non si accende: %s", power, err)
            return False
        there = lambda: self.ha.states.get(entity, {}).get("state") not in (None, "unavailable")  # noqa: E731
        up = await self._wait(there, 15)  # di solito bastano pochi secondi
        if not up:  # il comando può essersi perso (collegamento dell'integrazione rimasto indietro): si rilegge lo stato e si riprova
            try:
                await self.ha.call_service("homeassistant", "update_entity", {"entity_id": power})
                await self.ha.call_service("media_player", "turn_on", {"entity_id": power})
            except Exception as err:  # noqa: BLE001
                log.warning("musica di casa: secondo tentativo di accendere %s fallito: %s", power, err)
            up = await self._wait(there, 30)
        log.info("musica di casa: %s accesa da %s, %s", entity, power, "ora risponde" if up else "ma non è ancora raggiungibile")
        if up:
            await asyncio.sleep(3)  # appena accesa non accetta subito un brano
        return up

    async def _start(self, target: dict, position: float = 0.0) -> str:
        """Fa partire il brano corrente su target e controlla che suoni. Vuoto = partito; altrimenti perché no."""
        t = self._track()
        if not t:
            return "coda finita"
        self._stop_watch()
        self.target, self._pos, self._at, self._dur, self._web_error = target, position, 0.0, 0.0, ""
        try:
            url, mime = await self.stream(t["id"])
        except (RuntimeError, asyncio.TimeoutError) as err:
            self.state = "idle"
            return f"Jellyfin non dà il brano: {err}"
        cover = await self.art(t["id"])
        if target["kind"] == "web":
            self._seen.clear()
            self.state = "playing"
            self._send(target, play={"id": t["id"], "title": t["title"], "artist": t["artist"], "album": t["album"], "position": round(position, 1),
                                     "src": f"/v1/local/audio/{t['id']}?k={self.key}", "art": f"/v1/local/art/{t['id']}" if cover else "", "where": target["name"]})
            try:
                await asyncio.wait_for(self._seen.wait(), 12)
            except asyncio.TimeoutError:
                self.state = "idle"
                return "la pagina non ha risposto: forse è chiusa, o il brano non si carica"
            if self._web_error:
                self.state = "idle"
                return f"la pagina non ha fatto partire l'audio ({self._web_error}): di solito basta toccare la pagina una volta e richiedere"
            return ""
        entity = target["entity"]
        if self.ha.states.get(entity, {}).get("state") in (None, "unavailable") and not await self._wake(target):
            self.state = "idle"
            return f"{target['name']} non è raggiungibile da Home Assistant (spenta o fuori rete)" + (": ho provato ad accenderla ma non è comparsa" if target.get("power") else "")
        if target.get("via") == "dlna_dmr":  # l'Onkyo: via DLNA ha un'identità stabile (il suo Chromecast la cambia a ogni riavvio)
            extra = {"title": t["title"], "metadata": {"artist": t["artist"], "album": t["album"], **({"albumArtURI": cover} if cover else {})}}
            data = {"entity_id": entity, "media_content_id": url, "media_content_type": "music", "extra": extra}
        else:
            data = {"entity_id": entity, "media_content_id": url, "media_content_type": mime,
                    "extra": {"title": t["title"], **({"thumb": cover} if cover else {}),
                              "metadata": {"metadataType": 3, "title": t["title"], "artist": t["artist"], "albumName": t["album"], **({"images": [{"url": cover}]} if cover else {})}}}
        refused = ""
        for attempt in (1, 2, 3):
            # Chromecast: sopra un brano che sta andando a volte non carica il nuovo (resta sul vecchio fino al timeout), quindi prima si ferma.
            # Dopo lo stop si aspetta: un brano mandato subito dopo ha fatto riavviare la scheda di rete dell'Onkyo. Via DLNA il cambio lo fa Home Assistant.
            if target.get("via") != "dlna_dmr" and self._cast_state()[0] in ("playing", "paused", "buffering"):
                try:
                    await self.ha.call_service("media_player", "media_stop", {"entity_id": entity})
                    await self._wait(lambda: self._cast_state()[0] not in ("playing", "paused", "buffering"), 5)
                    await asyncio.sleep(4)
                except RuntimeError as err:
                    log.info("musica di casa: stop prima del brano non accettato da %s: %s", entity, str(err).split("http")[0])
            try:
                await asyncio.wait_for(self.ha.call_service("media_player", "play_media", data), 25)
                refused = ""
            except (RuntimeError, asyncio.TimeoutError) as err:  # anche dopo un rifiuto o un'attesa lunga il brano a volte parte: si guarda lo stato
                refused = str(err).split("http")[0] or type(err).__name__
                log.warning("musica di casa: play_media non confermato su %s (tentativo %d): %s", entity, attempt, refused)
            if await self._wait(lambda: self._cast_state()[0] == "playing" and self._cast_mine(t), 15 if not refused else 8):
                break
            log.warning("musica di casa: dopo play_media niente musica su %s (tentativo %d, stato %s)", entity, attempt, self._cast_state()[0])
            await asyncio.sleep(2)
        else:
            self.state = "idle"
            return (f"{target['name']} ha rifiutato il brano tre volte" if refused else f"ho mandato il brano a {target['name']} tre volte ma non risulta in riproduzione (stato: {self._cast_state()[0]})") + ": può aiutare spegnerla e riaccenderla"
        self.state = "playing"
        if position > 5:
            try:
                await self.ha.call_service("media_player", "media_seek", {"entity_id": entity, "seek_position": position})
                await asyncio.sleep(2)
            except RuntimeError as err:
                log.info("musica di casa: salto al punto non accettato da %s: %s", entity, err)
        self._watch = asyncio.create_task(self._follow(t["id"]))
        return ""

    @staticmethod
    async def _wait(check, seconds: float) -> bool:
        end = time.time() + seconds
        while time.time() < end:
            if check():
                return True
            await asyncio.sleep(0.5)
        return check()

    def _stop_watch(self) -> None:
        if self._watch and not self._watch.done() and self._watch is not asyncio.current_task():
            self._watch.cancel()
        self._watch = None

    async def _follow(self, track_id: str) -> None:
        """Segue la cassa: a brano finito manda il successivo; se qualcun altro la usa, lascia stare."""
        try:
            while self.target and self.target["kind"] == "cast" and self._track() and self._track()["id"] == track_id:
                await asyncio.sleep(1)
                state, a = self._cast_state()
                if self._cast_mine():
                    if state in ("playing", "paused"):
                        self.state = state
                        self._pos, self._at, self._dur = self.position(), time.time(), float(a.get("media_duration") or self._dur or 0)
                        continue
                if state in ("playing", "paused", "buffering") and not self._cast_mine():
                    if a.get("media_content_id"):  # la cassa suona altro: non è più affare nostro
                        log.info("musica di casa: %s ora suona altro, lascio la coda", self.target["entity"])
                        self.state = "idle"
                        self._save()
                        return
                    continue
                if state == "buffering":
                    continue
                ended = not self._dur or self._pos >= self._dur - 12
                if not ended:  # fermata a metà da qualcuno (telecomando, app): non si riparte da soli
                    log.info("musica di casa: fermata a metà brano su %s", self.target["entity"])
                    self.state = "idle"
                    self._save()
                    return
                await self._advance(+1)
                return
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - chi segue la cassa non deve morire in silenzio
            log.warning("musica di casa: controllo della cassa interrotto: %r", err)

    async def _advance(self, step: int) -> str:
        try:
            return await self._step(step)
        finally:
            self._save()

    async def _step(self, step: int) -> str:
        if not 0 <= self.index + step < len(self.queue):
            self.state = "idle"
            if self.target and self.target["kind"] == "web":
                self._send(self.target, stop=True)
            return "la coda è finita" if step > 0 else "è già il primo brano"
        self.index += step
        target = self.target
        for _ in range(3):  # un file che non parte non ferma l'album
            if not (err := await self._start(target)):
                return ""
            log.warning("musica di casa: brano saltato (%s)", err)
            if self.index + 1 >= len(self.queue) or "raggiungibile" in err or "pagina" in err:
                return err
            self.index += 1
        return err

    async def _halt(self, target: dict | None) -> None:
        """Ferma la musica su target, senza toccare la coda."""
        self._stop_watch()
        if not target:
            return
        if target["kind"] == "web":
            self._send(target, stop=True)
        elif self._cast_mine():
            try:
                await self.ha.call_service("media_player", "media_stop", {"entity_id": target["entity"]})
            except RuntimeError as err:
                log.info("musica di casa: stop non accettato da %s: %s", target["entity"], err)

    def report(self, client: str, track_id: str, state: str, position: float, duration: float, error: str = "") -> None:
        """La pagina dice a che punto è: così si può spostare la musica, e a brano finito parte il successivo."""
        t = self._track()
        if not t or not self.target or self.target["kind"] != "web" or t["id"] != track_id:
            return
        if self.target["for"] and client != self.target["for"]:
            return
        self._pos, self._at, self._dur = float(position or 0), time.time(), float(duration or 0)
        if state == "error":
            self._web_error = error or "errore del lettore"
            self._seen.set()
        elif state in ("playing", "paused"):
            changed, self.state = self.state != state, state
            self._seen.set()
            if changed:
                self._save()
        elif state == "ended":
            asyncio.create_task(self._advance(+1))

    def allowed(self, track_id: str, key: str) -> bool:
        return secrets.compare_digest(key.encode(), self.key.encode()) and any(t["id"] == track_id for t in self.queue)

    async def stream(self, track_id: str) -> tuple[str, str]:
        """(indirizzo, tipo) del file così com'è. Home Assistant darebbe l'indirizzo «universal», che fa convertire
        il brano a Jellyfin (e con gli mp3 la conversione fallisce): si chiede lo stesso brano senza conversione."""
        out = await self.ha.command("media_source/resolve_media", media_content_id=f"{SOURCE}/{track_id}") or {}
        url = str(out.get("url") or "")
        self._base = url.split("/Audio/", 1)[0] if "/Audio/" in url else self._base
        return url.replace("/universal?", "/stream?static=true&", 1), str(out.get("mime_type") or "audio/mpeg")

    async def art(self, track_id: str) -> str:
        """L'indirizzo della copertina di un brano in coda: quella dell'album, se no del brano, se no la foto dell'artista."""
        t = next((t for t in self.queue if t["id"] == track_id), None)
        if not t or not self._base:
            return ""
        key = t["album_id"] or t["id"]
        if key not in self._covers:
            artist = next((a["id"] for a in (self._lib or {}).get("artists", []) if a["title"] == t["artist"]), "")
            found = ""
            for item in filter(None, (t["album_id"], t["id"], artist)):
                url = f"{self._base}/Items/{item}/Images/Primary?maxWidth=500"
                try:
                    async with self.ha._session.get(url) as resp:  # noqa: SLF001 - la stessa sessione http, senza il token di Home Assistant
                        if resp.status == 200:
                            found = url
                            break
                except Exception as err:  # noqa: BLE001 - senza copertina si suona lo stesso
                    log.info("musica di casa: copertina non letta: %r", err)
                    break
            self._covers[key] = found
        return self._covers[key]

    async def _albums(self, artist: str) -> str:
        """Gli album di un artista: sullo schermo con le copertine (se c'è uno schermo), e in elenco per Jarvis."""
        self.warm()
        lib = self._lib
        if not artist:
            return "manca l'artista di cui mostrare gli album (artist)"
        if not lib:
            return "sto ancora leggendo la libreria di casa (un paio di minuti, solo la prima volta): riprova tra poco"
        by = max(lib["artists"], key=lambda a: _score(artist, a["title"]), default=None)
        if not by or _score(artist, by["title"]) < 0.72:
            near = difflib.get_close_matches(artist.lower(), [a["title"].lower() for a in lib["artists"]], 4, 0.5)
            return f"nella musica di casa non trovo l'artista '{artist}'" + (f". Simili: {', '.join(near)}" if near else "")
        albums = [a for a in lib["albums"] if a["artist"] == by["title"]]
        if not albums:
            return f"di {by['title']} non ci sono album nella musica di casa"
        count = {a["id"]: sum(1 for t in lib["tracks"] if t["album_id"] == a["id"]) for a in albums}
        rows = "\n".join(f"{n}. {a['title']} ({count[a['id']]} brani)" for n, a in enumerate(albums, 1))
        if self.picks and len(albums) > 1:
            items = [{"title": a["title"], "sub": f"{count[a['id']]} brani", "image": f"/v1/local/cover/{a['id']}",
                      "say": f"Metti l'album {a['title']} di {by['title']} dalla musica di casa"} for a in albums]
            return f"Album di {by['title']} nella musica di casa. " + self.picks.show(f"{by['title']} · album", items)
        return f"Album di {by['title']} nella musica di casa:\n{rows}"

    async def base(self) -> str:
        """L'indirizzo di Jellyfin: lo si impara risolvendo un brano qualsiasi."""
        if self._lib is None:
            self.warm()
        if not self._base and (self._lib or {}).get("tracks"):
            await self.stream(self._lib["tracks"][0]["id"])
        return self._base

    async def cover(self, item_id: str) -> str:
        """L'indirizzo della copertina di un album (o della foto di un artista) della libreria."""
        if self._lib is None:
            self.warm()
        lib = self._lib or {}
        if not any(x["id"] == item_id for x in (*lib.get("albums", []), *lib.get("artists", []))):
            return ""
        if not await self.base():
            return ""
        key = "cover:" + item_id
        if key not in self._covers:  # l'album senza copertina prende quella dentro il suo primo brano
            first = next((x["id"] for x in lib.get("tracks", []) if x["album_id"] == item_id), "")
            found = ""
            for item in filter(None, (item_id, first)):
                url = f"{self._base}/Items/{item}/Images/Primary?maxWidth=400"
                try:
                    async with self.ha._session.get(url) as resp:  # noqa: SLF001
                        if resp.status == 200:
                            found = url
                            break
                except Exception as err:  # noqa: BLE001 - senza copertina la scheda resta vuota
                    log.info("musica di casa: copertina non letta: %r", err)
                    break
            self._covers[key] = found
        return self._covers[key]

    def now(self) -> dict | None:
        """Per il mini player delle pagine: il brano di casa che suona su una cassa (alcune casse non dicono il titolo a Home Assistant)."""
        t = self._track()
        if not t or not self.target or self.target["kind"] != "cast" or self.state == "idle":
            return None
        state = self._cast_state()[0]
        if state not in ("playing", "paused") or not self._cast_mine():
            return None
        cover = self._covers.get(t["album_id"] or t["id"])
        return {"state": state, "entity": self.target["entity"], "title": t["title"], "artist": t["artist"], "album": t["album"], "kind": "music",
                "where": self.target.get("room") or self.target["name"], "duration": self._dur, "position": int(self._pos), "updated": self._at or time.time(),
                "art": f"/v1/local/art/{t['id']}" if cover else ""}

    # ---------- Comandi ----------

    async def run(self, action: str, query: str = "", kind: str = "any", artist: str = "", where: str = "", volume: int | None = None) -> str:
        try:
            return await self._run(action, query, kind, artist, where, volume)
        finally:
            self._save()

    async def _run(self, action: str, query: str, kind: str, artist: str, where: str, volume: int | None) -> str:
        if not self.ha.connected:
            return "Home Assistant non è collegato"
        if action == "devices":
            alive = [s for s in await self.speakers() if self.ha.states.get(s["entity"], {}).get("state") not in (None, "unavailable")]
            return "casse raggiungibili: " + ", ".join(self._label(s) for s in alive) + "; oppure la pagina di Jarvis (where = pagina)"
        if action == "status":
            return self.describe()
        if action == "albums":
            return await self._albums(artist.strip() or query.strip())
        if action == "search":
            found = await self._find(query, kind, artist)
            return found if isinstance(found, str) else f"c'è: {found[1]}"
        if action == "play":
            if not query.strip():
                return "manca cosa mettere (query)"
            found = await self._find(query.strip(), kind, artist.strip())
            if isinstance(found, str):
                return found
            target = await self._pick(where)
            if isinstance(target, str):
                return target
            if self.target and self.state != "idle" and self.target != target:
                await self._halt(self.target)
            self.queue, self.index = found[0], 0
            if volume is not None:
                await self._volume(target, volume)
            if err := await self._start(target):
                return f"NON è partita: {err}"
            log.info("musica di casa: %s su %s", found[1], target["name"])
            return f"partita su {target['name']}: {found[1]}. Ora suona {self._track()['title']}"
        if not self.target or self.state == "idle" or not self._track():
            return "nessuna musica di casa in corso (se suona Spotify usa lo strumento music)"
        target = self.target
        if action == "move":
            new = await self._pick(where) if where.strip() else "manca dove spostarla (where)"
            if isinstance(new, str):
                return new
            if new == target:
                return f"sta già suonando su {target['name']}"
            pos, was = self.position(), self.state
            await self._halt(target)
            if err := await self._start(new, pos):
                back = await self._start(target, pos)
                return f"NON spostata: {err}. " + (f"La musica è tornata su {target['name']}" if not back else "E non riparte nemmeno dov'era")
            if was == "paused":
                await self._pause(True)
            at = self.position()
            same = abs(at - pos) < 20 or pos <= 5
            return f"spostata su {new['name']}: {self._track()['title']}, " + ("dal punto in cui era" if same else "ma dall'inizio del brano (la cassa non ha accettato il salto)")
        if action in ("pause", "resume"):
            return await self._pause(action == "pause")
        if action in ("next", "previous"):
            err = await self._advance(+1 if action == "next" else -1)
            return err if err else f"ora suona {self._track()['title']} di {self._track()['artist']}"
        if action == "stop":
            await self._halt(target)
            self.state = "idle"
            if target["kind"] == "cast" and not await self._wait(lambda: self._cast_state()[0] != "playing", 6):
                return f"ho chiesto di fermare ma {target['name']} risulta ancora in riproduzione"
            return "musica fermata"
        if action == "volume":
            if volume is None:
                return "manca il livello (volume, 0-100)"
            return await self._volume(target, volume)
        return f"azione sconosciuta: {action}"

    async def _pause(self, pause: bool) -> str:
        target = self.target
        if target["kind"] == "web":
            self._send(target, pause=True) if pause else self._send(target, resume=True)
            want = "paused" if pause else "playing"
            ok = await self._wait(lambda: self.state == want, 5)
        else:
            await self.ha.call_service("media_player", "media_pause" if pause else "media_play", {"entity_id": target["entity"]})
            want = "paused" if pause else "playing"
            ok = await self._wait(lambda: self._cast_state()[0] == want, 6)
            if ok:
                self.state = want
        return ("in pausa" if pause else "ripresa") if ok else f"ho chiesto {'la pausa' if pause else 'di riprendere'} ma {target['name']} non l'ha fatto"

    async def _volume(self, target: dict, level: int) -> str:
        level = max(0, min(100, int(level)))
        if target["kind"] == "web":
            self._send(target, volume=level)
            return f"volume a {level} chiesto alla pagina"
        try:
            await self.ha.call_service("media_player", "volume_set", {"entity_id": target["entity"], "volume_level": level / 100})
        except RuntimeError as err:
            return f"{target['name']} non ha accettato il volume: {err}"
        ok = await self._wait(lambda: abs(float(self._cast_state()[1].get("volume_level") or -1) - level / 100) < 0.03, 4)
        return f"volume a {level} su {target['name']}" if ok else f"ho chiesto il volume a {level} ma {target['name']} non lo conferma"
