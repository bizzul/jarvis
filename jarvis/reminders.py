"""Promemoria legati a un posto: quando torni a casa, quando esci, quando passi vicino a un negozio.

Il posto viene dal telefono (la persona in Home Assistant, con le coordinate dell'app). I negozi
sono cercati una volta su OpenStreetMap attorno a casa e tenuti in memoria. Quando sei vicino,
arriva una notifica sul telefono con i bottoni «Fatto» e «Più tardi»; a ogni notifica di Jarvis
si può anche rispondere scrivendo, e la risposta torna come notifica.
"""

import asyncio
import json
import logging
import math
import sqlite3
import threading
import time
from pathlib import Path

from .tts import strip_tags

log = logging.getLogger("jarvis.reminders")

SCHEMA = (
    "CREATE TABLE IF NOT EXISTS reminders (id INTEGER PRIMARY KEY, text TEXT NOT NULL, kind TEXT NOT NULL, "
    "places TEXT NOT NULL DEFAULT '[]', created REAL NOT NULL, told REAL NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0);"
)
KINDS = {"arrive_home": "quando torni a casa", "leave_home": "quando esci di casa", "near_place": "quando sei vicino"}
NEAR_METERS = 400  # entro questa distanza da un negozio parte la notifica
AGAIN_HOURS = 4  # lo stesso promemoria non torna prima di così


def meters(a: tuple[float, float], b: tuple[float, float]) -> float:
    la1, lo1, la2, lo2 = (math.radians(v) for v in (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(h))


class Reminders:
    def __init__(self, routines, tools) -> None:
        self.r, self.tools = routines, tools
        self.s, self.ha, self.brain, self.bg = routines.s, routines.ha, routines.brain, routines.bg
        self._db = sqlite3.connect(Path(self.s.data_dir) / "reminders.db", check_same_thread=False)
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()
        self.ha.listeners.append(self._on_state)
        self.ha.event_listeners.append(self._on_event)

    # ---------- Strumenti ----------

    async def add(self, text: str, when: str, places: list[str] | None = None) -> str:
        found: list[dict] = []
        if when == "near_place":
            for name in (places or [])[:6]:
                spots = await self.tools.travel.nearby(name)
                found += [{**p, "shop": name} for p in spots]
            if not found:
                return "non trovo questi posti vicino a casa: prova con il nome preciso del negozio o con un indirizzo"
        with self._lock:
            cur = self._db.execute("INSERT INTO reminders(text, kind, places, created) VALUES (?,?,?,?)", (text.strip(), when, json.dumps(found), time.time()))
            self._db.commit()
        where = ""
        if found:
            shops: dict[str, int] = {}
            for p in found:
                shops[p["shop"]] = shops.get(p["shop"], 0) + 1
            where = " a " + ", ".join(f"{k} ({n} {'sede' if n == 1 else 'sedi'})" for k, n in shops.items())
        return f"promemoria {cur.lastrowid} salvato: arriva sul telefono {KINDS[when]}{where}"

    def _open(self, kind: str = "") -> list[tuple]:
        with self._lock:
            return self._db.execute(
                "SELECT id, text, kind, places, told FROM reminders WHERE done=0" + (" AND kind=?" if kind else "") + " ORDER BY id", (kind,) if kind else ()
            ).fetchall()

    def listing(self) -> str:
        rows = []
        for rid, text, kind, places, _told in self._open():
            shops = sorted({p["shop"] for p in json.loads(places)})
            rows.append(f"{rid} | {KINDS.get(kind, kind)}{' a ' + ', '.join(shops) if shops else ''} | {text}")
        return "\n".join(rows) or "nessun promemoria aperto"

    def finish(self, reminder_id: int) -> str:
        with self._lock:
            n = self._db.execute("UPDATE reminders SET done=1 WHERE id=? AND done=0", (reminder_id,)).rowcount
            self._db.commit()
        return "fatto, tolto" if n else "non trovo questo promemoria"

    def _told(self, reminder_id: int, done: bool = False) -> None:
        with self._lock:
            self._db.execute("UPDATE reminders SET told=?, done=MAX(done, ?) WHERE id=?", (time.time(), int(done), reminder_id))
            self._db.commit()

    # ---------- Quando scattano ----------

    async def _on_state(self, entity_id: str, old: dict | None, new: dict | None) -> None:
        if entity_id != self.s.person_entity or not old or not new or "unavailable" in (old["state"], new["state"]):
            return
        if old["state"] == "home" and new["state"] != "home":
            asyncio.create_task(self.r._guard(self._moved("leave_home")))
        elif old["state"] != "home" and new["state"] == "home":
            asyncio.create_task(self.r._guard(self._moved("arrive_home")))
        elif new["state"] != "home":
            a = new.get("attributes", {})
            if "latitude" in a and "longitude" in a:
                await self.r._guard(self._near((float(a["latitude"]), float(a["longitude"]))))

    async def _moved(self, kind: str) -> None:
        rows = self._open(kind)
        if not rows:
            return
        if kind == "arrive_home":
            await asyncio.sleep(40)  # il tempo di entrare
        texts = [r[1] for r in rows]
        for r in rows:
            self._told(r[0], done=True)
        log.info("promemoria (%s): %d", kind, len(texts))
        await self.r._notify("Jarvis: promemoria", "\n".join(f"• {t}" for t in texts))
        if kind == "arrive_home" and not self.bg._may_speak(priority=True):
            await self.bg._speak(f"{self.s.user_name}, un promemoria: " + "; ".join(texts) + ".", False)

    async def _near(self, here: tuple[float, float]) -> None:
        for rid, text, _kind, places, told in self._open("near_place"):
            if time.time() - told < AGAIN_HOURS * 3600:
                continue
            spot = min(json.loads(places), key=lambda p: meters(here, (p["lat"], p["lon"])), default=None)
            if spot and meters(here, (spot["lat"], spot["lon"])) <= NEAR_METERS:
                self._told(rid)
                log.info("promemoria %d: vicino a %s", rid, spot["shop"])
                await self.r._notify(
                    f"Jarvis: sei vicino a {spot['shop']}", text, tag=f"jarvis-rem-{rid}",
                    actions=[{"action": f"JARVIS_DONE_{rid}", "title": "Fatto"}, {"action": f"JARVIS_LATER_{rid}", "title": "Più tardi"}],
                )

    # ---------- Risposte dalle notifiche ----------

    async def _on_event(self, event_type: str, data: dict) -> None:
        action = str(data.get("action") or "")
        if event_type != "mobile_app_notification_action" or not action.startswith("JARVIS_"):
            return
        if action.startswith("JARVIS_DONE_") and action[12:].isdigit():
            self.finish(int(action[12:]))
        elif action.startswith("JARVIS_LATER_") and action[13:].isdigit():
            self._told(int(action[13:]))
        elif action == "JARVIS_REPLY" and (text := str(data.get("reply_text") or "").strip()):
            asyncio.create_task(self.r._guard(self._reply(text[:1000])))

    async def _reply(self, text: str) -> None:
        """Una riga scritta dal telefono in risposta a una notifica: Jarvis risponde lì, senza parlare in casa."""
        log.info("risposta dal telefono")
        self.brain.typed = True
        out = "".join([d async for d in self.brain.converse(f"(scritto dal telefono, in risposta a una tua notifica: rispondi breve, verrà letto come notifica) {text}", "")])
        await self.r._notify("Jarvis", strip_tags(out).strip()[:900] or "Fatto.")
