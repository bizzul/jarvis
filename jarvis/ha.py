"""Client Home Assistant: specchio live degli stati via WebSocket + chiamate servizi via REST."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import aiohttp

from . import net

log = logging.getLogger("jarvis.ha")

Listener = Callable[[str, dict | None, dict | None], Awaitable[None]]
EventListener = Callable[[str, dict], Awaitable[None]]

# Eventi di Home Assistant che Jarvis ascolta oltre ai cambi di stato.
# jarvis_said: un'automazione ha fatto dire qualcosa a Jarvis da uno speaker ({"message": ..., "satellites": [...]}).
EVENTS = ("jarvis_said", "mobile_app_notification_action")
DEAD = ("unavailable", "unknown")
REGISTRY_EVENTS = ("area_registry_updated", "device_registry_updated", "entity_registry_updated")


class HomeAssistant:
    def __init__(self, url: str, token: str) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.states: dict[str, dict] = {}
        self.entity_area: dict[str, str] = {}
        self.area_aliases: dict[str, list[str]] = {}  # nome della stanza in HA → i suoi altri nomi (gli «alias» dati in HA)
        self.entity_entry: dict[str, tuple[str, str]] = {}  # entità -> (integrazione, id della sua configurazione)
        self.ignore: set[str] = set()  # sensori guasti da non riportare (li imposta il server)
        # L'auto dorme per risparmiare batteria: da addormentata non riceve comandi e i suoi valori sono vecchi
        # (dopo un riavvio di HA anche inventati: un baule "aperto"). Li imposta il server dalla configurazione.
        self.car: dict[str, str] = {}  # anchor (una sua entità), status (on = sveglia), wake (script che la sveglia), port, cable
        self.car_set: set[str] = set()  # tutte le entità dello stesso dispositivo dell'auto
        self.voice_players: set[str] = set()  # i media player degli speaker vocali: ci suona la voce di Jarvis
        self.listeners: list[Listener] = []
        self.event_listeners: list[EventListener] = []
        self.connected = False
        self._ws: Any = None
        self._pending: dict[int, asyncio.Future] = {}
        self._cmd_id = 100000
        self._session: aiohttp.ClientSession | None = None
        self._task: asyncio.Task | None = None

    @property
    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    async def start(self) -> None:
        self._session = net.session(30)
        self._task = asyncio.create_task(self._ws_loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        if self._session:
            await self._session.close()

    # ---------- WebSocket ----------

    async def _ws_loop(self) -> None:
        while True:
            try:
                await self._ws_run()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001 - riconnessione
                log.warning("WebSocket HA caduto: %s", err)
            self.connected = False
            await asyncio.sleep(5)

    async def _ws_run(self) -> None:
        assert self._session
        ws_url = self.url.replace("http", "ws", 1) + "/api/websocket"
        async with self._session.ws_connect(ws_url, max_msg_size=0, heartbeat=30, timeout=30) as ws:
            await ws.receive_json()  # auth_required
            await ws.send_json({"type": "auth", "access_token": self.token})
            if (await ws.receive_json()).get("type") != "auth_ok":
                raise RuntimeError("autenticazione HA rifiutata: controlla JARVIS_HA_TOKEN")
            self._ws = ws

            cmds = {
                1: "config/area_registry/list",
                2: "config/device_registry/list",
                3: "config/entity_registry/list",
                4: "get_states",
            }
            for mid, typ in cmds.items():
                await ws.send_json({"id": mid, "type": typ})
            await ws.send_json({"id": 5, "type": "subscribe_events", "event_type": "state_changed"})
            for n, event_type in enumerate(EVENTS):
                await ws.send_json({"id": 6 + n, "type": "subscribe_events", "event_type": event_type})

            for n, event_type in enumerate(REGISTRY_EVENTS):
                await ws.send_json({"id": 50 + n, "type": "subscribe_events", "event_type": event_type})

            results: dict[int, Any] = {}
            fresh: dict[int, Any] = {}  # registri richiesti di nuovo dopo una modifica in HA (id 101-103, 201-203...)
            base = 0
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    break
                data = msg.json()
                if data.get("type") == "result" and data.get("id") in self._pending:
                    fut = self._pending.pop(data["id"])
                    if not fut.done():
                        fut.set_result(data)
                elif data.get("type") == "result" and data.get("id") in cmds:
                    results[data["id"]] = data.get("result") or []
                    if len(results) == len(cmds):
                        self._load(results)
                        self.connected = True
                        log.info("HA connesso: %d entità", len(self.states))
                elif data.get("type") == "result" and base and base < data.get("id", 0) <= base + 3:
                    fresh[data["id"] - base] = data.get("result") or []
                    if len(fresh) == 3:
                        self._load_areas(fresh)
                        log.info("stanze aggiornate: %d entità con stanza", len(self.entity_area))
                elif data.get("type") == "event":
                    event = data["event"]
                    if event.get("event_type", "state_changed") == "state_changed":
                        await self._on_event(event["data"])
                    elif event.get("event_type") in REGISTRY_EVENTS:
                        base, fresh = base + 100, {}  # una stanza o un dispositivo è cambiato: si rileggono
                        for mid in (1, 2, 3):
                            await ws.send_json({"id": base + mid, "type": cmds[mid]})
                    else:
                        for listener in self.event_listeners:
                            try:
                                await listener(event["event_type"], event.get("data") or {})
                            except Exception:  # noqa: BLE001
                                log.exception("listener di evento fallito")

    def _load(self, r: dict[int, Any]) -> None:
        self.states = {s["entity_id"]: s for s in r[4]}
        self._load_areas(r)

    def _load_areas(self, r: dict[int, Any]) -> None:
        areas = {a["area_id"]: a["name"] for a in r[1]}
        self.area_aliases = {a["name"]: [str(x) for x in a.get("aliases") or []] for a in r[1]}
        dev_area = {d["id"]: d.get("area_id") for d in r[2]}
        self.entity_area = {}
        device = {e["entity_id"]: e.get("device_id") for e in r[3]}
        car = device.get(self.car.get("anchor", ""))
        self.car_set = {eid for eid, dev in device.items() if dev == car} if car else set()
        self.entity_entry = {e["entity_id"]: (e.get("platform") or "", e.get("config_entry_id") or "") for e in r[3]}
        for e in r[3]:
            area_id = e.get("area_id") or dev_area.get(e.get("device_id"))
            if area_id in areas:
                self.entity_area[e["entity_id"]] = areas[area_id]
        voice_devices = {e.get("device_id") for e in r[3] if e["entity_id"].startswith("assist_satellite.")} - {None}
        self.voice_players = {e["entity_id"] for e in r[3] if e["entity_id"].startswith("media_player.") and e.get("device_id") in voice_devices}
        # Chi non ha una stanza in HA (per esempio le entità scritte a mano nei file, che non possono
        # averla) la prende dal nome: cover.garage_1 sta in Garage. Vince il nome di stanza più lungo.
        prefixes = sorted(((name.lower().replace(" ", "_"), name) for name in areas.values()), key=lambda x: -len(x[0]))
        for eid in self.states:
            if eid not in self.entity_area:
                obj = eid.split(".", 1)[1]
                room = next((name for pre, name in prefixes if obj == pre or obj.startswith(pre + "_")), None)
                if room:
                    self.entity_area[eid] = room

    async def _on_event(self, data: dict) -> None:
        entity_id, old, new = data["entity_id"], data.get("old_state"), data.get("new_state")
        if new is None:
            self.states.pop(entity_id, None)
        else:
            self.states[entity_id] = new
        for listener in self.listeners:
            try:
                await listener(entity_id, old, new)
            except Exception:  # noqa: BLE001
                log.exception("listener fallito")

    # ---------- Auto ----------

    def car_awake(self) -> bool:
        status = self.car.get("status")
        return not status or self.states.get(status, {}).get("state") == "on"

    def stale(self, entity_id: str) -> bool:
        """Vero per un'entità dell'auto mentre l'auto dorme: quel valore non dice com'è adesso."""
        if entity_id not in self.car_set or entity_id == self.car.get("status"):
            return False
        if not self.car_awake():
            return True
        # con il cavo inserito lo sportellino di ricarica è aperto per forza: non è una cosa lasciata aperta
        return entity_id == self.car.get("port") and self.states.get(self.car.get("cable", ""), {}).get("state") == "on"

    async def _wake_car(self, domain: str, service: str, data: dict) -> None:
        """Prima di un comando all'auto addormentata la sveglia (lo script vive in HA) e aspetta che sia in linea."""
        targets = data.get("entity_id") or []
        targets = {targets} if isinstance(targets, str) else set(targets)
        wake = self.car.get("wake", "")
        if not wake or domain == "script" or not (targets & self.car_set) or self.car_awake():
            return
        assert self._session
        log.info("l'auto dorme: la sveglio prima di %s.%s", domain, service)
        url = f"{self.url}/api/services/{wake.replace('.', '/', 1)}"
        async with self._session.post(url, json={}, headers=self._headers, timeout=aiohttp.ClientTimeout(total=180)) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"non riesco a svegliare l'auto (HA {resp.status}): comando non inviato")
        for _ in range(20):  # lo stato arriva dal WebSocket un attimo dopo
            if self.car_awake():
                log.info("auto sveglia")
                return
            await asyncio.sleep(0.5)
        raise RuntimeError("l'auto non si è svegliata dopo due minuti: comando non inviato. Riprova tra poco.")

    # ---------- Lettura ----------

    def describe(self, entity_id: str, full: bool = False) -> str:
        s = self.states.get(entity_id)
        if not s:
            return f"{entity_id}: sconosciuta"
        attrs = s.get("attributes", {})
        name = attrs.get("friendly_name", "")
        area = self.entity_area.get(entity_id, "")
        unit = attrs.get("unit_of_measurement", "")
        line = f"{entity_id} | {name} | {area or '-'} | {s['state']}{unit}"
        if entity_id in self.car_set and not self.car_awake() and entity_id != self.car.get("status"):
            line += " (l'auto dorme: valore vecchio, non affidabile; un comando la sveglia da solo)"
        if full:
            extra = {k: v for k, v in attrs.items() if k not in ("friendly_name", "icon", "entity_picture")}
            line += f" | {str(extra)[:700]}"
        return line

    def rooms(self) -> str:
        """Le stanze come si chiamano in Home Assistant, con gli altri nomi dati lì e quante luci hanno."""
        lights: dict[str, int] = {}
        for eid, room in self.entity_area.items():
            if eid.startswith("light.") and str(self.states.get(eid, {}).get("state", "")) not in DEAD:
                lights[room] = lights.get(room, 0) + 1
        names = sorted(set(self.area_aliases) | set(self.entity_area.values()))
        return "; ".join(n + (f" (anche: {', '.join(self.area_aliases[n])})" if self.area_aliases.get(n) else "") + f" [{lights.get(n, 0)} luci]" for n in names)

    def _area_words(self, room: str) -> str:
        return " ".join([room, *self.area_aliases.get(room, [])]).lower()

    def search(self, query: str = "", domain: str = "", area: str = "", state: str = "", limit: int = 60) -> list[str]:
        """Righe 'entity_id | nome | stanza | stato'. Le entità spente dalla rete (unavailable) restano
        fuori se non le si chiede con state; quelle con una stanza vengono prima."""
        tokens = query.lower().split()
        found = []
        for eid, s in self.states.items():
            if domain and not eid.startswith(domain + "."):
                continue
            value = str(s.get("state", ""))
            if state and value.lower() != state.lower():
                continue
            if not state and value in DEAD:
                continue
            ent_area = self.entity_area.get(eid, "")
            if area and area.lower() not in self._area_words(ent_area):
                continue
            hay = f"{eid} {s.get('attributes', {}).get('friendly_name', '')} {self._area_words(ent_area)}".lower()
            if all(t in hay for t in tokens):
                found.append(eid)
        found.sort(key=lambda e: (e not in self.entity_area, self.entity_area.get(e, ""), e))
        out = [self.describe(e) for e in found[:limit]]
        if len(found) > limit:
            out.append(f"[altre {len(found) - limit} entità non mostrate: restringi con domain, area o state]")
        return out

    def overview(self) -> str:
        """Com'è la casa adesso, stanza per stanza: solo ciò che è acceso, aperto o in funzione."""
        rooms: dict[str, dict[str, list[str]]] = {}
        home: list[str] = []
        temps: dict[str, list[float]] = {}

        def put(eid: str, kind: str, text: str) -> None:
            rooms.setdefault(self.entity_area.get(eid) or "Senza stanza", {}).setdefault(kind, []).append(text)

        for eid, s in self.states.items():
            dom, value, attrs = eid.split(".")[0], str(s.get("state", "")), s.get("attributes", {})
            if value in DEAD or "linus_dashboard" in eid or eid in self.ignore or self.stale(eid):  # i riepiloghi della dashboard ripetono le entità vere
                continue
            name = attrs.get("friendly_name") or eid
            if dom == "person":
                home.append(f"{name}: {'a casa' if value == 'home' else 'fuori' if value == 'not_home' else value}")
            elif dom == "weather":
                home.append(f"Meteo: {value}, {attrs.get('temperature', '?')}°")
            elif dom == "alarm_control_panel":
                home.append(f"Allarme {name}: {value}")
            elif dom == "light" and value == "on" and "entity_id" not in attrs:  # i gruppi ripetono le luci
                put(eid, "Luci accese", name)
            elif dom == "cover" and value in ("open", "opening", "closing"):
                pos = attrs.get("current_position")
                put(eid, "Aperte", f"{name}{f' {pos}%' if pos not in (None, 100) else ''}")
            elif dom == "binary_sensor" and value == "on" and attrs.get("device_class") in ("door", "window", "garage_door", "opening"):
                put(eid, "Aperte", name)
            elif dom == "lock" and value == "unlocked":
                put(eid, "Aperte", f"{name} (serratura)")
            elif dom == "climate":
                now, target = attrs.get("current_temperature"), attrs.get("temperature")
                if now is not None:
                    put(eid, "Clima", f"{name} {now}°" + (f" (imposta {target}°, {value})" if target is not None and value != "off" else f" ({value})"))
            elif dom == "media_player" and value in ("playing", "buffering"):
                put(eid, "In riproduzione", f"{name}: {attrs.get('media_title') or attrs.get('app_name') or 'audio'}")
            elif dom == "vacuum" and value not in ("docked", "idle"):
                put(eid, "In funzione", f"{name}: {value}")
            elif dom == "sensor" and attrs.get("device_class") == "temperature" and eid in self.entity_area and attrs.get("unit_of_measurement") == "°C":
                try:
                    v = float(value)
                except ValueError:
                    continue
                if 10 <= v <= 32:  # fuori da qui è la temperatura di un apparecchio, non della stanza
                    temps.setdefault(self.entity_area[eid], []).append(v)
        for room, values in temps.items():
            if "Clima" not in rooms.get(room, {}):
                values.sort()
                rooms.setdefault(room, {})["Temperatura"] = [f"{values[len(values) // 2]:.1f}° (sensore)"]
        lines = home[:]
        for room in sorted(rooms, key=lambda r: (r == "Senza stanza", r)):
            parts = [f"{kind}: {', '.join(items[:12])}{f' e altre {len(items) - 12}' if len(items) > 12 else ''}" for kind, items in rooms[room].items()]
            lines.append(f"{room} — " + "; ".join(parts))
        return "\n".join(lines) or "nessun dato dalla casa"

    # ---------- Azioni ----------

    async def service_response(self, domain: str, service: str, data: dict) -> dict:
        """Chiama un servizio che restituisce dati (es. calendar.get_events) e ne dà la risposta."""
        assert self._session
        async with self._session.post(
            f"{self.url}/api/services/{domain}/{service}?return_response", json=data, headers=self._headers
        ) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"HA {resp.status}: {(await resp.text())[:300]}")
            return (await resp.json()).get("service_response") or {}

    async def command(self, kind: str, **data: Any) -> Any:
        """Un comando sul WebSocket di Home Assistant, con la sua risposta (per esempio trace/list)."""
        if self._ws is None or self._ws.closed or not self.connected:
            raise RuntimeError("Home Assistant non è collegato")
        self._cmd_id += 1
        mid, fut = self._cmd_id, asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        try:
            await self._ws.send_json({"id": mid, "type": kind, **data})
            out = await asyncio.wait_for(fut, 15)
        finally:
            self._pending.pop(mid, None)
        if not out.get("success"):
            raise RuntimeError(str((out.get("error") or {}).get("message") or "comando rifiutato"))
        return out.get("result")

    async def automation_save(self, auto_id: str, config: dict | None) -> None:
        """Crea o aggiorna un'automazione di Home Assistant; con config None la cancella."""
        assert self._session
        url = f"{self.url}/api/config/automation/config/{auto_id}"
        call = self._session.delete(url, headers=self._headers) if config is None else self._session.post(url, json=config, headers=self._headers)
        async with call as resp:
            if resp.status >= 400:
                raise RuntimeError(f"HA {resp.status}: {(await resp.text())[:300]}")

    async def fetch(self, path: str) -> bytes:
        """Un file da Home Assistant: la foto di una telecamera, un'immagine."""
        assert self._session
        async with self._session.get(self.url + path, headers=self._headers) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"HA {resp.status}")
            return await resp.read()

    async def call_service(self, domain: str, service: str, data: dict, want_response: bool = False) -> Any:
        assert self._session
        await self._wake_car(domain, service, data)
        url = f"{self.url}/api/services/{domain}/{service}"
        if want_response:
            url += "?return_response"
        async with self._session.post(url, json=data, headers=self._headers) as resp:
            body = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"HA {resp.status}: {body[:300]}")
            return body[:4000] if want_response else "ok"
