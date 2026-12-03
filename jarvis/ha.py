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
EVENTS = ("jarvis_said",)


class HomeAssistant:
    def __init__(self, url: str, token: str) -> None:
        self.url = url.rstrip("/")
        self.token = token
        self.states: dict[str, dict] = {}
        self.entity_area: dict[str, str] = {}
        self.listeners: list[Listener] = []
        self.event_listeners: list[EventListener] = []
        self.connected = False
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

            results: dict[int, Any] = {}
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    break
                data = msg.json()
                if data.get("type") == "result" and data.get("id") in cmds:
                    results[data["id"]] = data.get("result") or []
                    if len(results) == len(cmds):
                        self._load(results)
                        self.connected = True
                        log.info("HA connesso: %d entità", len(self.states))
                elif data.get("type") == "event":
                    event = data["event"]
                    if event.get("event_type", "state_changed") == "state_changed":
                        await self._on_event(event["data"])
                    else:
                        for listener in self.event_listeners:
                            try:
                                await listener(event["event_type"], event.get("data") or {})
                            except Exception:  # noqa: BLE001
                                log.exception("listener di evento fallito")

    def _load(self, r: dict[int, Any]) -> None:
        areas = {a["area_id"]: a["name"] for a in r[1]}
        dev_area = {d["id"]: d.get("area_id") for d in r[2]}
        self.entity_area = {}
        for e in r[3]:
            area_id = e.get("area_id") or dev_area.get(e.get("device_id"))
            if area_id in areas:
                self.entity_area[e["entity_id"]] = areas[area_id]
        self.states = {s["entity_id"]: s for s in r[4]}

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
        if full:
            extra = {k: v for k, v in attrs.items() if k not in ("friendly_name", "icon", "entity_picture")}
            line += f" | {str(extra)[:700]}"
        return line

    def search(self, query: str = "", domain: str = "", area: str = "", limit: int = 30) -> list[str]:
        tokens = query.lower().split()
        out = []
        for eid, s in self.states.items():
            if domain and not eid.startswith(domain + "."):
                continue
            ent_area = self.entity_area.get(eid, "")
            if area and area.lower() not in ent_area.lower():
                continue
            hay = f"{eid} {s.get('attributes', {}).get('friendly_name', '')} {ent_area}".lower()
            if all(t in hay for t in tokens):
                out.append(self.describe(eid))
                if len(out) >= limit:
                    break
        return out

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

    async def call_service(self, domain: str, service: str, data: dict, want_response: bool = False) -> Any:
        assert self._session
        url = f"{self.url}/api/services/{domain}/{service}"
        if want_response:
            url += "?return_response"
        async with self._session.post(url, json=data, headers=self._headers) as resp:
            body = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"HA {resp.status}: {body[:300]}")
            return body[:4000] if want_response else "ok"
