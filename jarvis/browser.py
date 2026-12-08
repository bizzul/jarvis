"""Il browser di Jarvis: un Chromium vero sul server, con un profilo che resta.

Serve a tre cose: stampare i PDF, agire sui siti dentro un compito, e far entrare lui nei siti da una
pagina di Jarvis (gli accessi restano salvati nel profilo). Le password e i numeri di carta li scrive
solo lui dalla pagina: Jarvis non li vede e qui rifiuta di scriverli. Un clic che compra, paga, invia o
cancella passa solo dopo il suo sì."""

import asyncio
import ipaddress
import json
import logging
import re
import socket
import time
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger("jarvis.browser")

IDLE = 300  # secondi senza uso prima di chiudere Chromium: sul server la memoria è poca
MOST = 9000  # caratteri di pagina che tornano al modello a ogni sguardo
# Parole che su un bottone vogliono dire «da qui non si torna indietro»: comprare, pagare, inviare, prenotare, cancellare.
RISKY = re.compile(
    r"\b(compra|acquist|paga|ordina|ordine|conferm|invia|spedisci|prenot|iscriv|abbon|disdic|elimin|cancell|rimuov|"
    r"buy|purchase|pay|order|checkout|confirm|send|submit|book|reserve|subscribe|sign ?up|delete|remove|cancel|"
    r"kauf|bestell|bezahl|zahlung|senden|absenden|buchen|reservier|abonnier|l[öo]schen|k[üu]ndig|"
    r"achet|commander|payer|envoyer|r[ée]server|supprimer)", re.I)
SECRET = "password|cc-number|cc-csc|cc-exp|current-password|new-password|one-time-code"


class Refused(Exception):
    """Una cosa che il browser non fa: il testo torna al modello così com'è."""


def _public(host: str) -> bool:
    """Solo indirizzi di internet: mai la casa, il server stesso o la rete interna."""
    try:
        found = {i[4][0] for i in socket.getaddrinfo(host, None)}
    except OSError:
        return False
    return bool(found) and all(ipaddress.ip_address(a.split("%")[0]).is_global for a in found)


def _site(host: str) -> str:
    """Il nome del sito senza i sottodomini: accounts.google.com -> google.com, www.bbc.co.uk -> bbc.co.uk."""
    parts = host.lower().lstrip(".").split(".")
    if len(parts) < 3 or parts[-1].isdigit():
        return ".".join(parts)
    return ".".join(parts[-3:] if len(parts[-1]) == 2 and len(parts[-2]) <= 3 else parts[-2:])


class Browser:
    def __init__(self, settings) -> None:
        self.s = settings
        self.dir = Path(settings.data_dir) / "browser"
        self._pw = self._ctx = self._page = None
        self._start = asyncio.Lock()
        self._hosts: dict[str, bool] = {}
        self.used = 0.0
        self.turn = asyncio.Lock()  # un gesto alla volta: il modello può chiederne più d'uno insieme
        self.busy = False  # un compito lo sta usando: non si chiude da solo
        self.ok_until = 0.0  # fino a quando vale il suo sì per un clic che non torna indietro
        self.blocked = {h.strip().lower() for h in settings.browser_blocked.split(",") if h.strip()}

    # ---------- Avvio e chiusura ----------

    async def _context(self):
        async with self._start:
            self.used = time.time()
            if self._ctx is not None:
                return self._ctx
            from playwright.async_api import async_playwright
            self.dir.mkdir(parents=True, exist_ok=True)
            agent_file = self.dir / "agent.txt"
            self._pw = await async_playwright().start()
            for _ in range(2):
                agent = agent_file.read_text().strip() if agent_file.exists() else None
                ctx = await self._pw.chromium.launch_persistent_context(
                    str(self.dir / "profile"), channel="chromium", headless=True, viewport={"width": 1280, "height": 800},
                    locale=self.s.browser_locale, timezone_id=self.s.timezone, **({"user_agent": agent} if agent else {}))
                if agent:
                    break
                # Si presenta per quello che è: il nome del browser, più il suo.
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                agent_file.write_text(await page.evaluate("navigator.userAgent") + " jarvis-home/0.1")
                await ctx.close()
            await ctx.route("**/*", self._gate)
            self._ctx = ctx
            log.info("browser avviato")
            return ctx

    async def close(self) -> None:
        async with self._start:
            ctx, pw, self._ctx, self._pw, self._page = self._ctx, self._pw, None, None, None
            try:
                if ctx:
                    await ctx.close()
                if pw:
                    await pw.stop()
            except Exception as err:  # noqa: BLE001
                log.warning("chiusura del browser: %s", err)
            if ctx:
                log.info("browser chiuso")

    async def tick(self) -> None:
        if self._ctx is not None and not self.busy and time.time() - self.used > IDLE:
            await self.close()

    @property
    def open_now(self) -> bool:
        return self._ctx is not None

    def _allowed(self, url: str) -> str:
        """Vuoto se si può aprire, altrimenti il motivo."""
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        if parts.scheme not in ("http", "https") or not host:
            return "si aprono solo indirizzi http o https"
        if any(host == b or host.endswith("." + b) for b in self.blocked):
            return f"{host} non si apre da qui: è tra i siti esclusi (posta e messaggi restano fuori dal browser)"
        if host not in self._hosts:
            self._hosts[host] = _public(host)
        return "" if self._hosts[host] else f"{host} non è un sito di internet: la casa e la rete interna non si aprono da qui"

    async def _gate(self, route) -> None:
        req = route.request
        if req.url.startswith(("data:", "blob:", "about:")):
            return await route.continue_()
        if req.resource_type == "document" or not urlsplit(req.url).hostname or urlsplit(req.url).hostname not in self._hosts:
            if why := await asyncio.to_thread(self._allowed, req.url):
                log.info("browser: bloccato %s (%s)", urlsplit(req.url).hostname, why)
                return await route.abort("blockedbyclient")
        elif not self._hosts.get(urlsplit(req.url).hostname or "", False):
            return await route.abort("blockedbyclient")
        await route.continue_()

    async def page(self):
        ctx = await self._context()
        if self._page is None or self._page.is_closed():
            self._page = ctx.pages[0] if ctx.pages else await ctx.new_page()
            ctx.on("page", self._adopt)
        return self._page

    def _adopt(self, page) -> None:
        """Un link che apre una scheda nuova: si lavora lì."""
        self._page = page

    # ---------- Stampa ----------

    async def pdf(self, html: str) -> bytes:
        ctx = await self._context()
        page = await ctx.new_page()
        mine, self._page = self._page, self._page  # la scheda di lavoro non cambia
        try:
            await page.set_content(html, wait_until="load")
            return await page.pdf(format="A4", print_background=True, margin={"top": "18mm", "bottom": "18mm", "left": "16mm", "right": "16mm"})
        finally:
            await page.close()
            self._page = mine

    # ---------- Quello che fa il modello ----------

    async def look(self) -> str:
        page = await self.page()
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=8000)
        except Exception:  # noqa: BLE001
            pass
        try:
            text = await page.aria_snapshot(mode="ai", timeout=10000)
        except Exception as err:  # noqa: BLE001
            text = f"(la pagina non si lascia leggere: {type(err).__name__})"
        more = f"\n… (pagina tagliata: altri {len(text) - MOST} caratteri più sotto)" if len(text) > MOST else ""
        return f"Pagina: {await page.title()}\nIndirizzo: {page.url}\n\n{text[:MOST]}{more}"

    async def go(self, url: str) -> str:
        if "://" not in url:
            url = "https://" + url
        if why := await asyncio.to_thread(self._allowed, url):
            raise Refused(why)
        page = await self.page()
        try:
            await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        except Exception as err:  # noqa: BLE001
            raise Refused(f"la pagina non si è aperta: {str(err).splitlines()[0][:160]}") from None
        return await self._settled()

    async def _settled(self) -> str:
        page = await self.page()
        try:
            await page.wait_for_load_state("networkidle", timeout=4000)
        except Exception:  # noqa: BLE001
            pass
        if page.url.startswith("chrome-error://"):
            try:
                await page.go_back(wait_until="domcontentloaded", timeout=8000)
            except Exception:  # noqa: BLE001
                pass
            raise Refused("quella pagina non si apre: è un indirizzo escluso (rete di casa, posta, messaggi) oppure il sito non risponde. Sei tornato alla pagina di prima.")
        return await self.look()

    async def _el(self, ref: str):
        page = await self.page()
        loc = page.get_by_ref(ref.strip().removeprefix("ref=").strip("[]"))
        if await loc.count() != 1:
            raise Refused(f"l'elemento {ref} non c'è più: guarda di nuovo la pagina con browser_look")
        return loc

    async def _about(self, loc) -> dict:
        return await loc.evaluate(
            """el => { const f = el.closest('form'); const sub = f && f.querySelector('[type=submit], button:not([type=button])');
            const name = e => e ? (e.innerText || e.value || e.getAttribute('aria-label') || e.title || '').trim().slice(0, 80) : '';
            return { type: (el.type || '').toLowerCase(), auto: (el.autocomplete || '').toLowerCase(), name: name(el), submit: name(sub),
                     secret: !!(f && f.querySelector('input[type=password], [autocomplete^=cc-]')) }; }""")

    def _need_ok(self, what: str) -> None:
        if time.time() > self.ok_until:
            raise Refused(f"«{what}» è un passo che non torna indietro (comprare, pagare, inviare, prenotare, cancellare): prima chiedi a lui con "
                          "browser_ask (kind confirm), dicendogli esattamente cosa stai per fare, a chi o dove e per quale cifra. Senza il suo sì non si fa.")
        self.ok_until = 0.0  # un sì vale per un passo solo

    async def click(self, ref: str) -> str:
        loc = await self._el(ref)
        about = await self._about(loc)
        if RISKY.search(about["name"]):
            self._need_ok(about["name"])
        try:
            await loc.click(timeout=8000)
        except Exception as err:  # noqa: BLE001
            raise Refused(f"il clic non è riuscito: {str(err).splitlines()[0][:160]}") from None
        return await self._settled()

    async def type(self, ref: str, text: str, enter: bool = False) -> str:
        loc = await self._el(ref)
        about = await self._about(loc)
        if about["type"] == "password" or any(k in about["auto"] for k in SECRET.split("|")):
            raise Refused("questo campo è una password, un codice o un numero di carta: non lo scrivi tu. Chiedi a lui di farlo dalla pagina "
                          "«Browser» con browser_ask (kind login), poi riprendi da dove eri.")
        if enter and (about["secret"] or RISKY.search(about["submit"])):
            self._need_ok(about["submit"] or "invio del modulo")
        try:
            await loc.fill(text, timeout=8000)
            if enter:
                await loc.press("Enter")
        except Exception as err:  # noqa: BLE001
            raise Refused(f"non sono riuscito a scrivere: {str(err).splitlines()[0][:160]}") from None
        return await self._settled() if enter else "scritto"

    async def select(self, ref: str, value: str) -> str:
        loc = await self._el(ref)
        try:
            await loc.select_option(label=value, timeout=8000)
        except Exception:  # noqa: BLE001
            try:
                await loc.select_option(value, timeout=4000)
            except Exception as err:  # noqa: BLE001
                raise Refused(f"scelta non riuscita: {str(err).splitlines()[0][:160]}") from None
        return "scelto"

    async def back(self) -> str:
        await (await self.page()).go_back(wait_until="domcontentloaded")
        return await self._settled()

    # ---------- Quello che fa lui, dalla pagina «Browser» ----------

    async def shot(self) -> bytes:
        self.used = time.time()
        return await (await self.page()).screenshot(type="jpeg", quality=60)

    async def where(self) -> dict:
        page = await self.page()
        return {"url": page.url, "title": await page.title()}

    def _his(self) -> set[str]:
        try:
            return set(json.loads((self.dir / "mine.json").read_text()))
        except (OSError, ValueError):
            return set()

    def _used_by_him(self, url: str) -> None:
        """Un sito su cui ha messo le mani lui dalla pagina: è lì che può essere entrato."""
        host = urlsplit(url).hostname
        if host and (site := _site(host)) not in (mine := self._his()):
            (self.dir / "mine.json").write_text(json.dumps(sorted(mine | {site})))

    async def tap(self, x: float, y: float) -> None:
        page = await self.page()
        self._used_by_him(page.url)
        await page.mouse.click(x, y)

    async def write(self, text: str) -> None:
        page = await self.page()
        self._used_by_him(page.url)
        await page.keyboard.type(text)

    async def press(self, key: str) -> None:
        if key not in ("Enter", "Tab", "Backspace", "Escape", "ArrowDown", "ArrowUp", "PageDown", "PageUp"):
            raise Refused("tasto non previsto")
        await (await self.page()).keyboard.press(key)

    async def wheel(self, dy: float) -> None:
        await (await self.page()).mouse.wheel(0, max(-2000, min(2000, dy)))

    async def sites(self) -> list[dict]:
        """I siti su cui lui ha fatto qualcosa dalla pagina e che hanno lasciato dei cookie: di solito, dove è entrato."""
        ctx = await self._context()
        kept = {_site(c["domain"]) for c in await ctx.cookies()}
        return [{"site": h} for h in sorted(self._his() & kept)]

    async def forget(self, site: str) -> None:
        ctx = await self._context()
        site = _site(site.strip())
        if not site:
            raise Refused("serve il nome del sito")
        await ctx.clear_cookies(domain=re.compile(r"(^|\.)" + re.escape(site) + "$"))
        (self.dir / "mine.json").write_text(json.dumps(sorted(self._his() - {site})))
