"""L'auto che dorme: un comando la sveglia prima, e i suoi valori vecchi non contano come cose aperte.
Offline, con un finto Home Assistant. Esegui con: .venv/bin/python tests/car_wake.py"""

import asyncio

from aiohttp import web

from jarvis import net
from jarvis.ha import HomeAssistant

CAR = {"anchor": "climate.auto", "status": "binary_sensor.auto_status", "wake": "script.sveglia", "port": "cover.auto_port", "cable": "binary_sensor.auto_cable"}
calls: list = []


async def main() -> None:
    ha = HomeAssistant("http://127.0.0.1:8971", "t")
    ha.car = CAR
    wakes = True

    async def service(request):
        calls.append(f"{request.match_info['d']}.{request.match_info['s']}")
        if request.match_info["d"] == "script" and wakes:
            ha.states["binary_sensor.auto_status"]["state"] = "on"
        return web.json_response([])

    app = web.Application()
    app.router.add_post("/api/services/{d}/{s}", service)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 8971).start()
    ha._session = net.session(30)

    def st(eid, state, **attrs):
        return {"entity_id": eid, "state": state, "attributes": {"friendly_name": eid, **attrs}}

    states = [st("climate.auto", "off"), st("binary_sensor.auto_status", "off"), st("cover.auto_port", "open"), st("binary_sensor.auto_cable", "off"),
              st("binary_sensor.auto_window", "on", device_class="window"), st("light.cucina", "off")]
    reg = [{"entity_id": s["entity_id"], "device_id": "luce" if s["entity_id"] == "light.cucina" else "auto"} for s in states]
    ha._load({1: [], 2: [], 3: reg, 4: states})
    assert ha.car_set == {s["entity_id"] for s in states} - {"light.cucina"}, ha.car_set

    # dorme: finestrino e sportellino "aperti" sono valori vecchi
    assert ha.stale("binary_sensor.auto_window") and ha.stale("cover.auto_port") and not ha.stale("light.cucina")
    assert "auto_window" not in ha.overview() and "auto_port" not in ha.overview(), ha.overview()
    assert "l'auto dorme" in ha.describe("climate.auto")

    await ha.call_service("light", "turn_on", {"entity_id": ["light.cucina"]})  # la casa non sveglia l'auto
    assert calls == ["light.turn_on"], calls
    await ha.call_service("climate", "turn_on", {"entity_id": ["climate.auto"]})  # l'auto: prima la sveglia
    assert calls[1:] == ["script.sveglia", "climate.turn_on"], calls
    await ha.call_service("climate", "turn_off", {"entity_id": "climate.auto"})  # già sveglia: niente sveglia
    assert calls[3:] == ["climate.turn_off"], calls

    # sveglia: il finestrino aperto conta; lo sportellino solo se il cavo non è inserito
    assert not ha.stale("binary_sensor.auto_window") and not ha.stale("cover.auto_port")
    ha.states["binary_sensor.auto_cable"]["state"] = "on"
    assert ha.stale("cover.auto_port")

    # non si sveglia: il comando non parte e l'errore lo dice
    ha.states["binary_sensor.auto_status"]["state"] = "off"
    wakes = False
    n = len(calls)
    try:
        await ha.call_service("climate", "turn_on", {"entity_id": ["climate.auto"]})
        raise AssertionError("doveva fallire")
    except RuntimeError as err:
        assert "non si è svegliata" in str(err)
    assert calls[n:] == ["script.sveglia"], calls[n:]

    await ha._session.close()
    await runner.cleanup()
    print("OK car_wake")


asyncio.run(main())
