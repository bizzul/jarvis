"""Quanto ci vuole da casa a un indirizzo, col traffico di adesso.

Il tempo lo dà Waze tramite Home Assistant, che però vuole coordinate: l'indirizzo scritto nel
calendario viene prima cercato su OpenStreetMap (Nominatim) e il risultato tenuto in memoria.
"""

import asyncio
import json
import logging
import re
import time

from . import net
from .ha import HomeAssistant
from .memory import Memory

log = logging.getLogger("jarvis.travel")

NOMINATIM = "https://nominatim.openstreetmap.org/search"
ONLINE = re.compile(r"https?://|teams\.|zoom\.|meet\.google|webex|skype|^online$|^remoto$|videochiamata", re.IGNORECASE)


class Travel:
    def __init__(self, ha: HomeAssistant, memory: Memory) -> None:
        self.ha, self.memory = ha, memory
        self._last_lookup = 0.0
        self._missing: dict[str, float] = {}  # indirizzi non trovati: si riprova dopo un'ora
        self._cache: dict[str, tuple[float, dict]] = {}  # coordinate -> (quando, percorso)

    def home(self) -> tuple[float, float] | None:
        a = self.ha.states.get("zone.home", {}).get("attributes", {})
        return (a["latitude"], a["longitude"]) if "latitude" in a else None

    async def locate(self, place: str) -> str | None:
        """'lat, lon' di un indirizzo; None se è una riunione online o non si trova."""
        place = " ".join(place.split())
        if not place or ONLINE.search(place):
            return None
        if re.fullmatch(r"-?\d+\.\d+,\s*-?\d+\.\d+", place):
            return place
        key = f"geo:{place.lower()}"
        if (known := self.memory.get(key)) and known != "-":
            return known
        if time.time() - self._missing.get(key, 0) < 3600:
            return None
        # L'indirizzo intero, poi versioni più corte: i calendari scrivono spesso "Nome, via, CAP città, paese".
        parts = [x.strip() for x in place.split(",") if x.strip()]
        tries = [place]
        if len(parts) > 2:
            tries += [", ".join(parts[1:]), f"{parts[0]}, {parts[-1]}"]
        if len(parts) > 1:
            tries += [parts[0]]
        params = {"format": "json", "limit": "1", "accept-language": "it"}
        if (home := self.home()) :  # preferisce i risultati entro ~150 km da casa
            lat, lon = home
            params["viewbox"] = f"{lon - 2},{lat + 1.4},{lon + 2},{lat - 1.4}"
        try:
            async with net.session(30) as sess:
                for q in dict.fromkeys(tries):
                    await asyncio.sleep(max(0.0, self._last_lookup + 1.1 - time.time()))  # al massimo una ricerca al secondo
                    self._last_lookup = time.time()
                    async with sess.get(NOMINATIM, params={**params, "q": q}, headers={"User-Agent": "jarvis-home/0.1"}) as resp:
                        found = await resp.json() if resp.status == 200 else []
                    if found:
                        coords = f"{float(found[0]['lat']):.5f}, {float(found[0]['lon']):.5f}"
                        self.memory.set(key, coords)
                        return coords
        except Exception as err:  # noqa: BLE001
            log.warning("ricerca dell'indirizzo non riuscita: %s", err)
            return None
        self._missing[key] = time.time()
        log.info("indirizzo non trovato (%d tentativi)", len(tries))
        return None

    async def nearby(self, name: str, limit: int = 8) -> list[dict]:
        """Le sedi di un negozio (o un indirizzo) nei dintorni di casa: [{'name', 'lat', 'lon'}]."""
        name = " ".join(name.split())
        key = f"near2:{name.lower()}"
        if (known := self.memory.get(key)):
            return json.loads(known)
        home, out = self.home(), []
        if name and home:
            lat, lon = home
            params = {"format": "json", "limit": "30", "accept-language": "it", "q": name, "bounded": "1",
                      "viewbox": f"{lon - 0.7},{lat + 0.5},{lon + 0.7},{lat - 0.5}"}  # circa 50 km attorno a casa
            try:
                async with net.session(30) as sess:
                    await asyncio.sleep(max(0.0, self._last_lookup + 1.1 - time.time()))
                    self._last_lookup = time.time()
                    async with sess.get(NOMINATIM, params=params, headers={"User-Agent": "jarvis-home/0.1"}) as resp:
                        found = await resp.json() if resp.status == 200 else []
                found.sort(key=lambda f: (float(f["lat"]) - lat) ** 2 + ((float(f["lon"]) - lon) * 0.7) ** 2)  # le più vicine a casa
                out = [{"name": ", ".join(str(f.get("display_name", name)).split(", ")[:3]), "lat": round(float(f["lat"]), 5), "lon": round(float(f["lon"]), 5)} for f in found[:limit]]
            except Exception as err:  # noqa: BLE001
                log.warning("ricerca dei negozi non riuscita: %s", err)
                return []
        if not out and (one := await self.locate(name)):  # non è una catena: forse un indirizzo preciso
            la, lo = (float(x) for x in one.split(","))
            out = [{"name": name, "lat": la, "lon": lo}]
        if out:
            self.memory.set(key, json.dumps(out))
        return out

    async def route(self, place: str, origin: str = "") -> dict | None:
        """{'minutes', 'km', 'via'} fino a `place`, oppure None. Da casa, o da `origin` ('lat, lon') quando lui è fuori."""
        coords = await self.locate(place)
        if not coords:
            return None
        key = f"{origin}>{coords}"
        cached = self._cache.get(key)
        if cached and time.time() - cached[0] < 240:
            return cached[1]
        try:
            data = await self.ha.service_response(
                "waze_travel_time", "get_travel_times", {"origin": origin or "zone.home", "destination": coords, "region": "eu", "realtime": True}
            )
        except Exception as err:  # noqa: BLE001
            log.warning("tempo di viaggio non disponibile: %s", err)
            return None
        routes = data.get("routes") or []
        if not routes:
            return None
        best = min(routes, key=lambda r: r["duration"])
        out = {"minutes": round(best["duration"]), "km": round(best["distance"], 1), "via": str(best.get("name", ""))}
        self._cache[key] = (time.time(), out)
        return out
