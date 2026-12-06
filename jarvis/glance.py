"""Lo schermo a riposo: due o tre cose che contano adesso, mostrate in piccolo sotto Jarvis quando nessuno parla.

Il prossimo impegno in calendario, un elettrodomestico che sta lavorando, l'auto in carica. Niente di più:
se non c'è niente da dire, lo schermo resta vuoto.
"""

import logging
import time
from datetime import datetime, timedelta

log = logging.getLogger("jarvis.glance")
RUNNING = {"run", "running", "wash", "washing", "drying", "rinse", "spin", "on"}


class Glance:
    def __init__(self, settings, ha, bg) -> None:
        self.s, self.ha, self.bg = settings, ha, bg
        self._agenda: tuple[float, list[str]] = (0.0, [])

    def _state(self, entity: str) -> str:
        return str(self.ha.states.get(entity, {}).get("state") or "")

    async def _next_event(self) -> dict | None:
        at, rows = self._agenda
        if time.time() - at > 600:
            rows = await self.bg._agenda()
            self._agenda = (time.time(), rows)
        now = self.bg.brain.now()
        for row in rows:
            start, _, rest = row.partition(" ")
            title = rest.rsplit(" [", 1)[0].strip()
            if "T" not in start:
                continue  # giornata intera: non ha un'ora da ricordare
            try:
                when = datetime.fromisoformat(start)
            except ValueError:
                continue
            if when.tzinfo and not now.tzinfo:
                when = when.astimezone().replace(tzinfo=None)
            if now - timedelta(minutes=5) <= when <= now + timedelta(hours=14):
                day = "" if when.date() == now.date() else "domani "
                return {"icon": "calendar", "text": f"{day}{when:%H:%M} · {title[:60]}"}
        return None

    def _appliances(self) -> list[dict]:
        out = []
        for name, cfg in self.s.appliances.items():
            label = name.split(" ", 1)[-1].split("'")[-1].capitalize()
            if (ent := cfg.get("state")) and self._state(ent).lower() in cfg.get("running", RUNNING):
                end = self._state(ent.replace("_machine_state", "_completion_time"))
                text = f"{label} in corso"
                try:
                    if left := cfg.get("remaining"):  # minuti che mancano, invece dell'ora di fine
                        end = (datetime.now().astimezone() + timedelta(minutes=float(self._state(left)))).isoformat()
                    done = datetime.fromisoformat(end)
                    mins = int((done.timestamp() - time.time()) / 60)
                    if 0 < mins < 600:
                        text = f"{label}: finisce alle {done.astimezone():%H:%M}"
                except ValueError:
                    pass
                out.append({"icon": cfg.get("icon", "washer"), "text": text})
            elif (ent := cfg.get("progress")):
                try:
                    pct = float(self._state(ent))
                except ValueError:
                    continue
                if 0 < pct < 100:
                    out.append({"icon": cfg.get("icon", "dish"), "text": f"{label} al {pct:.0f} per cento"})
        return out

    def _car(self) -> dict | None:
        if self._state(self.s.car_charging_entity).lower() != "charging":
            return None
        level = self._state(self.s.car_battery_entity)
        return {"icon": "car", "text": "Auto in carica" + (f" · {float(level):.0f}%" if level.replace(".", "", 1).isdigit() else "")}

    async def items(self) -> list[dict]:
        out: list[dict] = []
        try:
            if (house := self.bg.tools.house) and house.out.parcel:
                out.append({"icon": "box", "text": f"Pacco al portone dalle {datetime.fromtimestamp(house.out.parcel['since']):%H:%M}"})
            if ev := await self._next_event():
                out.append(ev)
            out += self._appliances()
            if car := self._car():
                out.append(car)
        except Exception as err:  # noqa: BLE001
            log.warning("schermo a riposo: %s", err)
        return out[:3]
