"""Smoke test offline: finto Home Assistant + finto Claude. Esegui con: .venv/bin/python tests/smoke.py"""

import asyncio
import json
import os
import tempfile
from types import SimpleNamespace as NS

from aiohttp import web

os.environ.setdefault("ANTHROPIC_API_KEY", "test")
calls: list = []

STATES = [
    {"entity_id": "light.cucina", "state": "off", "attributes": {"friendly_name": "Luce Cucina"}},
    {"entity_id": "person.omar", "state": "home", "attributes": {"friendly_name": "Omar"}},
]


async def ws_handler(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    await ws.send_json({"type": "auth_required"})
    assert (await ws.receive_json())["access_token"] == "hatoken"
    await ws.send_json({"type": "auth_ok"})
    results = {
        "config/area_registry/list": [{"area_id": "kitchen", "name": "Cucina"}],
        "config/device_registry/list": [{"id": "d1", "area_id": "kitchen"}],
        "config/entity_registry/list": [{"entity_id": "light.cucina", "device_id": "d1", "area_id": None}],
        "get_states": STATES,
    }
    async for msg in ws:
        data = msg.json()
        if data["type"] in results:
            await ws.send_json({"id": data["id"], "type": "result", "success": True, "result": results[data["type"]]})
        else:
            await ws.send_json({"id": data["id"], "type": "result", "success": True, "result": None})
            new = {**STATES[0], "state": "on"}
            await ws.send_json({"id": data["id"], "type": "event", "event": {"data": {"entity_id": "light.cucina", "old_state": STATES[0], "new_state": new}}})
    return ws


async def service(request):
    calls.append((request.match_info["d"], request.match_info["s"], await request.json()))
    return web.json_response([])


class FakeStream:
    def __init__(self, msg, text):
        self.msg, self.text = msg, text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        async def gen():
            for ch in self.text:
                yield NS(type="content_block_delta", delta=NS(type="text_delta", text=ch))

        return gen()

    async def get_final_message(self):
        return self.msg


USAGE = NS(input_tokens=1, cache_read_input_tokens=0, output_tokens=1)


class FakeMessages:
    def __init__(self):
        self.requests = []

    def stream(self, **kw):
        self.requests.append(kw)
        if "format" in kw["output_config"]:
            data = {"summary": "Riassunto di prova.", "profile": ["A Omar piace la luce soffusa in cucina"], "facts": []}
            return FakeStream(NS(stop_reason="end_turn", content=[NS(type="text", text=json.dumps(data))], usage=USAGE), "")
        last = kw["messages"][-1]["content"]
        if isinstance(last, str):  # turno utente -> chiama uno strumento
            block = NS(type="tool_use", id="tu1", name="home_call", input={"domain": "light", "service": "turn_on", "entity_id": ["light.cucina"]})
            return FakeStream(NS(stop_reason="tool_use", content=[block], usage=USAGE), "")
        return FakeStream(NS(stop_reason="end_turn", content=[NS(type="text", text="Fatto, vuoi altro?")], usage=USAGE), "Fatto, vuoi altro?")


async def main():
    app = web.Application()
    app.add_routes([web.get("/api/websocket", ws_handler), web.post("/api/services/{d}/{s}", service)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 18123).start()

    os.environ.update(
        JARVIS_HA_URL="http://127.0.0.1:18123", JARVIS_HA_TOKEN="hatoken", JARVIS_API_TOKEN="apitoken",
        JARVIS_DATA_DIR=tempfile.mkdtemp(), JARVIS_SESSION_GAP_MINUTES="0",
        JARVIS_EMBED_CACHE_DIR=os.path.expanduser("~/.cache/jarvis-models"),
    )
    from httpx import ASGITransport, AsyncClient

    from jarvis import server

    async with server.lifespan(server.app):
        fake = FakeMessages()
        server.state["brain"].client = NS(beta=NS(messages=fake))
        ha, mem = server.state["ha"], server.state["memory"]
        for _ in range(600):
            if mem.ready and ha.connected:
                break
            await asyncio.sleep(0.5)
        ha, mem = server.state["ha"], server.state["memory"]
        assert ha.connected and ha.states["light.cucina"]["state"] == "on", "specchio stati"
        assert ha.entity_area["light.cucina"] == "Cucina", "aree"
        assert mem.events_since(0)[0][1:] == ("light.cucina", "off", "on"), "log eventi"

        async with AsyncClient(transport=ASGITransport(app=server.app), base_url="http://t") as c:
            assert (await c.post("/v1/converse", json={"text": "ciao"})).status_code == 401
            h = {"Authorization": "Bearer apitoken"}
            r = await c.post("/v1/converse", json={"text": "accendi la luce della cucina, che la sera la preferisco soffusa mentre cucino", "room": "Cucina"}, headers=h)
            assert "Fatto" in r.text.replace('"}\n\nevent: delta\ndata: {"text": "', ""), r.text
            assert '"continue_conversation": true' in r.text
            assert calls == [("light", "turn_on", {"entity_id": ["light.cucina"]})], calls
            first = fake.requests[0]
            assert "Stanza: Cucina" in first["messages"][0]["content"] and first["fallbacks"] == "default"
            # tool bloccato
            out, err = await server.state["brain"].tools.run("home_call", {"domain": "lock", "service": "unlock"})
            assert "bloccato" in out
            out, err = await server.state["brain"].tools.run("home_call", {"domain": 1})
            assert err and "INVALID_JSON" in out
            # secondo turno: gap=0 -> nuova sessione, la precedente viene archiviata in memoria
            await c.post("/v1/converse", json={"text": "e adesso?"}, headers=h)
            await asyncio.sleep(2)
            kinds = {m["kind"] for m in mem.list()}
            assert {"episode", "profile"} <= kinds, kinds
            r = await c.get("/health")
            assert r.json()["ha_connected"]
    await runner.cleanup()
    print("SMOKE OK")


asyncio.run(main())
