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
import sqlite3
import statistics
import threading
import time
from datetime import datetime, timedelta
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


class Extras:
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
            if not self.ha.connected or not self.s.proactive:
                continue
            try:
                await self._moment_propose()
                if n % 5 == 0:
                    await self._setback()
                    await self._charge()
                    await self._cat()
                    await self._costs_tick()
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
        if self._arrived:
            return
        self._arrived = True
        done = []
        if await self._restore():
            done.append("riscaldamento come prima")
        if self.s.car_entry_light and self.r._state("sun.sun") == "below_horizon" and self.r._state(self.s.car_entry_light) == "off" and not self._mode(self.s.guests_entity):
            await self.ha.call_service("light", "turn_on", {"entity_id": self.s.car_entry_light})
            done.append("luce dell'ingresso accesa")
        log.info("arrivo (%s): %s", "a casa" if here else f"a {self._dist:.1f} km", ", ".join(done) or "niente da fare")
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
        if self.r._state(s.cat_food_low_entity) == "on" and 8 <= now.hour < 22 and self.r._once("cat-food"):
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
        await self.h._hass_note("Jarvis: auto", f"L'auto ha {level:.0f}% ({km:.0f} km) e per domani ne bastano {need:.0f}: la ricarica riparte con la tariffa bassa, tra {to_low // 60} ore e {to_low % 60} minuti. Se la vuoi subito, dimmelo.")

    async def charge_now(self) -> str:
        if not self.s.car_charge_switch:
            return "non ho un comando per la ricarica dell'auto"
        self.memory.set("charge:now", f"{self.brain.now():%Y-%m-%d}")
        self.memory.set("charge:paused", "")
        await self._charge_switch(True)
        return "ricarica avviata: per oggi non la metto più in pausa"

    def charge(self) -> str:
        if not self.s.charge_shift:
            return "spostamento della ricarica spento"
        return "ricarica in pausa fino alla tariffa bassa" if self.memory.get("charge:paused") else "ricarica non in pausa"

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
