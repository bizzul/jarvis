"""Quanto ci vuole da casa a un indirizzo, col traffico di adesso.

Il tempo lo dà Waze tramite Home Assistant, che però vuole coordinate: l'indirizzo scritto nel
calendario viene prima cercato su OpenStreetMap (Nominatim) e il risultato tenuto in memoria.
"""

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
        if (known := self.memory.get(key)) :
            return None if known == "-" else known
        if time.time() - self._last_lookup < 1.5:  # il servizio chiede al massimo una ricerca al secondo
            return None
        self._last_lookup = time.time()
        params = {"q": place, "format": "json", "limit": "1", "accept-language": "it"}
        if (home := self.home()) :  # preferisce i risultati entro ~150 km da casa
            lat, lon = home
            params["viewbox"] = f"{lon - 2},{lat + 1.4},{lon + 2},{lat - 1.4}"
        try:
            async with net.session(15) as sess, sess.get(NOMINATIM, params=params, headers={"User-Agent": "jarvis-home/0.1"}) as resp:
                found = await resp.json() if resp.status == 200 else None
        except Exception as err:  # noqa: BLE001
            log.warning("ricerca dell'indirizzo non riuscita: %s", err)
            return None
        if found is None:
            return None
        coords = f"{float(found[0]['lat']):.5f}, {float(found[0]['lon']):.5f}" if found else "-"
        self.memory.set(key, coords)
        return None if coords == "-" else coords

    async def route(self, place: str) -> dict | None:
        """{'minutes', 'km', 'via'} da casa a `place`, oppure None."""
        coords = await self.locate(place)
        if not coords:
            return None
        cached = self._cache.get(coords)
        if cached and time.time() - cached[0] < 240:
            return cached[1]
        try:
            data = await self.ha.service_response(
                "waze_travel_time", "get_travel_times", {"origin": "zone.home", "destination": coords, "region": "eu", "realtime": True}
            )
        except Exception as err:  # noqa: BLE001
            log.warning("tempo di viaggio non disponibile: %s", err)
            return None
        routes = data.get("routes") or []
        if not routes:
            return None
        best = min(routes, key=lambda r: r["duration"])
        out = {"minutes": round(best["duration"]), "km": round(best["distance"], 1), "via": str(best.get("name", ""))}
        self._cache[coords] = (time.time(), out)
        return out
