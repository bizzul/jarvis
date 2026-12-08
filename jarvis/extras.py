"""Cose in più attorno alla casa: l'arrivo e l'uscita, il gatto, la ricarica dell'auto, i costi di Jarvis, i momenti.

- Arrivo: quando il telefono rientra nel raggio di casa Jarvis accende l'ingresso (se è buio) e rimette il
  riscaldamento com'era. Dopo qualche ora di casa vuota lo abbassa di poco.
- Gatto: crocchette quasi finite, peso settimana per settimana, la foto dell'ultimo pasto.
- Auto: se sta caricando in tariffa alta e ha già strada a sufficienza per domani, la carica aspetta la tariffa bassa.
- Costi: ogni chiamata ai modelli e ogni frase detta vengono contate; la domenica arriva il riepilogo.
- Momenti: «cena», «serata»... la casa com'è adesso, salvata con un nome e richiamata quando serve.
"""

import asyncio
import json
import logging
import re
import sqlite3
import statistics
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .reminders import meters

log = logging.getLogger("jarvis.extras")

SCHEMA = """
CREATE TABLE IF NOT EXISTS moments (name TEXT PRIMARY KEY, steps TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS moment_runs (name TEXT NOT NULL, ts REAL NOT NULL);
CREATE TABLE IF NOT EXISTS usage (day TEXT NOT NULL, model TEXT NOT NULL, calls INTEGER NOT NULL DEFAULT 0, input INTEGER NOT NULL DEFAULT 0,
    cache_read INTEGER NOT NULL DEFAULT 0, cache_write INTEGER NOT NULL DEFAULT 0, output INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (day, model));
CREATE TABLE IF NOT EXISTS spoken (day TEXT PRIMARY KEY, chars INTEGER NOT NULL DEFAULT 0);
"""
MIN_HOME = 19.0  # sotto non si scende mai: in casa c'è il gatto
MOVING_COVERS = ("curtain", "blind", "shade", "shutter", "awning")


# ====================== Seconda parte: diario, griglia, caffè, aria, cose da fare, stanze ======================

SCHEMA2 = """
CREATE TABLE IF NOT EXISTS diary (id INTEGER PRIMARY KEY, ts REAL NOT NULL, kind TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS diary_ts ON diary(ts);
CREATE TABLE IF NOT EXISTS intents (id INTEGER PRIMARY KEY, text TEXT NOT NULL, created REAL NOT NULL, asked INTEGER NOT NULL DEFAULT 0, last REAL NOT NULL DEFAULT 0, done INTEGER NOT NULL DEFAULT 0);
"""
QUIET_SERVICES = ("notify.", "persistent_notification.", "tts.", "assist_satellite.", "conversation.", "calendar.", "weather.", "waze_travel_time.", "todo.get_items", "input_number.set_value", "input_datetime.set_datetime")
ON = ("on", "1", "true")


class More:
    """Aggiunte a Extras, tenute a parte per leggibilità: stessa base dati, stesso giro di controlli."""

    def more_init(self) -> None:
        self._db.executescript(SCHEMA2)
        self._grill = {"hot": False, "low": 0, "told_drop": False, "probes": set()}
        self._humid: dict[str, float] = {}  # sensore -> da quando è troppo umido
        self._coffee_on = 0.0
        self.ha.listeners.append(self._more_state)

    # ---------- Diario ----------

    def log(self, kind: str, text: str) -> None:
        try:
            with self._lock:
                self._db.execute("INSERT INTO diary(ts, kind, text) VALUES (?,?,?)", (time.time(), kind, text.strip()[:600]))
                self._db.commit()
        except Exception:  # noqa: BLE001 - il diario non deve mai fermare un'azione
            log.exception("diario non scritto")

    def _names(self, ids) -> str:
        ids = [ids] if isinstance(ids, str) else list(ids or [])
        names = [str(self.ha.states.get(e, {}).get("attributes", {}).get("friendly_name") or e) for e in ids[:4]]
        return ", ".join(names) + (f" e altre {len(ids) - 4}" if len(ids) > 4 else "")

    def log_call(self, domain: str, service: str, data: dict) -> None:
        """Ogni comando che Jarvis manda alla casa finisce nel diario (non le notifiche e la voce, che hanno la loro riga)."""
        name = f"{domain}.{service}"
        if name.startswith(QUIET_SERVICES):
            return
        data = data or {}
        extra = {k: v for k, v in data.items() if k not in ("entity_id",) and isinstance(v, (int, float, str)) and len(str(v)) < 40}
        self.log("azione", f"{name}: {self._names(data.get('entity_id')) or '-'}" + (f" ({', '.join(f'{k}={v}' for k, v in list(extra.items())[:3])})" if extra else ""))

    def diary_rows(self, hours: float = 24, limit: int = 500) -> list[dict]:
        with self._lock:
            self._db.execute("DELETE FROM diary WHERE ts<?", (time.time() - 60 * 86400,))
            rows = self._db.execute("SELECT id, ts, kind, text FROM diary WHERE ts>? ORDER BY ts DESC LIMIT ?", (time.time() - hours * 3600, limit)).fetchall()
        return [{"id": r[0], "ts": r[1], "kind": r[2], "text": r[3]} for r in rows]

    def diary(self, hours: float = 24) -> str:
        rows = self.diary_rows(max(1, min(hours, 24 * 14)), 80)
        tz = self.brain.now().tzinfo
        return "\n".join(f"{datetime.fromtimestamp(r['ts'], tz):%d/%m %H:%M} | {r['kind']} | {r['text']}" for r in reversed(rows)) or "niente nel diario in questo periodo"

    # ---------- Griglia ----------

    async def _more_state(self, entity_id: str, old: dict | None, new: dict | None) -> None:
        s = self.s
        if not old or not new or old["state"] == new["state"] or s.rules_in_ha:
            return
        if entity_id in s.grill_probe_alarms and new["state"] in ON and old["state"] not in ON and old["state"] != "unavailable":
            if time.time() - self._grill.get("meat", 0) > 900:  # la sonda può averlo già detto
                self._grill["meat"] = time.time()
                await self._grill_say("La carne sulla griglia è arrivata a temperatura.")
        elif entity_id == s.grill_timer_entity and new["state"] in ON and old["state"] not in ON and old["state"] != "unavailable":
            await self._grill_say("Il timer della griglia è finito.")
        elif entity_id == s.bed_presence_entity and old["state"] == "on" and new["state"] == "off":
            await self.r._guard(self._coffee("ti sei alzato"))

    async def _grill_say(self, text: str) -> None:
        log.info("griglia: %s", text)
        await self.r._notify("Jarvis: griglia", text)
        if not self.bg._may_speak(priority=True):
            await self.bg._speak(text, False)

    async def _grill_tick(self) -> None:
        s, g = self.s, self._grill
        st = self.ha.states.get(s.grill_climate_entity, {})
        a = st.get("attributes", {})
        now_t, target = a.get("current_temperature"), a.get("temperature")
        cooking = st.get("state") == "heat" and self.r._state(s.grill_state_entity) not in ("sleeping", "offline", "idle", "shutdown", "")
        if not cooking or not isinstance(now_t, (int, float)) or not isinstance(target, (int, float)):
            g.update(hot=False, low=0, told_drop=False, probes=set())
            return
        if not g["hot"] and now_t >= target - 5:
            g["hot"] = True
            await self._grill_say(f"La griglia è a temperatura: {now_t:.0f} gradi.")
        elif g["hot"]:
            g["low"] = g["low"] + 1 if now_t < target - 25 else 0
            if g["low"] >= 2 and not g["told_drop"]:
                g["told_drop"] = True
                pellet = self.r._number(s.grill_pellet_entity)
                await self._grill_say(f"La griglia sta perdendo temperatura: {now_t:.0f} gradi invece di {target:.0f}." + (f" Pellet al {pellet:.0f} per cento." if pellet is not None else " Controlla il pellet."))
        if (pellet := self.r._number(s.grill_pellet_entity)) is not None and pellet <= 15 and self.r._once("grill-pellet"):
            await self._grill_say(f"Il pellet della griglia è al {pellet:.0f} per cento.")
        for e in s.grill_probes:
            pa = self.ha.states.get(e, {}).get("attributes", {})
            t, want = pa.get("current_temperature"), pa.get("temperature")
            if isinstance(t, (int, float)) and isinstance(want, (int, float)) and want > 0 and t >= want and e not in g["probes"]:
                g["probes"].add(e)
                if time.time() - g.get("meat", 0) <= 900:
                    continue
                g["meat"] = time.time()
                await self._grill_say(f"La sonda segna {t:.0f} gradi: la carne è arrivata a temperatura.")

    def grill(self) -> str:
        s = self.s
        a = self.ha.states.get(s.grill_climate_entity, {}).get("attributes", {})
        probes = [f"{pa.get('current_temperature')}/{pa.get('temperature')}" for e in s.grill_probes if (pa := self.ha.states.get(e, {}).get("attributes", {})) and pa.get("temperature")]
        return f"griglia {self.r._state(s.grill_state_entity) or '?'}, {a.get('current_temperature')} gradi su {a.get('temperature')}, pellet {self.r._state(s.grill_pellet_entity) or '?'}%" + (f", sonde {', '.join(probes)}" if probes else "")

    # ---------- Caffè ----------

    async def _coffee(self, why: str) -> None:
        """Scalda la macchina del caffè al mattino: poco prima della sveglia, o quando ci si alza. Una volta al giorno, solo se in casa."""
        s, now = self.s, self.brain.now()
        if not s.coffee_auto or not s.coffee_switch or not 5 <= now.hour < 10 or not self.r.home() or self._mode(s.vacation_entity):
            return
        if self.r._state(s.coffee_switch) != "off" or not self.r._once("coffee"):
            return
        await self.ha.call_service("switch", "turn_on", {"entity_id": s.coffee_switch})
        self._coffee_on = time.time()
        log.info("caffè: macchina accesa (%s)", why)
        self.h._sign("cup", "La macchina del caffè si scalda", 20)

    async def _coffee_tick(self) -> None:
        s = self.s
        if not s.coffee_auto or not s.coffee_switch:
            return
        try:
            alarm = datetime.fromisoformat(self.r._state(s.alarm_entity)).timestamp()
        except (ValueError, TypeError):
            alarm = 0
        if alarm and -300 <= time.time() - (alarm - s.coffee_lead_minutes * 60) <= 900 and self.r._state(s.bed_presence_entity) != "off":
            await self._coffee("sveglia tra poco")
        if self._coffee_on and time.time() - self._coffee_on > s.coffee_off_minutes * 60:
            self._coffee_on = 0.0
            if self.r._state(s.coffee_switch) == "on" and self.r._state(s.coffee_mode_entity) in ("Standby", "Brew", ""):
                await self.ha.call_service("switch", "turn_off", {"entity_id": s.coffee_switch})
                log.info("caffè: macchina spenta dopo %d minuti", s.coffee_off_minutes)

    # ---------- Aria ----------

    async def _air_tick(self) -> None:
        """La ventilazione la regola Node-RED, l'umidificatore della sala l'automazione HA umidificatore_sala_controllo: qui solo l'avviso se una stanza resta troppo umida."""
        s = self.s
        for room, e in self._humidity().items():
            v = self.r._number(e)
            if v is None or v < s.humidity_high:
                self._humid.pop(e, None)
                continue
            since = self._humid.setdefault(e, time.time())
            if time.time() - since >= s.humidity_minutes * 60 and self.r._once(f"humid-{room}"):
                text = f"In {room} l'umidità è al {v:.0f} per cento da più di {s.humidity_minutes} minuti."
                await self.h._hass_note("Jarvis: aria", text)
                await self.h._say(text + " Conviene arieggiare.")

    def _humidity(self) -> dict[str, str]:
        """Un sensore di umidità per stanza: quelli elencati nelle impostazioni, altrimenti quelli che la casa ha (non fuori, non nei condotti)."""
        if self.s.humidity_sensors:
            return self.s.humidity_sensors
        out: dict[str, str] = {}
        for e, st in self.ha.states.items():
            room = self.ha.entity_area.get(e) or ""
            if e.startswith("sensor.") and st.get("attributes", {}).get("device_class") == "humidity" and room and room.lower() not in ("outdoor", "riscaldamento", "default room") and not room.lower().startswith(("bath", "bagno")) and "comfoair" not in e and "outdoor" not in e:
                out.setdefault(room, e)
        return out

    def air(self) -> str:
        vals = {room: self.r._number(e) for room, e in self._humidity().items()}
        fan = self.ha.states.get(self.s.ventilation_entity, {})
        s = self.s
        hum = self.ha.states.get(s.humidifier_entity, {})
        ha = hum.get("attributes", {})
        auto = self.r._state(s.humidifier_auto_entity) == "on"
        water = self.r._state(s.humidifier_water_entity)
        umid = (f"; umidificatore sala {hum.get('state', '?')} ({ha.get('mode', '?')}, target {ha.get('humidity', '?')}%, acqua {water or '?'}), "
                + ("regolato in automatico da Home Assistant (automazione umidificatore_sala_controllo: acceso sotto target-3, spento al target, "
                   "con serbatoio vuoto, fuori stagione di riscaldamento o con la ventilazione oltre il livello 2; Sleep di notte)"
                   if auto else "automatico spento (input_boolean.auto_humidifier): si comanda a mano"))
        return ("umidità: " + ", ".join(f"{r} {v:.0f}%" for r, v in vals.items() if v is not None)
                + f"; ventilazione {fan.get('state', '?')} al {fan.get('attributes', {}).get('percentage', '?')}%" + umid)

    # ---------- Cose da fare dette di passaggio ----------

    def intent_note(self, text: str) -> str:
        text = text.strip()[:200]
        if not text:
            return "manca cosa c'è da fare"
        with self._lock:
            if self._db.execute("SELECT 1 FROM intents WHERE done=0 AND lower(text)=?", (text.lower(),)).fetchone():
                return "l'avevo già segnato"
            cur = self._db.execute("INSERT INTO intents(text, created) VALUES (?,?)", (text, time.time()))
            self._db.commit()
        return f"segnato (numero {cur.lastrowid}): glielo richiedo domani. Non serve dirglielo, a meno che lo chieda."

    def _intents(self) -> list[tuple]:
        with self._lock:
            return self._db.execute("SELECT id, text, created, asked, last FROM intents WHERE done=0 ORDER BY id").fetchall()

    def intents(self) -> str:
        tz = self.brain.now().tzinfo
        return "\n".join(f"{i} | {t} | detto il {datetime.fromtimestamp(c, tz):%d/%m}" + (f" | già chiesto {a} volte" if a else "") for i, t, c, a, _ in self._intents())

    def intent_done(self, intent_id: int) -> str:
        with self._lock:
            n = self._db.execute("UPDATE intents SET done=1 WHERE id=? AND done=0", (intent_id,)).rowcount
            self._db.commit()
        return "chiuso" if n else "non trovo questa voce"

    async def _intents_tick(self) -> None:
        """Il giorno dopo, a un'ora tranquilla e se è in casa, Jarvis richiede com'è andata. Al massimo due volte per cosa."""
        now = self.brain.now()
        if now.hour not in (11, 18) or not self.r.home() or self._mode(self.s.guests_entity) or self.bg._may_speak():
            return
        due = [(i, t) for i, t, created, asked, last in self._intents() if asked < 2 and time.time() - created > 14 * 3600 and time.time() - last > 20 * 3600]
        if not due or not self.r._once(f"intents-{now.hour}"):
            return
        with self._lock:
            self._db.executemany("UPDATE intents SET asked=asked+1, last=? WHERE id=?", [(time.time(), i) for i, _ in due[:3]])
            self._db.execute("UPDATE intents SET done=1 WHERE asked>=2 AND last<?", (time.time() - 3 * 86400,))
            self._db.commit()
        things = "; ".join(t for _, t in due[:3])
        log.info("richiedo %d cose da fare", len(due[:3]))
        await self.bg._speak(f"{self.s.user_name}, dicevi che dovevi: {things}. Fatto?", True)

    # ---------- Messaggi tra le stanze ----------

    def _satellites(self) -> dict[str, list[str]]:
        rooms: dict[str, list[str]] = {}
        for e, st in self.ha.states.items():
            if e.startswith("assist_satellite.") and st.get("state") != "unavailable":
                rooms.setdefault(self.ha.entity_area.get(e) or "", []).append(e)
        return rooms

    async def room_say(self, room: str, text: str) -> str:
        rooms, want = self._satellites(), room.strip().lower()
        text = text.strip()[:400]
        if want in ("", "casa", "ovunque", "tutti", "dappertutto"):  # dove c'è qualcuno adesso: lo decide Home Assistant
            await self.ha.call_service("script", "jarvis_annuncio", {"messaggio": text})
            self.log("detto", f"dove c'è qualcuno: {text[:200]}")
            return "detto dove c'è qualcuno adesso (se in casa non c'è nessuno, è andato sul telefono)"
        if "bagno" in want and "piccol" not in want and not any(want in r.lower() for r in rooms if r):  # il bagno grande ha il display Google
            await self.ha.call_service("script", "annuncio_bagno", {"messaggio": text})
            self.log("detto", f"in bagno: {text[:200]}")
            return "detto dal display del bagno grande"
        name = next((r for r in rooms if r and r.lower() == want), None) or next((r for r in rooms if r and want and (want in r.lower() or r.lower() in want)), None)
        if not name:
            return "in quella stanza non c'è un altoparlante di Jarvis. Ci sono in: " + (", ".join(r for r in rooms if r) or "nessuna stanza")
        await self.ha.call_service("assist_satellite", "announce", {"entity_id": rooms[name], "message": text.strip()[:400]})
        self.log("detto", f"in {name}: {text.strip()[:200]}")
        return f"detto in {name}"

    async def more_tick(self) -> None:
        if not self.s.rules_in_ha:
            await self._grill_tick()
            await self._coffee_tick()
            await self._air_tick()
        await self._intents_tick()


class Extras(More):
    def __init__(self, house) -> None:
        self.h, self.r = house, house.r
        self.s, self.ha, self.memory, self.brain, self.bg = house.s, house.ha, house.memory, house.brain, house.bg
        self._db = sqlite3.connect(Path(self.s.data_dir) / "extras.db", check_same_thread=False)
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()
        self._dist: float | None = None  # ultima distanza da casa, in km
        self._arrived = False  # l'arrivo di questo giro è già stato preparato
        self._task: asyncio.Task | None = None
        self.ha.listeners.append(self._on_state)
        self.more_init()

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        n = 0
        while True:
            await asyncio.sleep(60)
            n += 1
            if self.ha.connected and n % 5 == 1 and self.s.heartbeat_entity in self.ha.states:
                try:
                    await self.ha.call_service("input_datetime", "set_datetime", {"entity_id": self.s.heartbeat_entity, "datetime": f"{self.brain.now():%Y-%m-%d %H:%M:%S}"})
                except Exception as err:  # noqa: BLE001
                    log.warning("battito non scritto: %s", err)
            if not self.ha.connected or not self.s.proactive:
                continue
            try:
                await self._moment_propose()
                await self.more_tick()
                if n % 30 == 1:
                    await self._charge_km()
                if n % 5 == 0:
                    await self._setback()
                    if not self.s.rules_in_ha:
                        await self._charge()
                    await self._cat()
                    await self._costs_tick()
                    await self._weekly_tick()
            except Exception:  # noqa: BLE001
                log.exception("controllo fallito")

    def _mode(self, entity: str) -> bool:
        return bool(entity) and self.r._state(entity) == "on"

    # ---------- Arrivo e uscita ----------

    def _home_coords(self) -> tuple[float, float] | None:
        a = self.ha.states.get("zone.home", {}).get("attributes", {})
        return (float(a["latitude"]), float(a["longitude"])) if "latitude" in a and "longitude" in a else None

    def _away_hours(self) -> float:
        since = float(self.memory.get("away:since") or 0)
        return (time.time() - since) / 3600 if since else 0.0

    async def _on_state(self, entity_id: str, old: dict | None, new: dict | None) -> None:
        if entity_id != self.s.person_entity or not old or not new or "unavailable" in (old["state"], new["state"]):
            return
        if old["state"] == "home" and new["state"] != "home":
            self.memory.set("away:since", str(time.time()))
            self._dist, self._arrived = None, False
        elif old["state"] != "home" and new["state"] == "home":
            asyncio.create_task(self.r._guard(self._arriving(here=True)))
        elif new["state"] != "home":
            a, home = new.get("attributes", {}), self._home_coords()
            if home and "latitude" in a and "longitude" in a:
                km = meters(home, (float(a["latitude"]), float(a["longitude"]))) / 1000
                before, self._dist = self._dist, km
                # da fuori a dentro il raggio, dopo un'assenza vera: sta tornando
                if before is not None and before >= self.s.arrival_km > km and self._away_hours() >= 0.5:
                    asyncio.create_task(self.r._guard(self._arriving(here=False)))

    async def _arriving(self, here: bool) -> None:
        if here:
            self.memory.set("away:since", "")
        if self._arrived or self.s.rules_in_ha:
            return
        self._arrived = True
        done = []
        if await self._restore():
            done.append("riscaldamento come prima")
        if self.s.car_entry_light and self.r._state("sun.sun") == "below_horizon" and self.r._state(self.s.car_entry_light) == "off" and not self._mode(self.s.guests_entity):
            await self.ha.call_service("light", "turn_on", {"entity_id": self.s.car_entry_light})
            done.append("luce dell'ingresso accesa")
        log.info("arrivo (%s): %s", "a casa" if here else f"a {self._dist:.1f} km", ", ".join(done) or "niente da fare")
        if done:
            self.log("arrivo", ("Sei arrivato" if here else f"Stavi arrivando (a {self._dist:.1f} km)") + ": " + ", ".join(done))
        if done and not here:
            self.h._sign("home", f"{self.s.user_name} sta arrivando", 20)

    async def _setback(self) -> None:
        """Casa vuota da ore: il riscaldamento scende di poco. Con ospiti o in vacanza non si tocca (la vacanza ha le sue regole)."""
        s = self.s
        if not s.away_setback_degrees or self.r.home() or self.memory.get("away:targets") or self._mode(s.vacation_entity) or self._mode(s.guests_entity):
            return
        if self._away_hours() < s.away_setback_hours:
            return
        saved = {}
        for e in s.thermostats:
            st = self.ha.states.get(e, {})
            target = st.get("attributes", {}).get("temperature")
            if st.get("state") != "heat" or not isinstance(target, (int, float)):
                continue
            low = max(MIN_HOME, target - s.away_setback_degrees)
            if low < target:
                await self.ha.call_service("climate", "set_temperature", {"entity_id": e, "temperature": low})
                saved[e] = [target, low]
        if saved:
            self.memory.set("away:targets", json.dumps(saved))
            log.info("casa vuota da %.1f ore: %d termostati abbassati di %.1f gradi", self._away_hours(), len(saved), s.away_setback_degrees)

    async def _restore(self) -> bool:
        raw = self.memory.get("away:targets")
        if not raw:
            return False
        self.memory.set("away:targets", "")
        n = 0
        for e, (target, low) in json.loads(raw).items():
            now = self.ha.states.get(e, {}).get("attributes", {}).get("temperature")
            if isinstance(now, (int, float)) and abs(now - low) < 0.3:  # se nel frattempo l'ha cambiato qualcuno, resta com'è
                await self.ha.call_service("climate", "set_temperature", {"entity_id": e, "temperature": target})
                n += 1
        return n > 0

    def arrival(self) -> str:
        raw = self.memory.get("away:targets")
        return (
            (f"fuori casa da {self._away_hours():.1f} ore" if not self.r.home() else "in casa")
            + (f", a {self._dist:.1f} km" if self._dist is not None and not self.r.home() else "")
            + (f", riscaldamento abbassato su {len(json.loads(raw))} termostati" if raw else "")
        )

    # ---------- Gatto ----------

    def cat_lines(self) -> list[str]:
        s, out = self.s, []
        if self.r._state(s.cat_food_low_entity) == "on":
            out.append("Le crocchette nella mangiatoia stanno finendo.")
        if (kg := self.r._number(s.cat_weight_entity)) is not None:
            past = json.loads(self.memory.get("cat:weights") or "[]")
            old = next((w for d, w in past if (datetime.now() - datetime.fromisoformat(d)).days >= 25), None)
            out.append(f"{s.cat_name} pesa {kg:.1f} kg" + (f" (circa un mese fa {old:.1f})" if old is not None else "") + ".")
        return out

    async def _cat(self) -> None:
        s, now = self.s, self.brain.now()
        if not s.rules_in_ha and self.r._state(s.cat_food_low_entity) == "on" and 8 <= now.hour < 22 and self.r._once("cat-food"):
            text = f"Le crocchette di {s.cat_name} stanno finendo: la mangiatoia va riempita."
            await self.h._hass_note("Jarvis: gatto", text)
            await self.h._say(text)
        if (kg := self.r._number(s.cat_weight_entity)) is not None:
            past = json.loads(self.memory.get("cat:weights") or "[]")
            if not past or (now.replace(tzinfo=None) - datetime.fromisoformat(past[0][0])).days >= 7:
                self.memory.set("cat:weights", json.dumps([[f"{now:%Y-%m-%d}", round(kg, 2)], *past][:26]))
                if len(past) >= 3 and abs(kg - past[3 if len(past) > 3 else -1][1]) >= s.cat_weight_alert_kg:
                    before = past[3 if len(past) > 3 else -1][1]
                    await self.h._hass_note("Jarvis: gatto", f"{s.cat_name} pesa {kg:.1f} kg: un mese fa erano {before:.1f}.")

    async def cat_photo(self) -> str:
        """L'ultima foto di un pasto dalla mangiatoia: descritta, e mandata sul telefono."""
        s = self.s
        if not s.cat_eat_entity:
            return "la mangiatoia non ha una telecamera collegata"
        path = f"/api/image_proxy/{s.cat_eat_entity}"
        try:
            photo = await self.ha.fetch(path)
        except Exception as err:  # noqa: BLE001
            return f"la foto non è disponibile adesso ({err})"
        when = self.r._state(s.cat_eat_entity)[11:16]
        try:
            seen = (await asyncio.wait_for(self.brain.describe_image(photo, f"Foto dalla mangiatoia del gatto {s.cat_name}. Descrivi in una frase cosa si vede."), 20)).strip()
        except Exception:  # noqa: BLE001
            seen = ""
        await self.r._notify(f"Jarvis: {s.cat_name} alle {when}", seen or "L'ultimo pasto.", image=path, tag="jarvis-cat")
        return f"foto delle {when} mandata sul telefono" + (f". Si vede: {seen} (descrizione di un modello, può sbagliare)" if seen else "")

    # ---------- Ricarica dell'auto ----------

    async def _charge_switch(self, on: bool) -> None:
        await self.ha.call_service("switch", "turn_on" if on else "turn_off", {"entity_id": self.s.car_charge_switch})

    async def _charge(self) -> None:
        s = self.s
        if not s.charge_shift or not s.car_charge_switch:
            return
        paused, tariff = self.memory.get("charge:paused"), self.r._state(s.tariff_entity)
        if paused:
            if not self.h._car_home():
                self.memory.set("charge:paused", "")  # è partita: niente da riprendere
            elif tariff != "alta" or time.time() - float(paused) > 10 * 3600:
                await self._charge_switch(True)
                self.memory.set("charge:paused", "")
                log.info("ricarica ripresa (tariffa %s)", tariff)
                self.log("auto", f"Ricarica ripartita (tariffa {tariff})")
                self.h._sign("car", "Ricarica ripartita")
            return
        if not self.h._car_home() or tariff != "alta" or self.r._state(s.car_charging_entity) != "charging":
            return
        if self.memory.get("charge:now") == f"{self.brain.now():%Y-%m-%d}":
            return  # oggi ha chiesto di caricare subito
        level, km, to_low = self.r._number(s.car_battery_entity), self.r._number(s.car_range_entity), self.h._to_low()
        if level is None or km is None or level < s.charge_min_percent or not to_low or to_low > 600:
            return
        need = sum(2 * ev["km"] for ev in await self.r.upcoming(hours=20)) * 1.3 + 30
        if km < need:
            return
        await self._charge_switch(False)
        self.memory.set("charge:paused", str(time.time()))
        log.info("ricarica in pausa: %s%%, %.0f km, ne servono %.0f, tariffa bassa tra %d minuti", level, km, need, to_low)
        self.h._sign("car", "Ricarica in pausa fino alla tariffa bassa", 30)
        self.log("auto", f"Ricarica in pausa: {level:.0f}%, {km:.0f} km, per domani ne bastano {need:.0f}")
        await self.h._hass_note("Jarvis: auto", f"L'auto ha {level:.0f}% ({km:.0f} km) e per domani ne bastano {need:.0f}: la ricarica riparte con la tariffa bassa, tra {to_low // 60} ore e {to_low % 60} minuti. Se la vuoi subito, dimmelo.")

    async def _charge_km(self) -> None:
        """I km che servono per gli impegni in calendario, scritti in Home Assistant: la pausa della ricarica la decide
        l'automazione di là, che li confronta con l'autonomia. Se Jarvis è spento il valore invecchia e vale solo il 50%."""
        s = self.s
        if not s.charge_shift or not s.charge_km_entity or s.charge_km_entity not in self.ha.states:
            return
        trips = await self.r.upcoming(hours=20)
        if self.memory.get("charge:now") == f"{self.brain.now():%Y-%m-%d}":
            need = 3000.0  # oggi ha chiesto di caricare subito: nessuna autonomia basta, quindi nessuna pausa
        else:
            need = round(sum(2 * ev["km"] for ev in trips) * 1.3 + 30)
        if s.car_leave_entity in self.ha.states:  # la prossima partenza in auto: l'automazione di là accende il clima un quarto d'ora prima
            leave = next((ev["leave"] for ev in trips if ev["km"] >= 3 and ev["leave"] > self.brain.now()), None)
            await self.ha.call_service("input_datetime", "set_datetime", {"entity_id": s.car_leave_entity, "datetime": f"{leave:%Y-%m-%d %H:%M:%S}" if leave else "2000-01-01 00:00:00"})
        await self.ha.call_service("input_number", "set_value", {"entity_id": s.charge_km_entity, "value": min(need, 3000)})

    async def charge_now(self) -> str:
        if not self.s.car_charge_switch:
            return "non ho un comando per la ricarica dell'auto"
        self.memory.set("charge:now", f"{self.brain.now():%Y-%m-%d}")
        self.memory.set("charge:paused", "")
        await self._charge_km()
        await self._charge_switch(True)
        return "ricarica avviata: per oggi non la metto più in pausa"

    def charge(self) -> str:
        if not self.s.charge_shift:
            return "spostamento della ricarica spento"
        if self.s.rules_in_ha:
            km = self.r._number(self.s.charge_km_entity)
            return "la pausa in tariffa alta la gestisce Home Assistant (automazioni jarvis_ricarica_*)" + (f"; per gli impegni in calendario servono {km:.0f} km" if km is not None and km < 3000 else "")
        return "ricarica in pausa fino alla tariffa bassa" if self.memory.get("charge:paused") else "ricarica non in pausa"

    # ---------- Collaudo delle automazioni ed energia della settimana ----------

    async def automations_check(self) -> str:
        """Le automazioni jarvis_* in Home Assistant: accese, con entità che esistono e che danno un valore."""
        domains = "sensor|binary_sensor|switch|light|climate|cover|lock|vacuum|input_boolean|input_number|input_select|input_datetime|counter|person|device_tracker|script|automation|select|number"
        bad, total = [], 0
        try:
            runs = await self._runs()
        except Exception as err:  # noqa: BLE001
            runs, _ = {}, bad.append(f"non riesco a leggere le esecuzioni ({err})")
        others = []
        for eid, st in sorted(self.ha.states.items()):
            if not eid.startswith("automation."):
                continue
            run = runs.get(str(st["attributes"].get("id", "")))
            if run and run["errors"]:
                line = f"{st['attributes'].get('friendly_name', eid)}: {run['errors']} esecuzioni con errore, l'ultima: {run['error'][:140]}"
                (bad if str(st["attributes"].get("id", "")).startswith("jarvis_") else others).append(line)
        if others:
            bad.append("Anche in automazioni non create da Jarvis: " + " | ".join(others[:5]))
        for eid, st in sorted(self.ha.states.items()):
            if not eid.startswith("automation.") or not str(st["attributes"].get("id", "")).startswith("jarvis_"):
                continue
            total += 1
            name = st["attributes"].get("friendly_name", eid)
            if st["state"] != "on":
                bad.append(f"{name}: è spenta")
                continue
            try:
                raw = (await self.ha.fetch(f"/api/config/automation/config/{st['attributes']['id']}")).decode()
            except Exception as err:  # noqa: BLE001
                bad.append(f"{name}: non riesco a leggerla ({err})")
                continue
            services = set(re.findall(r'"action":\s*"([a-z_]+\.[a-z0-9_]+)"', raw))
            for ref in sorted(set(re.findall(rf"\b(?:{domains})\.[a-z0-9_]+\b", raw)) - services):
                if ref.split(".")[1] in ("turn_on", "turn_off", "last_changed", "last_reported", "attributes", "state") or ref.endswith("_"):
                    continue
                cur = self.ha.states.get(ref)
                if cur is None:
                    bad.append(f"{name}: {ref} non esiste più")
                elif cur["state"] in ("unknown", "unavailable"):
                    try:
                        days = (datetime.now(timezone.utc) - datetime.fromisoformat(cur["last_changed"])).total_seconds() / 86400
                    except (KeyError, ValueError, TypeError):
                        days = 0
                    if days >= 2:
                        bad.append(f"{name}: {ref} è senza valore da {days:.0f} giorni")
        if not total:
            return "non trovo automazioni jarvis_* in Home Assistant"
        return f"{total} automazioni controllate, " + ("tutte a posto" if not bad else f"{len(bad)} problemi:\n" + "\n".join(bad[:25]))

    async def _runs(self) -> dict[str, dict]:
        """Le ultime esecuzioni che Home Assistant tiene per ogni automazione: l'ultima e quante sono finite in errore."""
        out: dict[str, dict] = {}
        for t in await self.ha.command("trace/list", domain="automation") or []:
            d = out.setdefault(str(t.get("item_id")), {"errors": 0, "error": "", "last": "", "when": ""})
            how, err = str(t.get("script_execution") or ""), str(t.get("error") or "")
            if how == "error" or err:
                d["errors"] += 1
                d["error"] = err or "errore"
            start = str((t.get("timestamp") or {}).get("start") or "")
            if start >= d["when"]:
                d["when"], d["last"] = start, "error" if (how == "error" or err) else how
        return out

    async def automations(self) -> list[dict]:
        """Le automazioni jarvis_* per la pagina: cosa fanno, se sono accese, quando sono scattate e com'è andata."""
        try:
            runs = await self._runs()
        except Exception:  # noqa: BLE001
            runs = {}
        if not hasattr(self, "_auto_desc"):
            self._auto_desc: dict[str, str] = {}
        out = []
        for eid, st in self.ha.states.items():
            aid = str(st["attributes"].get("id", ""))
            if not eid.startswith("automation.") or not aid.startswith("jarvis_"):
                continue
            if aid not in self._auto_desc:
                try:
                    self._auto_desc[aid] = str(json.loads(await self.ha.fetch(f"/api/config/automation/config/{aid}")).get("description") or "")
                except Exception:  # noqa: BLE001
                    self._auto_desc[aid] = ""
            run = runs.get(aid, {})
            out.append({"id": aid, "entity": eid, "name": str(st["attributes"].get("friendly_name", eid)).removeprefix("Jarvis - ").removeprefix("Jarvis: "), "about": self._auto_desc[aid].split(" Creata da Jarvis")[0],
                        "on": st["state"] == "on", "last": st["attributes"].get("last_triggered"), "result": run.get("last", ""), "errors": run.get("errors", 0), "error": run.get("error", "")})
        return sorted(out, key=lambda a: a["name"].lower())

    async def automation_set(self, automation_id: str, on: bool) -> bool:
        eid = next((e for e, st in self.ha.states.items() if e.startswith("automation.") and st["attributes"].get("id") == automation_id), None)
        if not eid or not automation_id.startswith("jarvis_"):
            return False
        await self.ha.call_service("automation", "turn_on" if on else "turn_off", {"entity_id": eid})
        return True

    async def hammam_at(self, at: str) -> str:
        s = self.s
        if s.hammam_time_entity not in self.ha.states:
            return "in Home Assistant manca l'orario dell'hammam"
        if not at.strip():
            await self.ha.call_service("input_datetime", "set_datetime", {"entity_id": s.hammam_time_entity, "datetime": "2000-01-01 00:00:00"})
            return "programmazione dell'hammam tolta"
        try:
            when = datetime.strptime(at.strip(), "%Y-%m-%d %H:%M").replace(tzinfo=self.brain.now().tzinfo)
        except ValueError:
            return "orario non valido: usa AAAA-MM-GG HH:MM"
        if when <= self.brain.now():
            return "quell'ora è già passata"
        lead = int(self.r._number(s.hammam_lead_entity) or 30)
        await self.ha.call_service("input_datetime", "set_datetime", {"entity_id": s.hammam_time_entity, "datetime": f"{when:%Y-%m-%d %H:%M}:00"})
        start = max(when - timedelta(minutes=lead), self.brain.now())
        self.log("azione", f"Hammam pronta per le {when:%H:%M}")
        return f"fatto: Home Assistant accende l'hammam alle {start:%H:%M}, {lead} minuti prima, per averla pronta alle {when:%H:%M} del {when:%d.%m}; quando la cabina è a temperatura arriva l'avviso. Se dopo due ore è ancora accesa la spegne"

    async def phone_links(self, title: str, text: str, links: list[dict]) -> str:
        good = [{"label": str(k.get("label") or "Apri")[:25], "url": str(k.get("url") or "").strip()} for k in (links or []) if str(k.get("url") or "").strip().startswith("https://")][:3]
        if not good:
            return "nessun link valido: servono indirizzi che iniziano con https://"
        if not self.s.notify_service:
            return "non ho un telefono a cui mandare notifiche"
        data = {"url": good[0]["url"], "clickAction": good[0]["url"], "actions": [{"action": "URI", "title": k["label"], "uri": k["url"]} for k in good]}
        await self.ha.call_service("notify", self.s.notify_service, {"title": title.strip()[:60] or "Jarvis", "message": text.strip()[:400], "data": data})
        return f"mandati sul telefono {len(good)} link: toccando la notifica si apre il primo"

    def costs_data(self, days: int = 14) -> dict:
        data = self._days(max(1, min(days, 90)))
        models: dict[str, float] = {}
        for d in data.values():
            for m, usd in d["models"].items():
                models[m] = models.get(m, 0) + usd
        return {"days": [{"day": day, "usd": round(d["usd"], 3), "calls": d["calls"], "chars": d["chars"]} for day, d in sorted(data.items())],
                "models": [{"model": m.removeprefix("claude-"), "usd": round(u, 3)} for m, u in sorted(models.items(), key=lambda x: -x[1])],
                "usd": round(sum(d["usd"] for d in data.values()), 2), "calls": sum(d["calls"] for d in data.values()), "chars": sum(d["chars"] for d in data.values())}

    async def _used(self, entity: str, days: int) -> float | None:
        """I kWh passati da un contatore negli ultimi giorni: somma degli aumenti, così regge l'azzeramento di inizio mese."""
        start = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        end = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # senza la fine Home Assistant dà un giorno solo
        rows = json.loads(await self.ha.fetch(f"/api/history/period/{start}?end_time={end}&filter_entity_id={entity}&minimal_response&no_attributes"))
        total, last = 0.0, None
        for row in rows[0] if rows else []:
            try:
                v = float(row["state"])
            except (ValueError, TypeError):
                continue
            if last is not None and v > last:
                total += v - last
            last = v
        return total if last is not None else None

    async def energy_week(self, days: int = 7) -> str:
        days = max(1, min(int(days or 7), 31))
        high, low = (self.r._number(e) or 0.0 for e in self.s.energy_price_entities)
        lines = []
        for name, (e_high, e_low) in self.s.energy_meters.items():
            try:
                a, b = await self._used(e_high, days), await self._used(e_low, days)
            except Exception as err:  # noqa: BLE001
                lines.append(f"{name}: non disponibile ({err})")
                continue
            if a is None and b is None:
                continue
            a, b = a or 0.0, b or 0.0
            share = f", {100 * b / (a + b):.0f}% in tariffa bassa" if a + b > 0 else ""
            lines.append(f"{name}: {a + b:.0f} kWh (alta {a:.0f}, bassa {b:.0f}{share}), circa {a * high + b * low:.2f} franchi")
            if name == "Auto" and b > 0 and high > low:
                lines.append(f"Caricare l'auto in tariffa bassa ha fatto risparmiare circa {b * (high - low):.2f} franchi rispetto alla alta")
        return f"Energia degli ultimi {days} giorni (contatori di Home Assistant, prezzi di adesso):\n" + "\n".join(lines) if lines else "non ho contatori di energia da leggere"

    async def _weekly_tick(self) -> None:
        now = self.brain.now()
        if now.weekday() == 6 and now.hour == 10 and self.r._once("auto-check"):
            out = await self.automations_check()
            if "problemi" in out or "non trovo" in out:
                await self.r._notify("Jarvis: collaudo delle automazioni", out[:900])
            self.log("collaudo", out.split("\n")[0])
        if now.weekday() == 6 and now.hour == 18 and self.r._once("energy-week"):
            await self.r._notify("Jarvis: energia della settimana", (await self.energy_week(7))[:900])

    # ---------- Costi ----------

    def record(self, model: str, usage) -> None:
        """Una chiamata a un modello: i gettoni contati per giorno e modello."""
        n = lambda k: int(getattr(usage, k, 0) or 0)  # noqa: E731
        with self._lock:
            self._db.execute(
                "INSERT INTO usage(day, model, calls, input, cache_read, cache_write, output) VALUES (?,?,1,?,?,?,?) ON CONFLICT(day, model) DO UPDATE SET "
                "calls=calls+1, input=input+excluded.input, cache_read=cache_read+excluded.cache_read, cache_write=cache_write+excluded.cache_write, output=output+excluded.output",
                (f"{self.brain.now():%Y-%m-%d}", model, n("input_tokens"), n("cache_read_input_tokens"), n("cache_creation_input_tokens"), n("output_tokens")),
            )
            self._db.commit()

    def spoke(self, chars: int) -> None:
        with self._lock:
            self._db.execute("INSERT INTO spoken(day, chars) VALUES (?,?) ON CONFLICT(day) DO UPDATE SET chars=chars+excluded.chars", (f"{self.brain.now():%Y-%m-%d}", chars))
            self._db.commit()

    def _usd(self, model: str, inp: int, read: int, write: int, out: int) -> float:
        p = next((v for k, v in self.s.model_prices.items() if model.startswith(k)), None)
        if not p:
            return 0.0
        return (inp * p[0] + read * p[2] + write * p[0] * 1.25 + out * p[1]) / 1e6

    def _days(self, days: int) -> dict[str, dict]:
        since = f"{self.brain.now() - timedelta(days=days - 1):%Y-%m-%d}"
        with self._lock:
            rows = self._db.execute("SELECT day, model, calls, input, cache_read, cache_write, output FROM usage WHERE day>=? ORDER BY day", (since,)).fetchall()
            said = dict(self._db.execute("SELECT day, chars FROM spoken WHERE day>=?", (since,)).fetchall())
        out: dict[str, dict] = {}
        for day, model, calls, *tok in rows:
            d = out.setdefault(day, {"usd": 0.0, "calls": 0, "models": {}, "chars": said.get(day, 0)})
            usd = self._usd(model, *tok)
            d["usd"] += usd
            d["calls"] += calls
            d["models"][model] = d["models"].get(model, 0) + usd
        for day, chars in said.items():
            out.setdefault(day, {"usd": 0.0, "calls": 0, "models": {}, "chars": chars})
        return out

    def costs(self, days: int = 7) -> str:
        data = self._days(max(1, min(days, 90)))
        if not data:
            return "non ho ancora contato niente: il conto è partito adesso"
        total, models = sum(d["usd"] for d in data.values()), {}
        for d in data.values():
            for m, usd in d["models"].items():
                models[m] = models.get(m, 0) + usd
        lines = [
            f"Ultimi {len(data)} giorni contati: circa {total:.2f} dollari di modelli ({sum(d['calls'] for d in data.values())} chiamate), {sum(d['chars'] for d in data.values())} caratteri di voce.",
            "Per modello: " + "; ".join(f"{m.removeprefix('claude-')} {usd:.2f}" for m, usd in sorted(models.items(), key=lambda x: -x[1])),
            "Per giorno: " + "; ".join(f"{day[5:]} {d['usd']:.2f}" for day, d in sorted(data.items())),
            "È una stima dai gettoni contati (i consulti al modello grande e le scritture in cache sono approssimati); la voce si paga a caratteri secondo l'abbonamento ElevenLabs.",
        ]
        return "\n".join(lines)

    async def _costs_tick(self) -> None:
        now = self.brain.now()
        if now.hour == 9 and self.r._once("costs-day"):
            data = self._days(9)
            yesterday = data.get(f"{now - timedelta(days=1):%Y-%m-%d}")
            before = [d["usd"] for day, d in data.items() if day < f"{now - timedelta(days=1):%Y-%m-%d}"]
            if yesterday and len(before) >= 3 and yesterday["usd"] > 1 and yesterday["usd"] > 3 * statistics.median(before):
                await self.r._notify("Jarvis: spesa insolita", f"Ieri i modelli sono costati circa {yesterday['usd']:.2f} dollari, di solito {statistics.median(before):.2f}. Chiedimi «quanto costi» per il dettaglio.")
        if now.weekday() == 6 and now.hour == 18 and self.r._once("costs-week"):
            await self.r._notify("Jarvis: i miei costi della settimana", self.costs(7).split("\n")[0])

    # ---------- Momenti ----------

    def _lights(self) -> list[str]:
        skip = [p.strip() for p in self.s.whisper_ignore_lights.split(",") if p.strip()]
        return [
            e for e, st in self.ha.states.items()
            if e.startswith("light.") and st.get("state") in ("on", "off") and "entity_id" not in st.get("attributes", {})
            and "linus_dashboard" not in e and not any(p in e for p in skip)
            and not str(st.get("attributes", {}).get("friendly_name") or "").lower().startswith(("ventola", "channel", "output"))
        ]

    def moment_save(self, name: str, scripts: list[str] | None = None) -> str:
        """La casa com'è adesso (luci e tende), più eventuali script, sotto un nome."""
        name = name.strip().lower()[:40]
        if not name:
            return "manca il nome del momento"
        steps, off = [], []
        for e in self._lights():
            st = self.ha.states[e]
            a = st.get("attributes", {})
            if st["state"] == "off":
                off.append(e)
                continue
            data = {"entity_id": e}
            if a.get("brightness") is not None:
                data["brightness"] = a["brightness"]
            if a.get("color_mode") == "color_temp" and a.get("color_temp_kelvin"):
                data["color_temp_kelvin"] = a["color_temp_kelvin"]
            elif a.get("color_mode") in ("hs", "rgb", "xy", "rgbw", "rgbww") and a.get("rgb_color"):
                data["rgb_color"] = list(a["rgb_color"])
            steps.append(["light", "turn_on", data])
        lit = len(steps)
        if off:
            steps.append(["light", "turn_off", {"entity_id": off}])
        covers = 0
        for e, st in self.ha.states.items():
            a = st.get("attributes", {})
            if e.startswith("cover.") and a.get("device_class") in MOVING_COVERS and isinstance(a.get("current_position"), (int, float)) and e not in self.ha.ignore:
                steps.append(["cover", "set_cover_position", {"entity_id": e, "position": a["current_position"]}])
                covers += 1
        added = [x for x in (scripts or []) if x.startswith("script.") and x in self.ha.states]
        steps += [["script", "turn_on", {"entity_id": x}] for x in added]
        with self._lock:
            self._db.execute("INSERT INTO moments(name, steps, created) VALUES (?,?,?) ON CONFLICT(name) DO UPDATE SET steps=excluded.steps", (name, json.dumps(steps), time.time()))
            self._db.commit()
        return f"momento «{name}» salvato: {lit} luci accese, {len(off)} spente, {covers} tende" + (f", {len(added)} script" if added else "") + ". Lo richiami dicendo il nome."

    def _moment(self, name: str) -> tuple[str, list] | None:
        want = name.strip().lower()
        with self._lock:
            rows = self._db.execute("SELECT name, steps FROM moments").fetchall()
        row = next((r for r in rows if r[0] == want), None) or next((r for r in rows if want and (want in r[0] or r[0] in want)), None)
        return (row[0], json.loads(row[1])) if row else None

    async def moment_run(self, name: str) -> str:
        found = self._moment(name)
        if not found:
            return "non ho un momento con questo nome. Quelli salvati: " + (self.moments() or "nessuno")
        name, steps = found
        failed = 0
        for domain, service, data in steps:
            if domain not in ("light", "cover", "script"):
                continue
            try:
                await self.ha.call_service(domain, service, data)
            except Exception as err:  # noqa: BLE001
                failed += 1
                log.warning("momento %s: %s.%s non riuscito: %s", name, domain, service, err)
        with self._lock:
            self._db.execute("INSERT INTO moment_runs(name, ts) VALUES (?,?)", (name, time.time()))
            self._db.commit()
        self.log("momento", f"Preparato «{name}»")
        return f"momento «{name}» preparato" + (f" ({failed} cose non hanno risposto)" if failed else "")

    def moments(self) -> str:
        with self._lock:
            rows = self._db.execute("SELECT m.name, m.steps, (SELECT COUNT(*) FROM moment_runs r WHERE r.name=m.name) FROM moments m ORDER BY m.name").fetchall()
        return "\n".join(f"{n} | {len(json.loads(s))} passi | usato {c} volte" for n, s, c in rows)

    def moment_remove(self, name: str) -> str:
        found = self._moment(name)
        if not found:
            return "non ho un momento con questo nome"
        with self._lock:
            self._db.execute("DELETE FROM moments WHERE name=?", (found[0],))
            self._db.execute("DELETE FROM moment_runs WHERE name=?", (found[0],))
            self._db.commit()
        return f"momento «{found[0]}» tolto"

    async def _moment_propose(self) -> None:
        """Se un momento torna sempre alla stessa ora, poco prima Jarvis lo propone. Una volta al giorno, solo se in casa."""
        if not self.r.home() or self._mode(self.s.guests_entity):
            return
        now = self.brain.now()
        with self._lock:
            rows = self._db.execute("SELECT name, ts FROM moment_runs WHERE ts>?", (time.time() - 21 * 86400,)).fetchall()
        by: dict[str, dict[str, int]] = {}
        for name, ts in rows:
            t = datetime.fromtimestamp(ts, now.tzinfo)
            by.setdefault(name, {})[f"{t:%Y-%m-%d}"] = t.hour * 60 + t.minute
        for name, days in by.items():
            if len(days) < 3 or f"{now:%Y-%m-%d}" in days:
                continue
            minutes = list(days.values())
            if max(minutes) - min(minutes) > 90:
                continue
            usual = statistics.mean(minutes)
            if usual - 10 <= now.hour * 60 + now.minute <= usual and not self.bg._may_speak() and self.r._once(f"moment-{name}"):
                log.info("propongo il momento %s", name)
                await self.bg._speak(f"Di solito a quest'ora prepari «{name}». Vuoi che lo faccia?", True)

