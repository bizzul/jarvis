"""Ponte verso l'interfaccia grafica: eventi «ui» sul canale live.

Tre cose arrivano al display senza passare dalle parole di Jarvis:
- le azioni vere sulla casa (una luce accesa disegna la lampadina);
- i timer: quelli che tiene Jarvis (strumento `timer`) e quelli attivi in Home Assistant;
- il meteo, che colora l'alone d'ambiente.

Formato dell'evento, tutti i campi facoltativi:
    {"type": "ui", "gesture": "bulb", "timer": {"name", "seconds", "total", "paused", "done"},
     "timers": [...], "sync": true, "weather": "rain"}
`timers` + `sync` è la fotografia completa mandata a ogni interfaccia che si collega.
"""

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

from .events import Bus
from .ha import HomeAssistant

log = logging.getLogger("jarvis.ui")

# dominio del servizio chiamato -> figura
GESTURES = {
    "light": "bulb",
    "climate": "thermo", "water_heater": "thermo", "humidifier": "thermo",
    "lock": "lock", "alarm_control_panel": "lock",
    "media_player": "note",
    "cover": "house",
    "scene": "check", "script": "check", "switch": "check", "fan": "check", "vacuum": "check",
    "input_boolean": "check", "button": "check", "automation": "check",
}
# stato dell'entità meteo -> colore dell'alone
WEATHER = {
    "rainy": "rain", "pouring": "rain", "lightning": "rain", "lightning-rainy": "rain", "hail": "rain",
    "snowy": "snow", "snowy-rainy": "snow",
    "sunny": "sun", "clear-night": "moon",
    "cloudy": "cloud", "partlycloudy": "cloud", "fog": "cloud", "windy": "cloud", "windy-variant": "cloud",
}


def _hms(value: object) -> float:
    """'0:10:00' -> 600.0 (Home Assistant scrive così durata e tempo rimasto)."""
    try:
        parts = [float(p) for p in str(value).split(":")]
    except ValueError:
        return 0.0
    return sum(p * 60**i for i, p in enumerate(reversed(parts)))


class UiBridge:
    def __init__(self, ha: HomeAssistant, bus: Bus, data_dir: str) -> None:
        self.ha, self.bus = ha, bus
        self.path = Path(data_dir) / "timers.json"
        self.own: dict[str, dict] = {}  # timer di Jarvis: nome -> {"ends": epoch, "total": secondi}
        self._tasks: dict[str, asyncio.Task] = {}
        self.on_expire: Callable[[str], Awaitable[None]] | None = None
        ha.listeners.append(self._on_state)

    # ---------- Ciclo di vita ----------

    def start(self) -> None:
        """Riprende i timer rimasti da prima del riavvio."""
        try:
            saved = json.loads(self.path.read_text())
        except (OSError, ValueError):
            saved = {}
        for name, t in saved.items():
            if t.get("ends", 0) > time.time():
                self.own[name] = t
                self._tasks[name] = asyncio.create_task(self._run(name, t["ends"] - time.time()))
        self._save()

    def stop(self) -> None:
        for task in self._tasks.values():
            task.cancel()

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.own))
        except OSError as err:
            log.warning("timer non salvati: %s", err)

    # ---------- Timer di Jarvis ----------

    def set_timer(self, name: str, seconds: float) -> str:
        name = name.strip().lower()
        if seconds <= 0:
            return "durata non valida"
        self._drop(name)
        self.own[name] = {"ends": time.time() + seconds, "total": seconds}
        self._tasks[name] = asyncio.create_task(self._run(name, seconds))
        self._save()
        self.bus.publish({"type": "ui", "timer": {"name": name, "seconds": seconds, "total": seconds}})
        return f"timer {name or 'senza nome'} avviato: {int(seconds)} secondi"

    def cancel_timer(self, name: str) -> str:
        name = name.strip().lower()
        if name not in self.own and len(self.own) == 1 and not name:
            name = next(iter(self.own))
        if name not in self.own:
            return "nessun timer con questo nome. Attivi: " + (", ".join(n or "senza nome" for n in self.own) or "nessuno")
        self._drop(name)
        self._save()
        self.bus.publish({"type": "ui", "timer": {"name": name, "seconds": 0}})
        return f"timer {name or 'senza nome'} annullato"

    def list_timers(self) -> str:
        rows = [f"{t['name'] or 'senza nome'}: {int(t['seconds'])} secondi rimasti{' (in pausa)' if t.get('paused') else ''}" for t in self._all()]
        return "\n".join(rows) or "nessun timer attivo"

    def _drop(self, name: str) -> None:
        self.own.pop(name, None)
        task = self._tasks.pop(name, None)
        if task and task is not asyncio.current_task():
            task.cancel()

    async def _run(self, name: str, delay: float) -> None:
        await asyncio.sleep(max(0.0, delay))
        self.own.pop(name, None)
        self._tasks.pop(name, None)
        self._save()
        self.bus.publish({"type": "ui", "timer": {"name": name, "seconds": 0, "done": True}})
        if self.on_expire:
            try:
                await self.on_expire(name)
            except Exception:  # noqa: BLE001 - l'avviso a voce non deve far cadere nulla
                log.exception("avviso di fine timer fallito")

    # ---------- Home Assistant ----------

    def _ha_timer(self, entity_id: str, state: dict | None) -> dict | None:
        """Un timer di Home Assistant come lo vuole l'interfaccia; None se non va mostrato."""
        if not state:
            return None
        attrs = state.get("attributes", {})
        name = attrs.get("friendly_name") or ""
        if not name or name == entity_id:  # senza un nome leggibile è un timer tecnico di qualche automazione
            return None
        total = _hms(attrs.get("duration", 0))
        if state["state"] == "active":
            try:
                left = datetime.fromisoformat(attrs["finishes_at"]).timestamp() - time.time()
            except (KeyError, ValueError):
                left = total
            return {"name": name.lower(), "seconds": max(0.0, left), "total": total}
        if state["state"] == "paused":
            return {"name": name.lower(), "seconds": _hms(attrs.get("remaining", 0)), "total": total, "paused": True}
        return {"name": name.lower(), "seconds": 0}

    def _weather(self) -> str | None:
        for entity_id, s in self.ha.states.items():
            if entity_id.startswith("weather."):
                return WEATHER.get(s["state"])
        return None

    async def _on_state(self, entity_id: str, old: dict | None, new: dict | None) -> None:
        if entity_id.startswith("timer."):
            timer = self._ha_timer(entity_id, new)
            if not timer:
                return
            if timer["seconds"] == 0 and old and old["state"] == "active":
                try:  # arrivato in fondo (non annullato a metà): l'interfaccia suona la campanella
                    ended = datetime.fromisoformat(old["attributes"]["finishes_at"]).timestamp()
                    timer["done"] = time.time() >= ended - 2
                except (KeyError, ValueError):
                    pass
            self.bus.publish({"type": "ui", "timer": timer})
        elif entity_id.startswith("weather.") and new and (not old or old["state"] != new["state"]):
            self.bus.publish({"type": "ui", "weather": WEATHER.get(new["state"])})

    # ---------- Per l'interfaccia ----------

    def _all(self) -> list[dict]:
        now = time.time()
        timers = [{"name": n, "seconds": t["ends"] - now, "total": t["total"]} for n, t in self.own.items()]
        for entity_id, s in self.ha.states.items():
            if entity_id.startswith("timer.") and s["state"] in ("active", "paused"):
                if timer := self._ha_timer(entity_id, s):
                    timers.append(timer)
        return timers

    def snapshot(self) -> dict:
        """Fotografia per un'interfaccia appena collegata."""
        return {"type": "ui", "sync": True, "timers": self._all(), "weather": self._weather()}

    def action(self, domain: str, service: str) -> None:
        """Un servizio di casa è andato a buon fine: l'interfaccia disegna la figura giusta."""
        if gesture := GESTURES.get(domain):
            self.bus.publish({"type": "ui", "gesture": gesture})
