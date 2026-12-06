"""Da comprare: una lista divisa per tipo di negozio, con il nome giusto e la foto di ogni cosa.

Jarvis cerca in rete il nome preciso e una foto, poi mette l'articolo nella categoria giusta. Quando il telefono
passa vicino a un negozio di quella categoria arriva una notifica che apre la lista con le foto: si guarda lo
scaffale e si spunta. La posizione resta in casa: le sedi dei negozi sono cercate una volta attorno a casa
(come per i promemoria) e il confronto si fa qui.
"""

import asyncio
import ipaddress
import json
import logging
import re
import socket
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlparse

from yarl import URL

from . import net
from .reminders import meters

log = logging.getLogger("jarvis.shopping")

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (id INTEGER PRIMARY KEY, name TEXT NOT NULL, note TEXT NOT NULL DEFAULT '', qty TEXT NOT NULL DEFAULT '',
  category TEXT NOT NULL, link TEXT NOT NULL DEFAULT '', image TEXT NOT NULL DEFAULT '', created REAL NOT NULL, done REAL NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS near (category TEXT PRIMARY KEY, places TEXT NOT NULL DEFAULT '[]', read REAL NOT NULL DEFAULT 0, told REAL NOT NULL DEFAULT 0);
"""
# categoria -> (nome, negozi e catene dove si compra: le sedi vicino a casa si cercano da sole)
CATEGORIES: dict[str, tuple[str, list[str]]] = {
    "fai_da_te": ("Fai da te", ["OBI", "Jumbo", "Hornbach", "Bauhaus", "Coop Bau+Hobby", "Do it + Garden"]),
    "supermercato": ("Supermercato", ["Migros", "Coop", "Denner", "Lidl", "Aldi"]),
    "elettronica": ("Elettronica", ["MediaMarkt", "Interdiscount", "Fust", "Digitec"]),
    "casa": ("Casa e arredo", ["IKEA", "Conforama", "JYSK", "Pfister"]),
    "giardino": ("Giardino", ["Landi", "Do it + Garden", "OBI", "Jumbo"]),
    "farmacia": ("Farmacia", ["Farmacia", "Amavita", "Coop Vitality"]),
    "animali": ("Animali", ["Fressnapf", "Qualipet"]),
    "altro": ("Altro", []),
}
NEAR_METERS = 300  # entro questa distanza da un negozio parte la notifica
AGAIN_HOURS = 6  # la stessa categoria non avvisa di nuovo prima di così
PLACES_DAYS = 30  # ogni quanto si rileggono le sedi
IMAGE_MAX = 3_000_000
UA = "Mozilla/5.0 (compatible; jarvis-home/0.1)"  # si presenta per quello che è: un programma di casa, non un browser


def _public(url: str) -> bool:
    """Solo indirizzi https di internet: mai la rete di casa (l'indirizzo arriva da una ricerca, non è fidato)."""
    u = urlparse(url)
    if u.scheme != "https" or not u.hostname:
        return False
    try:
        return all(ipaddress.ip_address(i[4][0]).is_global for i in socket.getaddrinfo(u.hostname, 443, proto=socket.IPPROTO_TCP))
    except (OSError, ValueError):
        return False


async def _get(sess, url: str):
    """GET che segue al massimo tre rinvii, controllando a ogni salto che l'indirizzo resti su internet."""
    for _ in range(4):
        if not await asyncio.to_thread(_public, url):
            return None
        resp = await sess.get(URL(url, encoded=True), headers={"User-Agent": UA}, allow_redirects=False)  # l'indirizzo così com'è: riscritto (%2C → ,) certi siti rinviano all'infinito
        if resp.status in (301, 302, 303, 307, 308) and resp.headers.get("Location"):
            url = str(URL(url, encoded=True).join(URL(resp.headers["Location"], encoded=True)))
            resp.release()
            continue
        return resp
    return None


async def _body(resp, limit: int) -> bytes:
    """Il contenuto fino a `limit` byte (uno in più se è più lungo): `read(n)` da solo si ferma al primo pezzo arrivato."""
    data = b""
    async for chunk in resp.content.iter_chunked(65536):
        data += chunk
        if len(data) > limit:
            break
    return data[:limit + 1]


class Shopping:
    def __init__(self, routines, tools, skills) -> None:
        self.r, self.tools, self.skills = routines, tools, skills
        self.s, self.ha = routines.s, routines.ha
        self.dir = Path(self.s.data_dir) / "shopping"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(Path(self.s.data_dir) / "shopping.db", check_same_thread=False)
        self._db.executescript(SCHEMA)
        have = [c[1] for c in self._db.execute("PRAGMA table_info(items)")]
        if "remote" not in have:
            self._db.execute("ALTER TABLE items ADD COLUMN remote TEXT NOT NULL DEFAULT ''")  # foto che il negozio non lascia scaricare: la carica la pagina
        if "approx" not in have:
            self._db.execute("ALTER TABLE items ADD COLUMN approx INTEGER NOT NULL DEFAULT 0")  # foto indicativa: un prodotto simile, non proprio quello
        self._lock = threading.Lock()
        self.ha.listeners.append(self._on_state)
        self._status()

    def _q(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
            self._db.commit()
            return rows

    def _status(self) -> None:
        n = self._q("SELECT COUNT(*) FROM items WHERE done=0")[0][0]
        self.skills.status["shopping"] = f"{n} {'cosa' if n == 1 else 'cose'} in lista" if n else "lista vuota"

    # ---------- Foto ----------

    async def _picture(self, item_id: int, image_url: str, link: str) -> bool:
        """Salva in casa la foto del prodotto: quella indicata, altrimenti quella che la pagina del prodotto dichiara."""
        try:
            async with net.session(20) as sess:
                if not image_url and link and (resp := await _get(sess, link)) is not None:
                    page = (await _body(resp, 600_000)).decode("utf-8", "replace") if resp.status == 200 else ""
                    resp.release()
                    m = re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', page) or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image', page)
                    image_url = m[1].replace("&amp;", "&") if m else ""
                if not image_url or (resp := await _get(sess, image_url)) is None:
                    return False
                kind = resp.headers.get("Content-Type", "").split(";")[0]
                if resp.status != 200 or kind not in ("image/jpeg", "image/png", "image/webp", "image/avif"):
                    resp.release()
                    return False
                data = await _body(resp, IMAGE_MAX)
                resp.release()
            if not data or len(data) > IMAGE_MAX:
                return False
            (self.dir / str(item_id)).write_bytes(data)
            self._q("UPDATE items SET image=? WHERE id=?", (kind, item_id))
            return True
        except Exception as err:  # noqa: BLE001 - senza foto l'articolo resta in lista lo stesso
            log.info("da comprare: foto non presa per %d: %r", item_id, err)
            return False

    def picture(self, item_id: int) -> tuple[bytes, str] | None:
        row = self._q("SELECT image FROM items WHERE id=?", (item_id,))
        path = self.dir / str(item_id)
        return (path.read_bytes(), row[0][0]) if row and row[0][0] and path.exists() else None

    # ---------- Strumenti ----------

    async def _similar(self, item_id: int, words: str) -> bool:
        """Foto indicativa: la prima immagine che una ricerca con queste parole dà su un sito che si lascia leggere."""
        words = " ".join(re.findall(r"[\w,.]+", words))[:80]
        for site in self.s.shopping_photo_search if words else []:
            if await self._picture(item_id, "", site.replace("{q}", quote(words))):
                self._q("UPDATE items SET approx=1 WHERE id=?", (item_id,))
                return True
        return False

    async def add(self, name: str, category: str, note: str = "", quantity: str = "", image_url: str = "", link: str = "", search: str = "") -> str:
        name = " ".join(str(name).split())[:140]
        if not name:
            return "manca il nome dell'articolo"
        if category not in CATEGORIES:
            return "categoria sconosciuta: scegli tra " + ", ".join(CATEGORIES)
        link = link.strip() if link.strip().startswith("https://") else ""
        with self._lock:
            cur = self._db.execute("INSERT INTO items(name, note, qty, category, link, created) VALUES (?,?,?,?,?,?)",
                                   (name, " ".join(str(note).split())[:200], str(quantity).strip()[:40], category, link[:500], time.time()))
            self._db.commit()
        photo = await self._picture(cur.lastrowid, image_url.strip(), link)
        if not photo and image_url.strip().startswith("https://"):  # il negozio non la dà a un programma: forse la mostra il telefono, dal sito
            self._q("UPDATE items SET remote=? WHERE id=?", (image_url.strip()[:600], cur.lastrowid))
        similar = not photo and await self._similar(cur.lastrowid, search or name)
        self._status()
        shops = CATEGORIES[category][1]
        return (f"messo in lista ({CATEGORIES[category][0]}), numero {cur.lastrowid}: {name}" + (", con la foto" if photo else ", con una foto indicativa (un prodotto simile, non proprio quello: diglielo in due parole)" if similar
                   else ", senza foto: non sono riuscito a prenderla, diglielo")
                + (f". Lo avviso quando passa vicino a: {', '.join(shops)}." if shops else ". Per questa categoria non c'è un avviso vicino ai negozi."))

    async def photo(self, item_id: int, image_url: str = "", link: str = "") -> str:
        if not self._q("SELECT 1 FROM items WHERE id=? AND done=0", (item_id,)):
            return "non trovo questo articolo in lista"
        if await self._picture(item_id, image_url.strip(), link.strip() if link.strip().startswith("https://") else ""):
            self._q("UPDATE items SET approx=0 WHERE id=?", (item_id,))
            return "foto salvata"
        return "nemmeno da qui la foto si lascia scaricare: l'articolo resta in lista senza foto"

    def listing(self) -> str:
        rows = self._q("SELECT id, name, qty, note, category FROM items WHERE done=0 ORDER BY category, id")
        if not rows:
            return "la lista delle cose da comprare è vuota"
        out, last = [], ""
        for iid, name, qty, note, cat in rows:
            if cat != last:
                out.append(f"{CATEGORIES.get(cat, (cat,))[0]}:")
                last = cat
            out.append(f"  {iid}. {name}" + (f" ({qty})" if qty else "") + (f" - {note}" if note else ""))
        return "\n".join(out)

    def done(self, item_id: int, remove: bool = False) -> str:
        rows = self._q("SELECT name FROM items WHERE id=? AND done=0", (item_id,))
        if not rows:
            return "non trovo questo articolo in lista"
        self._q("UPDATE items SET done=? WHERE id=?", (time.time(), item_id))
        (self.dir / str(item_id)).unlink(missing_ok=True)
        self._status()
        return f"{'tolto dalla lista' if remove else 'segnato come comprato'}: {rows[0][0]}"

    def page(self) -> dict:
        rows = self._q("SELECT id, name, qty, note, category, link, image, created, remote, approx FROM items WHERE done=0 ORDER BY id")
        groups = []
        for key, (label, shops) in CATEGORIES.items():
            items = [{"id": r[0], "name": r[1], "qty": r[2], "note": r[3], "link": r[5], "image": f"/v1/shopping/{r[0]}/image" if r[6] else "", "remote": r[8], "approx": bool(r[9]), "created": r[7]} for r in rows if r[4] == key]
            if items:
                groups.append({"key": key, "name": label, "shops": shops, "items": items})
        return {"groups": groups, "on": self.skills.on("shopping")}

    # ---------- Vicino a un negozio ----------

    async def _places(self, category: str) -> list[dict]:
        """Le sedi dei negozi di una categoria attorno a casa, rilette ogni tanto."""
        row = self._q("SELECT places, read FROM near WHERE category=?", (category,))
        if row and time.time() - row[0][1] < PLACES_DAYS * 86400:
            return json.loads(row[0][0])
        found: list[dict] = []
        for shop in CATEGORIES[category][1]:
            found += [{**p, "shop": shop} for p in await self.tools.travel.nearby(shop)]
        if found or not row:
            self._q("INSERT INTO near(category, places, read) VALUES (?,?,?) ON CONFLICT(category) DO UPDATE SET places=excluded.places, read=excluded.read",
                    (category, json.dumps(found), time.time() if found else 0))
        return found or (json.loads(row[0][0]) if row else [])

    async def _on_state(self, entity_id: str, old: dict | None, new: dict | None) -> None:
        if entity_id != self.s.person_entity or not new or new.get("state") in ("home", "unavailable", "unknown"):
            return
        a = new.get("attributes", {})
        if "latitude" in a and "longitude" in a and self.skills.on("shopping"):
            await self.r._guard(self.near((float(a["latitude"]), float(a["longitude"]))))  # noqa: SLF001

    async def near(self, here: tuple[float, float]) -> None:
        open_cats = [r[0] for r in self._q("SELECT DISTINCT category FROM items WHERE done=0")]
        for cat in open_cats:
            if not CATEGORIES.get(cat, ("", []))[1]:
                continue
            told = self._q("SELECT told FROM near WHERE category=?", (cat,))
            if told and time.time() - told[0][0] < AGAIN_HOURS * 3600:
                continue
            spot = min(await self._places(cat), key=lambda p: meters(here, (p["lat"], p["lon"])), default=None)
            if not spot or meters(here, (spot["lat"], spot["lon"])) > NEAR_METERS:
                continue
            names = [r[0] for r in self._q("SELECT name FROM items WHERE done=0 AND category=? ORDER BY id", (cat,))]
            self._q("UPDATE near SET told=? WHERE category=?", (time.time(), cat))
            log.info("da comprare: vicino a %s, %d cose (%s)", spot["shop"], len(names), cat)
            if not self.s.notify_service:
                continue
            url = f"{self.s.public_url.rstrip('/')}/shopping#{cat}" if self.s.public_url else ""
            more = f" e altre {len(names) - 4}" if len(names) > 4 else ""
            try:
                await self.ha.call_service("notify", self.s.notify_service, {
                    "title": f"Jarvis: sei vicino a {spot['shop']}",
                    "message": f"{CATEGORIES[cat][0]}, {len(names)} {'cosa' if len(names) == 1 else 'cose'} da comprare: " + ", ".join(names[:4]) + more + ". Tocca per vedere le foto.",
                    "data": {"tag": f"jarvis-shop-{cat}", **({"url": url, "clickAction": url} if url else {})}})
            except Exception as err:  # noqa: BLE001
                log.warning("da comprare: notifica non inviata: %s", err)
