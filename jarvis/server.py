"""API HTTP: l'integrazione Home Assistant manda qui il testo riconosciuto e riceve la risposta in streaming."""

import asyncio
import importlib.util
import base64
import io
import json
import re
import logging
import secrets
import time

import aiohttp
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from pathlib import Path

from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

from .background import Background
from .addressed import Addressed
from .brain import VERBOSITY, Brain
from .config import Settings
from .extras import Extras
from .guests import GuestKeys
from .ha import HomeAssistant
from .house import House
from .live import Live
from .local_music import LocalMusic
from .glance import Glance
from .google_auth import Link as GoogleLink
from .hush import Hush
from .media import Video
from .memory import Memory
from .net import session as net_session
from .pairing import Pairing, device_name
from .reminders import Reminders
from .routines import Routines
from .tools import ToolBox
from .chats import Chats
from .sent import Sent
from .skills import Skills
from .tasks import Tasks
from .browser import Browser, Refused
from .files import Files
from .waiting import Waiting
from .deadlines import Deadlines
from .meetings import Meetings
from .tts import FILLERS, FILLERS_EARLY, Voice, fill_silences, strip_tags, strip_tags_stream
from .pick import Picks
from .shopping import Shopping
from .ui_events import UiBridge

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("jarvis")

settings = Settings()
state: dict = {}


@asynccontextmanager
async def lifespan(_: FastAPI):
    if not settings.api_token:
        log.warning("JARVIS_API_TOKEN vuoto: chiunque raggiunga questa porta può usare Jarvis e comandare la casa")
    memory = Memory(settings.data_dir, settings.embed_model, settings.embed_cache_dir)
    asyncio.get_running_loop().run_in_executor(None, memory.warmup)
    ha = HomeAssistant(settings.ha_url, settings.ha_token)
    ha.ignore = settings.stuck
    ha.car = {"anchor": settings.car_climate_entity, "status": settings.car_status_entity, "wake": settings.car_wake_script,
              "port": settings.car_port_entity, "cable": settings.car_cable_entity}
    tools = ToolBox(settings, ha, memory)
    brain = Brain(settings, memory, tools)
    bg = Background(settings, ha, memory, brain, tools)
    voice = Voice(settings)
    ui_bridge = tools.ui = UiBridge(ha, brain.bus, settings.data_dir)
    tools.video = Video(brain.bus)
    tools.local = LocalMusic(ha, brain.bus, settings.data_dir)
    tools.picks = tools.local.picks = tools.tv.picks = Picks(brain.bus, tools.video)
    tools.local.has_display = lambda room: bool(tools.video.displays.get("".join(c for c in room.lower() if c.isalnum())))
    hush = brain.hush = Hush(settings, ha, brain.bus, brain.now)

    async def timer_done(name: str) -> None:  # allo scadere Jarvis lo dice dallo speaker
        if tools.on_speak:
            await tools.on_speak(f"Il timer {name} è scaduto." if name else "Il timer è scaduto.", False)

    ui_bridge.on_expire = timer_done
    await voice.start()
    await ha.start()
    asyncio.get_running_loop().call_later(45, tools.local.warm)  # la libreria di musica di casa, letta con calma
    await tools.mcp.start()

    async def paperclip_reply(text: str) -> bool:  # la risposta di un agente: detta appena si può
        if bg._may_speak(priority=True) or not tools.on_speak:
            return False
        await tools.on_speak(text, False)
        return True

    tools.paperclip.on_reply = paperclip_reply

    async def visitor_speak(text: str, expects_reply: bool) -> None:  # lo squillo si annuncia anche di notte
        if not any(s["state"] == "home" for e, s in ha.states.items() if e.startswith("person.")):
            log.info("squillo non annunciato: nessuno in casa")
            # fuori casa: sul telefono, con la foto della porta e le risposte pronte da far dire al campanello
            rang = max(tools.visitors._rang.items(), key=lambda kv: kv[1], default=("", 0))[0]
            door = next((d for d in settings.doorbells if d["name"] == rang), None)
            cam = next((n for n, e in settings.cameras.items() if door and e == door.get("camera")), "")
            await routines._notify("Jarvis: hanno suonato", text.replace(" Vuoi che apra?", ""), actions=live.quick_actions(cam) if cam else None,
                                   tag="jarvis-ring", image=f"/api/camera_proxy/{door['camera']}" if door and door.get("camera") else "")
            return
        # Da dove dirlo lo decide Home Assistant (script.jarvis_dove_sono): dove c'è qualcuno adesso.
        try:
            spot = await ha.service_response("script", "jarvis_dove_sono", {})
        except Exception as err:  # noqa: BLE001
            log.warning("non so in che stanza siete: %s", err)
            spot = {}
        where = spot.get("altoparlante") or "tutti"
        log.info("squillo: annuncio in %s (%s)", spot.get("stanza") or "stanza sconosciuta", where)
        if where == "bagno":  # lì c'è solo un altoparlante che non ascolta: si annuncia e basta
            said = text.replace(" Vuoi che apra?", "")
            await ha.call_service("script", "annuncio_bagno", {"messaggio": said})
            brain.session.notes.append(said)
            brain.bus.publish({"type": "say", "text": said})
            return
        await bg._speak(text, expects_reply, settings.ring_satellite if where == "shelly" or expects_reply else "")

    routines = bg.routines = Routines(bg, tools.travel)
    house = tools.house = House(routines, tools)
    routines.extra = house.morning
    tools.reminders = Reminders(routines, tools)
    extras = tools.extras = house.extras = Extras(house)
    live = tools.live = Live(settings, ha, brain.bus, voice, tools.video)
    tools.visitors.live = live
    live.notify = routines._notify
    glance = Glance(settings, ha, bg)
    chats = bg.chats = Chats(settings, memory)
    sent = bg.sent = Sent(settings, memory, tools.mail, chats)
    skills = tools.skills = Skills(memory, ha, tools.mail)
    tools.shopping = Shopping(routines, tools, skills)
    tools.waiting = Waiting(settings, tools.mail, chats, skills)
    tools.deadlines = Deadlines(settings, memory, tools.mail, chats, skills)
    tools.meetings = Meetings(settings, memory, tools.mail, chats, skills)
    tools.tasks = Tasks(house, skills)
    if importlib.util.find_spec("playwright"):
        tools.browser = Browser(settings)
    tools.files = Files(settings, tools.browser)
    bg._learned()
    brain.on_usage, voice.on_chars, tools.guest_link = extras.record, extras.spoke, _guest_link
    tools.avatar_on = _avatar_on
    # Diario: ogni comando alla casa, ogni frase detta da solo e ogni notifica passano di qui
    call, speak, notify = ha.call_service, bg._speak, routines._notify

    async def call_logged(domain: str, service: str, data: dict, *a, **k):
        extras.log_call(domain, service, data)
        return await call(domain, service, data, *a, **k)

    async def speak_logged(message: str, expects_reply: bool, *a, **k):
        extras.log("detto", message)
        return await speak(message, expects_reply, *a, **k)

    async def notify_logged(title: str, message: str, *a, **k):
        extras.log("notifica", f"{title}: {message}")
        return await notify(title, message, *a, **k)

    ha.call_service, bg._speak, routines._notify = call_logged, speak_logged, notify_logged
    visitors = tools.visitors
    visitors.publish, visitors.speak, visitors.describe = brain.bus.publish, visitor_speak, brain.describe_image
    visitors.note = brain.session.notes.append
    await tools.paperclip.start()
    bg.start()
    routines.start()
    house.start()
    extras.start()
    ui_bridge.start()
    state.update(sent=sent, chats=chats, live=live, glance=glance, extras=extras, reminders=tools.reminders, house=house, visitors=visitors, routines=routines, memory=memory, ha=ha, brain=brain, bg=bg, voice=voice, ui=ui_bridge, hush=hush, mcp=tools.mcp, addressed=Addressed(brain, settings))
    yield
    ui_bridge.stop()
    if tools.browser:
        await tools.browser.close()
    await tools.paperclip.stop()
    try:  # un riavvio non deve far perdere la conversazione in corso
        await asyncio.wait_for(bg.flush(), 30)
    except Exception:  # noqa: BLE001
        log.exception("archiviazione alla chiusura fallita")
    extras.stop()
    house.stop()
    routines.stop()
    bg.stop()
    await voice.stop()
    await ha.stop()


app = FastAPI(title="Jarvis", lifespan=lifespan)


def _public_token() -> str:
    """Il token chiesto a chi arriva da fuori casa. Sta in data/public_token, creato al primo avvio."""
    path = Path(settings.data_dir) / "public_token"
    try:
        return path.read_text().strip()
    except OSError:
        token = secrets.token_urlsafe(24)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(token + "\n")
        path.chmod(0o600)
        return token


PUBLIC_TOKEN = _public_token()
pairing = Pairing(settings.data_dir)  # dispositivi abbinati col QR: ognuno ha il suo token


def auth(request: Request, authorization: str = Header(default="")) -> None:
    """In casa vale JARVIS_API_TOKEN (vuoto = aperto). Da fuori, cioè dal tunnel Cloudflare che aggiunge
    le sue intestazioni a ogni richiesta, il token serve sempre."""
    outside = "cf-connecting-ip" in request.headers or "cf-ray" in request.headers
    token = settings.api_token or (PUBLIC_TOKEN if outside else "")
    if token and not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        if not pairing.valid(authorization.removeprefix("Bearer ").strip()):
            raise HTTPException(401, "token non valido")


class PairIn(BaseModel):
    code: str


@app.post("/v1/pair/start")
async def pair_start(request: Request) -> dict:
    """Un dispositivo senza token chiede di entrare: riceve un codice e il QR da mostrare."""
    req = pairing.start(request.headers.get("user-agent", ""))
    if not req:
        raise HTTPException(429, "troppe richieste in attesa, riprova tra qualche minuto")
    outside = "cf-connecting-ip" in request.headers or "cf-ray" in request.headers
    scheme = "https" if outside else request.headers.get("x-forwarded-proto", request.url.scheme)
    url = f"{scheme}://{request.headers.get('host', request.url.netloc)}/?pair={req['code']}"
    import segno  # import pigro: serve solo qui

    out = io.BytesIO()
    segno.make(url, error="m").save(out, kind="svg", scale=8, border=2, dark="#0b0d12", light="#ffffff", xmldecl=False)
    return {**req, "url": url, "qr": "data:image/svg+xml;base64," + base64.b64encode(out.getvalue()).decode()}


@app.get("/v1/pair/poll")
async def pair_poll(secret: str) -> dict:
    return pairing.poll(secret)


@app.get("/v1/pair/info", dependencies=[Depends(auth)])
async def pair_info(code: str) -> dict:
    info = pairing.info(code)
    if not info:
        raise HTTPException(404, "codice scaduto o inesistente")
    return info


@app.post("/v1/pair/approve", dependencies=[Depends(auth)])
async def pair_approve(body: PairIn) -> dict:
    name = pairing.approve(body.code)
    if not name:
        raise HTTPException(404, "codice scaduto o inesistente")
    log.info("abbinato un dispositivo: %s", name)
    return {"ok": True, "name": name}


class KeyIn(BaseModel):
    name: str = "Apple Watch"


@app.post("/v1/pair/key", dependencies=[Depends(auth)])
async def pair_key(body: KeyIn) -> dict:
    """Crea una chiave d'accesso da incollare in un comando rapido (orologio, telefono). Mostrata una volta sola."""
    return {"token": pairing.mint(body.name), "url": settings.public_url.rstrip("/")}


class AskIn(BaseModel):
    text: str


@app.post("/v1/ask", dependencies=[Depends(auth)])
async def ask(body: AskIn) -> dict:
    """Domanda e risposta in un colpo solo, senza voce in casa: per i comandi rapidi di orologio e telefono."""
    text = body.text.strip()[:1000]
    if not text:
        raise HTTPException(400, "manca il testo")
    state["brain"].typed = True
    state["asked"] = text
    out = "".join([d async for d in state["brain"].converse(f"(detto dall'orologio o dal telefono, fuori dagli schermi di casa: rispondi in una o due frasi) {text}", "")])
    _chat_add(text, strip_tags(out), "telefono")
    return {"reply": strip_tags(out).strip()}


@app.get("/v1/pair/devices", dependencies=[Depends(auth)])
async def pair_devices(authorization: str = Header(default="")) -> list[dict]:
    return pairing.list(authorization.removeprefix("Bearer ").strip())


class DeviceNameIn(BaseModel):
    name: str


@app.patch("/v1/pair/devices/{device_id}", dependencies=[Depends(auth)])
async def pair_rename(device_id: str, body: DeviceNameIn) -> dict:
    if not pairing.rename(device_id, body.name):
        raise HTTPException(404, "dispositivo non trovato, oppure nome vuoto")
    return {"ok": True}


@app.delete("/v1/pair/devices/{device_id}", dependencies=[Depends(auth)])
async def pair_revoke(device_id: str) -> dict:
    if not pairing.revoke(device_id):
        raise HTTPException(404, "dispositivo non trovato")
    return {"ok": True}


class ConverseIn(BaseModel):
    text: str
    room: str = ""
    client: str = ""  # id dell'interfaccia che ha fatto la richiesta (vuoto = speaker di casa)
    audio_tags: bool | None = None  # il client sa pronunciare le indicazioni [tra quadre]
    whisper: bool | None = None  # la persona ha sussurrato (lo misura l'interfaccia dal microfono)
    image: str = ""  # una foto allegata dall'app, JPEG in base64
    car: bool = False  # la richiesta arriva dalla pagina dell'auto (/car)
    open: bool = False  # frase presa a microfono aperto dalla pagina (conversazione continua), non dopo un tocco


class ClientNote(BaseModel):
    note: str
    page: str = ""


class TtsIn(BaseModel):
    text: str


# Frasi con cui si chiude il discorso: dopo queste lo speaker non resta in ascolto.
_CLOSING = re.compile(
    r"^\W*(ok(ay)?\s+)?(grazie( mille)?|basta( così)?|a posto( così)?|va bene( così)?|nient'?altro|niente|no( grazie)?|"
    r"stop|ciao|buona ?notte|a dopo|a domani|perfetto( grazie)?)\W*(jarvis)?\W*$",
    re.IGNORECASE,
)


def _keep_listening(said: str, reply: str) -> bool:
    """Lo speaker riapre il microfono dopo la risposta? Sempre dopo una domanda di Jarvis;
    altrimenti sì, a meno che la persona abbia appena chiuso il discorso."""
    if reply.rstrip().endswith("?"):
        return True
    return settings.follow_up and bool(reply.strip()) and not _CLOSING.match(said.strip())


def _sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@app.get("/health")
async def health() -> dict:
    return {"ok": True, "ha_connected": state["ha"].connected, "entities": len(state["ha"].states), "memory_ready": state["memory"].ready, "voice": state["voice"].enabled, "model": settings.model}


class OfferIn(BaseModel):
    sdp: str


def _live_fail(err: Exception) -> HTTPException:
    return HTTPException(404 if isinstance(err, LookupError) else 400 if isinstance(err, ValueError) else 502, str(err) or "non riuscito")


@app.post("/v1/live/{camera}/offer", dependencies=[Depends(auth)])
async def live_offer(camera: str, body: OfferIn) -> dict:
    """Video in diretta: l'offerta WebRTC della pagina va a Home Assistant, torna la risposta."""
    try:
        return await state["live"].offer(camera, body.sdp[:60000])
    except Exception as err:  # noqa: BLE001
        raise _live_fail(err) from err


class HideIn(BaseModel):
    id: int


@app.post("/v1/live/hide", dependencies=[Depends(auth)])
async def live_hide(body: HideIn) -> dict:
    """Il video chiuso su uno schermo si chiude su tutti."""
    state["live"].hide(body.id)
    return {"ok": True}


@app.post("/v1/live/{camera}/show", dependencies=[Depends(auth)])
async def live_show(camera: str) -> dict:
    """Apre il video di una telecamera su tutti gli schermi (il tocco sulla foto di chi ha suonato)."""
    if not state["live"].show(camera):
        raise HTTPException(404, "telecamera non trovata")
    return {"ok": True}


@app.delete("/v1/live/{sid}", dependencies=[Depends(auth)])
async def live_close(sid: str) -> dict:
    state["live"].close(sid)
    return {"ok": True}


@app.get("/v1/live/{camera}/frame.jpg", dependencies=[Depends(auth)])
async def live_frame(camera: str) -> Response:
    """Ripiego quando il video non parte (per esempio da fuori casa): una foto alla volta."""
    try:
        return Response(await state["live"].frame(camera), media_type="image/jpeg", headers={"Cache-Control": "no-store"})
    except Exception as err:  # noqa: BLE001
        raise _live_fail(err) from err


@app.post("/v1/door/{camera}/talk", dependencies=[Depends(auth)])
async def door_talk(camera: str, request: Request) -> dict:
    """La voce registrata sullo schermo, fatta suonare dall'altoparlante del campanello."""
    try:
        await state["live"].talk(camera, await request.body(), request.headers.get("content-type", "").split(";")[0])
    except Exception as err:  # noqa: BLE001
        raise _live_fail(err) from err
    return {"ok": True}


class ListenIn(BaseModel):
    room: str


@app.post("/v1/door/{camera}/listen", dependencies=[Depends(auth)])
async def door_listen(camera: str, body: ListenIn) -> dict:
    """Display senza microfono nella pagina: ascolta lo speaker della stanza, e la frase va al campanello."""
    try:
        await state["live"].listen(camera, body.room)
    except Exception as err:  # noqa: BLE001
        raise _live_fail(err) from err
    return {"ok": True}


@app.get("/v1/door/clip/{key}.{ext}")
async def door_clip(key: str, ext: str) -> Response:
    """L'audio che Home Assistant viene a prendere: indirizzo a caso, valido pochi minuti."""
    clip = state["live"].clip(key)
    if not clip:
        raise HTTPException(404, "audio non trovato")
    return Response(clip[0], media_type=clip[1], headers={"Cache-Control": "no-store"})


@app.get("/v1/looks/{look}.jpg", dependencies=[Depends(auth)])
async def look_picture(look: int) -> Response:
    photo = getattr(state["house"], "looks", {}).get(look)
    if not photo:
        raise HTTPException(404, "foto non trovata")
    return Response(photo, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/v1/outside/{row}.jpg", dependencies=[Depends(auth)])
async def outside_picture(row: int) -> FileResponse:
    path = state["house"].out.picture(row)
    if not path:
        raise HTTPException(404, "foto non trovata")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/v1/round", dependencies=[Depends(auth)])
async def round_now(body: dict | None = None) -> dict:
    """Giro di chiusura dallo schermo: mostra l'elenco, o (fix) sistema ciò che si può."""
    return {"text": await state["house"].out.night_round(bool((body or {}).get("fix")))}


@app.get("/v1/visitors/{visit}.jpg", dependencies=[Depends(auth)])
async def visitor_picture(visit: int) -> FileResponse:
    path = state["visitors"].picture(visit)
    if not path:
        raise HTTPException(404, "foto non trovata")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/v1/weather", dependencies=[Depends(auth)])
async def weather() -> dict:
    """Temperatura fuori (Netatmo) e che tempo fa, per l'angolo dell'orologio sugli schermi."""
    states, s = state["ha"].states, settings
    try:
        temp = float(states.get(s.outdoor_temp_entity, {}).get("state"))
    except (TypeError, ValueError):
        temp = None
    sun = states.get("sun.sun", {})
    try:  # momento della giornata dall'altezza del sole: lo sfondo degli schermi lo segue
        up = float(sun.get("attributes", {}).get("elevation"))
        tod = "notte" if up < -6 else "giorno" if up > 8 else "alba" if sun["attributes"].get("rising") else "tramonto"
    except (TypeError, ValueError):
        tod = "notte" if sun.get("state") == "below_horizon" else "giorno"
    return {
        "temp": temp,
        "condition": str(states.get(s.weather_entity, {}).get("state", "")),
        "night": sun.get("state") == "below_horizon",
        "tod": tod,
    }


@app.get("/v1/media/now", dependencies=[Depends(auth)])
async def media_now() -> dict:
    return state["routines"].now_playing()


class LocalReportIn(BaseModel):
    id: str
    client: str = ""
    state: str
    position: float = 0
    duration: float = 0
    error: str = ""


@app.post("/v1/local/report", dependencies=[Depends(auth)])
async def local_report(body: LocalReportIn) -> dict:
    """La pagina che suona la musica di casa dice a che punto è."""
    state["brain"].tools.local.report(body.client, body.id, body.state, body.position, body.duration, body.error[:120])
    return {"ok": True}


@app.get("/v1/tv/poster/{key}", dependencies=[Depends(auth)])
async def tv_poster(key: str) -> Response:
    """La locandina di un film o di una serie di casa, per le schede di scelta."""
    tools = state["brain"].tools
    base = await tools.local.base() if tools.tv.poster(key) else ""
    if not base:
        raise HTTPException(404, "nessuna locandina")
    async with state["ha"]._session.get(f"{base}/Items/{key}/Images/Primary?maxWidth=400") as resp:  # noqa: SLF001
        if resp.status >= 400:
            raise HTTPException(404, "nessuna locandina")
        return Response(await resp.read(), media_type=resp.headers.get("Content-Type", "image/jpeg"), headers={"Cache-Control": "private, max-age=86400"})


@app.get("/v1/local/cover/{item_id}", dependencies=[Depends(auth)])
async def local_cover(item_id: str) -> Response:
    """La copertina di un album della libreria, per le schede di scelta."""
    url = await state["brain"].tools.local.cover(item_id)
    if not url:
        raise HTTPException(404, "nessuna copertina")
    async with state["ha"]._session.get(url) as resp:  # noqa: SLF001
        if resp.status >= 400:
            raise HTTPException(404, "nessuna copertina")
        return Response(await resp.read(), media_type=resp.headers.get("Content-Type", "image/jpeg"), headers={"Cache-Control": "private, max-age=86400"})


@app.get("/v1/local/art/{track_id}", dependencies=[Depends(auth)])
async def local_art(track_id: str) -> Response:
    """La copertina di un brano in coda, presa da Jellyfin."""
    url = await state["brain"].tools.local.art(track_id)
    if not url:
        raise HTTPException(404, "nessuna copertina")
    async with state["ha"]._session.get(url) as resp:  # noqa: SLF001
        if resp.status >= 400:
            raise HTTPException(404, "nessuna copertina")
        return Response(await resp.read(), media_type=resp.headers.get("Content-Type", "image/jpeg"), headers={"Cache-Control": "private, max-age=3600"})


@app.get("/v1/local/audio/{track_id}")
async def local_audio(track_id: str, request: Request, k: str = "") -> StreamingResponse:
    """Un brano della coda, preso da Jellyfin e passato alla pagina: il lettore audio non manda il token,
    quindi vale la chiave della coda, che ha solo la pagina a cui Jarvis ha dato il brano."""
    local = state["brain"].tools.local
    if not local.allowed(track_id, k):
        raise HTTPException(404, "brano non in coda")
    try:
        url, kind = await local.stream(track_id)
    except (RuntimeError, asyncio.TimeoutError):
        url, kind = "", ""
    if not url:
        raise HTTPException(502, "brano non disponibile")
    want = {"Range": request.headers["range"]} if "range" in request.headers else {}
    resp = await state["ha"]._session.get(url, headers=want)  # noqa: SLF001 - la stessa sessione http, senza il token di Home Assistant
    if resp.status >= 400:
        resp.release()
        raise HTTPException(502, "Jellyfin non dà il brano")
    keep = {h: resp.headers[h] for h in ("Content-Length", "Content-Range", "Accept-Ranges") if h in resp.headers}

    async def body():
        try:
            async for chunk in resp.content.iter_chunked(65536):
                yield chunk
        finally:
            resp.release()

    return StreamingResponse(body(), status_code=resp.status, media_type=resp.headers.get("Content-Type") or kind or "audio/mpeg", headers=keep)


@app.get("/v1/media/art", dependencies=[Depends(auth)])
async def media_art(e: str) -> Response:
    """La copertina di ciò che suona, presa da Home Assistant (che la serve solo a chi ha il suo token)."""
    pic = str(state["ha"].states.get(e, {}).get("attributes", {}).get("entity_picture") or "") if e.startswith("media_player.") else ""
    if not pic.startswith("/"):
        raise HTTPException(404, "nessuna copertina")
    try:
        data = await state["ha"].fetch(pic)
    except Exception as err:  # noqa: BLE001
        raise HTTPException(502, "copertina non disponibile") from err
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=600"})


@app.get("/v1/routines", dependencies=[Depends(auth)])
async def routines_now() -> dict:
    """Cosa vedono adesso le routine: impegni con tragitto, esercizio, cose lasciate accese. Non dice nulla."""
    r = state["routines"]
    events = [{**e, "start": f"{e['start']:%d/%m %H:%M}", "leave": f"{e['leave']:%H:%M}"} for e in await r.upcoming(hours=72)]
    h = state["house"]
    return {
        "home": r.home(), "upcoming": events, "exercise": r.exercise(), "left_on": r.left_on(), "maintenance": h.maintenance(),
        "energy": h.energy(), "morning": await h.morning(), "outside": h.outside(), "scheduled": h.scheduled(), "car_home": h._car_home(),
        "today": h.today(), "cat": h.cat(), "leaving": await h.leaving(), "sleep": h.sleep_week(), "month": h.month(), "kitchen": await h.kitchen(), "routines": h.routines(), "to_low_tariff": h._to_low(), "guests": r.guests(), "reminders": state["reminders"].listing(), "arrival": state["extras"].arrival(), "charge": state["extras"].charge(), "costs": state["extras"].costs(7), "moments": state["extras"].moments(), "grill": state["extras"].grill(), "air": state["extras"].air(), "intents": state["extras"].intents(), "diary": state["extras"].diary(6),
    }


@app.post("/v1/sign/test", dependencies=[Depends(auth)])
async def sign_test(icon: str = "washer", text: str = "Lavatrice finita", minutes: float = 1) -> dict:
    """Mostra un segno di prova sugli schermi."""
    state["house"]._sign(icon, text[:40], min(minutes, 10))
    return {"ok": True}


@app.post("/v1/say/test", dependencies=[Depends(auth)])
async def say_test(text: str = "Prova di annuncio: testo e animazione dovrebbero comparire mentre parlo.") -> dict:
    """Un annuncio di prova dallo schermo del soggiorno, per la strada degli annunci veri."""
    await state["bg"]._speak(text[:200], False, settings.ring_satellite)
    return {"ok": True}


@app.post("/v1/reminders/test", dependencies=[Depends(auth)])
async def reminders_test(lat: float, lon: float) -> dict:
    """Prova senza muoversi: fa come se il telefono fosse a queste coordinate."""
    await state["reminders"]._near((lat, lon))
    return {"open": state["reminders"].listing().splitlines()}


@app.post("/v1/visitors/test", dependencies=[Depends(auth)])
async def visitor_test(door: str = "Ingresso", speak: bool = False) -> dict:
    """Prova: come se avessero suonato adesso (di base senza annuncio a voce). Non apre nulla."""
    target = next((d for d in settings.doorbells if d["name"].lower() == door.lower()), None)
    if not target:
        raise HTTPException(404, "porta sconosciuta")
    return await state["visitors"].ring(target, speak=speak)


@app.post("/v1/converse", dependencies=[Depends(auth)])
async def converse(body: ConverseIn, request: Request) -> StreamingResponse:
    bus = state["brain"].bus
    in_car = body.car or "Tesla" in request.headers.get("user-agent", "")  # il browser dell'auto si presenta da solo

    async def gen():
        full = ""
        ears, where = state["addressed"], body.client or "stanza:" + body.room.lower()
        if not body.client and (cam := state["live"].take_relay()):  # frase chiesta dal tasto sul display: va dritta al campanello
            out = await state["live"].say(body.text, cam)
            full = "Detto." if out.startswith("detto") else "Non sono riuscito a farlo sentire fuori."
            yield _sse("delta", {"text": full})
            yield _sse("done", {"continue_conversation": False})
            bus.publish({"type": "done", "text": full, "client": body.client})
            return
        # a microfono aperto, senza parola di attivazione: se la frase non era per Jarvis si tace e si smette di ascoltare
        guests = state["ha"].states.get(settings.guests_entity, {}).get("state") == "on"
        if (body.open or (not body.client and ears.pending(where))) and not await ears.check(where, body.text, True, guests, own=bool(body.client), body=_avatar_on()):
            ears.closed(where)
            yield _sse("done", {"continue_conversation": False, "ignored": True})
            return
        bus.publish({"type": "user", "text": body.text, "client": body.client})
        state["hush"].hear(body.text, body.whisper)
        tags = settings.speaker_audio_tags if body.audio_tags is None else body.audio_tags
        if video := state["brain"].tools.video:
            video.origin, video.room = body.client or "", body.room or ""  # lista e video: alla pagina che ha chiesto, o al display di quella stanza
        state["brain"].tools.tv.room = body.room or ""  # la TV della stanza da cui parla
        if local := state["brain"].tools.local:
            local.origin, local.room = body.client or "", body.room or ""
        image = None
        if body.image:
            try:
                image = base64.b64decode(body.image.split(",")[-1], validate=True)
            except ValueError:
                image = None
            if image is not None and (len(image) > 4_000_000 or not image.startswith(b"\xff\xd8")):
                image = None  # troppo grande o non è un JPEG: si risponde senza la foto
        state["brain"].typed = bool(body.client)  # arriva da una pagina di Jarvis, non da uno speaker: niente riconoscimento della voce
        state["brain"].car = in_car  # vale per questa frase sola: il contesto lo legge e lo toglie
        stream = state["brain"].converse(body.text, body.room, image)
        stream = stream if tags else strip_tags_stream(stream)
        try:
            # dagli speaker i silenzi lunghi si riempiono qui («aspetta…»); le pagine lo fanno da sole con i suoni già pronti
            async for delta, wait in fill_silences(stream, lambda: state["brain"].session.phase, tags) if not body.client and state["voice"].enabled else _plain(stream):
                if wait:  # non fa parte della risposta: si sente e basta
                    yield _sse("delta", {"text": delta})
                    continue
                full += delta
                bus.publish({"type": "delta", "text": delta, "client": body.client})
                yield _sse("delta", {"text": delta})
            again = _keep_listening(body.text, full)
            ears.opened(where, body.text, strip_tags(full)) if again or body.client else ears.closed(where)
            yield _sse("done", {"continue_conversation": again})
        finally:
            bus.publish({"type": "done", "text": strip_tags(full), "client": body.client})
            _chat_add(body.text, strip_tags(full), "pagina" if body.client else "voce")

    return StreamingResponse(gen(), media_type="text/event-stream")


async def _plain(stream):
    async for delta in stream:
        yield delta, False


@app.get("/v1/events", dependencies=[Depends(auth)])
async def events(kiosk: bool = False, room: str = "") -> StreamingResponse:
    """Flusso live per l'interfaccia: user / delta / done / say / ui. Un display a parete dice in che stanza è."""
    bus = state["brain"].bus
    video = state["brain"].tools.video if kiosk and room else None

    async def gen():
        q = bus.subscribe()
        if video:
            video.display(room, +1)
        try:
            yield ": connesso\n\n"
            # timer in corso, meteo e sottovoce, per chi si collega adesso
            yield _sse("ui", {**state["ui"].snapshot(), "hush": state["hush"].refresh(), "build": _ui_build(), "tariff": state["house"].tariff_badge(), "flirt_avatar": _avatar_on(), "avatar_v": _avatar_ver()})
            if cur := state["live"].now():  # un video in diretta già aperto altrove: lo ritrova anche chi arriva adesso
                yield _sse("live", cur)
            while True:
                try:
                    event = await asyncio.wait_for(q.get(), timeout=20)
                    yield _sse(event["type"], event)
                except TimeoutError:
                    yield ": ping\n\n"
        finally:
            bus.unsubscribe(q)
            if video:
                video.display(room, -1)

    return StreamingResponse(gen(), media_type="text/event-stream")


def _voice() -> Voice:
    if not state["voice"].enabled:
        raise HTTPException(503, "voce non configurata: imposta ELEVENLABS_API_KEY")
    return state["voice"]


@app.post("/v1/tts", dependencies=[Depends(auth)])
async def tts(body: TtsIn) -> StreamingResponse:
    """Audio di una frase. L'errore del fornitore arriva come 502 prima che parta lo stream."""
    stream = _voice().stream(state["hush"].voice(body.text))
    try:
        first = await anext(stream)
    except StopAsyncIteration:
        raise HTTPException(502, "audio vuoto") from None
    except Exception as err:  # noqa: BLE001
        log.error("tts fallito: %s", err)
        raise HTTPException(502, str(err)) from None

    async def gen():
        yield first
        async for chunk in stream:
            yield chunk

    return StreamingResponse(gen(), media_type="audio/mpeg")


@app.post("/v1/client/note", dependencies=[Depends(auth)])
async def client_note(body: ClientNote, request: Request) -> dict:
    """Una pagina segnala un guasto suo (il microfono che si ferma, l'audio che non parte): finisce nel registro, per capirlo dopo."""
    log.warning("pagina %s (%s): %s", body.page[:40], device_name(request.headers.get("user-agent", "")), body.note[:300])
    return {"ok": True}


_BAD_TERM = re.compile(r"[<>{}\[\]\\]")


def _keyterms() -> list[str]:
    """I nomi di casa che la trascrizione sbaglia più facilmente: come si chiama lei, lui, le persone, il gatto,
    le stanze di Home Assistant e quelli aggiunti a mano. Letti dal vivo, al massimo 90."""
    ha = state["ha"]
    names = ["Jarvis", settings.user_name, settings.cat_name]
    names += [s.get("attributes", {}).get("friendly_name", "") for eid, s in ha.states.items() if eid.startswith("person.")]
    names += [t.strip() for t in settings.stt_keyterms.split(",")]
    names += sorted(set(ha.entity_area.values()))
    out, seen = [], set()
    for name in names:
        name = " ".join(_BAD_TERM.sub(" ", name or "").split()[:5])[:50].strip()
        if len(name) > 1 and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out[:90]


@app.post("/v1/stt", dependencies=[Depends(auth)])
async def stt(request: Request) -> dict:
    """Trascrive una registrazione del microfono: il corpo della richiesta è il file audio."""
    audio = await request.body()
    if len(audio) < 800:
        return {"text": ""}
    if len(audio) > 8_000_000:
        raise HTTPException(413, "registrazione troppo lunga")
    try:
        return {"text": await _voice().transcribe(audio, request.headers.get("content-type", "audio/webm"), _keyterms())}
    except RuntimeError as err:
        log.error("stt fallito: %s", err)
        raise HTTPException(502, str(err)) from None


@app.get("/v1/tts/fillers", dependencies=[Depends(auth)])
async def fillers() -> dict:
    return {"count": len(FILLERS) if state["voice"].enabled else 0, "early": FILLERS_EARLY}


@app.get("/v1/tts/filler/{index}", dependencies=[Depends(auth)])
async def filler(index: int) -> Response:
    try:
        return Response(await _voice().filler(index), media_type="audio/mpeg")
    except RuntimeError as err:
        raise HTTPException(502, str(err)) from None


@app.get("/v1/tts/voices", dependencies=[Depends(auth)])
async def voices() -> list[dict]:
    try:
        return await _voice().voices()
    except RuntimeError as err:
        raise HTTPException(502, str(err)) from None


_PERF: list[dict] = []  # diagnosi delle animazioni: le ultime risposte delle pagine aperte


@app.post("/v1/debug/perf/ask", dependencies=[Depends(auth)])
async def perf_ask() -> dict:
    """Chiede a tutte le pagine aperte come stanno andando le animazioni; le risposte si leggono con GET /v1/debug/perf."""
    _PERF.clear()
    state["brain"].bus.publish({"type": "ui", "perf": True})
    return {"ok": True}


@app.post("/v1/debug/perf", dependencies=[Depends(auth)])
async def perf_put(request: Request) -> dict:
    body = await request.json()
    if isinstance(body, dict) and len(_PERF) < 20:
        _PERF.append({"from": request.client.host if request.client else "", "at": time.time(), **{str(k)[:20]: v for k, v in list(body.items())[:30] if isinstance(v, (int, float, bool)) or (isinstance(v, str) and len(v) < 1200)}})
    return {"ok": True}


@app.get("/v1/debug/perf", dependencies=[Depends(auth)])
async def perf_get() -> list[dict]:
    return _PERF


_UI_PAGE = Path(__file__).parent / "ui" / "index.html"


def _ui_build() -> int:
    """Versione della pagina: quando cambia, le pagine aperte si ricaricano da sole."""
    return int(_UI_PAGE.stat().st_mtime)


@app.get("/privacy", include_in_schema=False)
async def privacy_page() -> FileResponse:
    """Chi è e cosa fa dei dati questa installazione: pubblica, la chiede Google per l'accesso alla posta."""
    return FileResponse(Path(__file__).parent / "ui" / "privacy.html", headers={"Cache-Control": "max-age=3600"})


@app.get("/", include_in_schema=False)
async def ui() -> FileResponse:
    return FileResponse(_UI_PAGE, headers={"Cache-Control": "no-cache"})


@app.get("/car", include_in_schema=False)
async def car_page() -> FileResponse:
    """La stessa pagina di Jarvis: all'indirizzo /car mostra i bottoni grandi al posto della barra."""
    return FileResponse(_UI_PAGE, headers={"Cache-Control": "no-cache"})


def _house_lights() -> list[str]:
    """Le luci di casa accese adesso: senza LED di stato, esterno e garage, e senza i gruppi."""
    skip = [p.strip() for p in settings.whisper_ignore_lights.split(",") if p.strip()]
    return [
        eid for eid, st in state["ha"].states.items()
        if eid.startswith("light.") and st.get("state") == "on" and "entity_id" not in st.get("attributes", {})
        and "linus_dashboard" not in eid and not any(p in eid for p in skip)
    ]


@app.get("/v1/car", dependencies=[Depends(auth)])
async def car_status() -> dict:
    """Quello che serve sapere dalla macchina, in una riga: niente voce, niente modello."""
    states, s = state["ha"].states, settings
    one = lambda e: states.get(e, {})  # noqa: E731
    return {
        "garage": one(s.car_garage_entity).get("state", ""),
        "entry": one(s.car_entry_light).get("state", ""),
        "lights": len(_house_lights()),
        "indoor": one(s.car_indoor_temp_entity).get("attributes", {}).get("current_temperature"),
        "outdoor": one(s.outdoor_temp_entity).get("state", ""),
        "home": state["routines"].home(),
    }


class CarDo(BaseModel):
    action: str


@app.post("/v1/car/do", dependencies=[Depends(auth)])
async def car_do(body: CarDo) -> dict:
    """I bottoni diretti della pagina dell'auto. Aprire e chiudere valgono solo per il basculante di Omar (l'ha chiesto lui)."""
    ha, s = state["ha"], settings
    if body.action == "garage_close":
        await ha.call_service("cover", "close_cover", {"entity_id": s.car_garage_entity})
        return {"reply": "Chiudo il garage."}
    if body.action == "garage_open":
        await ha.call_service("cover", "open_cover", {"entity_id": s.car_garage_entity})
        return {"reply": "Apro il garage."}
    if body.action == "lights_off":
        lit = _house_lights()
        if lit:
            await ha.call_service("light", "turn_off", {"entity_id": lit})
        return {"reply": f"Spente {len(lit)} luci." if lit else "Era già tutto spento."}
    if body.action == "entry_light":
        on = ha.states.get(s.car_entry_light, {}).get("state") == "on"
        await ha.call_service("light", "turn_off" if on else "turn_on", {"entity_id": s.car_entry_light})
        return {"reply": "Luce dell'ingresso spenta." if on else "Luce dell'ingresso accesa."}
    raise HTTPException(400, "azione sconosciuta")


# ---------- Ospiti: una pagina ridotta, per una stanza sola, che scade ----------

guest_keys = GuestKeys(settings.data_dir)


def _qr(url: str) -> str:
    import segno  # import pigro: serve solo qui

    out = io.BytesIO()
    segno.make(url, error="m").save(out, kind="svg", scale=8, border=2, dark="#0b0d12", light="#ffffff", xmldecl=False)
    return "data:image/svg+xml;base64," + base64.b64encode(out.getvalue()).decode()


def _guest_room(room: str) -> str | None:
    rooms = {str(a) for a in state["ha"].entity_area.values() if a}
    want = room.strip().lower()
    return next((r for r in rooms if r.lower() == want), None) or next((r for r in sorted(rooms) if want and want in r.lower()), None)


def _guest_new(room: str, hours: float, name: str) -> dict:
    found = _guest_room(room)
    if not found:
        raise HTTPException(404, "non conosco questa stanza")
    token, key = guest_keys.create(found, hours or 24, name)
    url = f"{(settings.public_url or '').rstrip('/')}/guest#{token}"
    return {"url": url, "qr": _qr(url), **key}


async def _guest_link(room: str, hours: float = 24, name: str = "") -> str:
    """Per lo strumento guest_access: il link va sul telefono di chi abita, non in chiaro nella conversazione."""
    try:
        made = _guest_new(room, hours, name)
    except HTTPException as err:
        return str(err.detail)
    from datetime import datetime

    until = datetime.fromtimestamp(made["expires"], state["brain"].now().tzinfo)
    await state["routines"]._notify(f"Jarvis: accesso ospite, {made['room']}", f"Vale fino a {until:%d/%m alle %H:%M}. Passa questo link all'ospite:\n{made['url']}")
    return f"accesso creato per la stanza {made['room']}, vale fino a {until:%d/%m alle %H:%M}: il link è arrivato sul telefono, da passare all'ospite. Si può togliere dalla pagina Impostazioni."


class GuestIn(BaseModel):
    room: str
    hours: float = 24
    name: str = ""


@app.post("/v1/guests", dependencies=[Depends(auth)])
async def guests_create(body: GuestIn) -> dict:
    return _guest_new(body.room, body.hours, body.name)


@app.get("/v1/guests", dependencies=[Depends(auth)])
async def guests_list() -> dict:
    return {"keys": guest_keys.list(), "rooms": sorted({str(a) for a in state["ha"].entity_area.values() if a})}


@app.delete("/v1/guests/{key_id}", dependencies=[Depends(auth)])
async def guests_revoke(key_id: str) -> dict:
    if not guest_keys.revoke(key_id):
        raise HTTPException(404, "accesso non trovato")
    return {"ok": True}


def guest(authorization: str = Header(default="")) -> dict:
    key = guest_keys.valid(authorization.removeprefix("Bearer ").strip())
    if not key:
        raise HTTPException(401, "accesso scaduto o non valido")
    return key


def _guest_things(room: str) -> dict[str, dict]:
    """Le sole cose che un ospite può toccare: luci e musica della sua stanza."""
    ha = state["ha"]
    skip = [p.strip() for p in settings.whisper_ignore_lights.split(",") if p.strip()]
    out = {}
    for eid, st in ha.states.items():
        dom = eid.split(".")[0]
        if dom not in ("light", "media_player") or ha.entity_area.get(eid) != room or st.get("state") in (None, "unavailable") or "linus_dashboard" in eid:
            continue
        if dom == "light" and ("entity_id" in st.get("attributes", {}) or any(p in eid for p in skip)):
            continue
        out[eid] = st
    return out


@app.get("/guest", include_in_schema=False)
async def guest_page() -> FileResponse:
    return FileResponse(Path(__file__).parent / "ui" / "guest.html", headers={"Cache-Control": "no-cache", "Referrer-Policy": "no-referrer"})


@app.get("/v1/guest/state")
async def guest_state(key: dict = Depends(guest)) -> dict:
    lights, players = [], []
    for eid, st in sorted(_guest_things(key["room"]).items()):
        a = st.get("attributes", {})
        name = str(a.get("friendly_name") or eid)
        if eid.startswith("light."):
            lights.append({"id": eid, "name": name, "on": st["state"] == "on", "brightness": round((a.get("brightness") or 0) / 2.55) if st["state"] == "on" else 0, "dimmable": "brightness" in a or any(m != "onoff" for m in a.get("supported_color_modes", []))})
        else:
            players.append({"id": eid, "name": name, "state": st["state"], "title": " · ".join(str(x) for x in (a.get("media_title"), a.get("media_artist")) if x), "volume": round((a.get("volume_level") or 0) * 100) if a.get("volume_level") is not None else None})
    return {"room": key["room"], "name": key["name"], "expires": key["expires"], "lights": lights, "players": players}


class GuestDo(BaseModel):
    entity_id: str
    action: str
    value: float = 0


@app.post("/v1/guest/do")
async def guest_do(body: GuestDo, key: dict = Depends(guest)) -> dict:
    if body.entity_id not in _guest_things(key["room"]):
        raise HTTPException(403, "questo non è nella tua stanza")
    ha, e, light = state["ha"], body.entity_id, body.entity_id.startswith("light.")
    calls = {
        "on": ("light", "turn_on", {}) if light else None,
        "off": ("light", "turn_off", {}) if light else None,
        "brightness": ("light", "turn_on", {"brightness_pct": max(1, min(100, int(body.value)))}) if light else None,
        "play_pause": None if light else ("media_player", "media_play_pause", {}),
        "next": None if light else ("media_player", "media_next_track", {}),
        "volume": None if light else ("media_player", "volume_set", {"volume_level": max(0.0, min(0.6, body.value / 100))}),
    }
    call = calls.get(body.action)
    if not call:
        raise HTTPException(400, "azione sconosciuta")
    await ha.call_service(call[0], call[1], {"entity_id": e, **call[2]})
    return {"ok": True}


# ---------- Cosa sa Jarvis: i ricordi, da vedere, correggere e cancellare ----------

@app.get("/automations", include_in_schema=False)
async def automations_page() -> FileResponse:
    return FileResponse(Path(__file__).parent / "ui" / "automations.html", headers={"Cache-Control": "no-cache"})


@app.get("/v1/automations", dependencies=[Depends(auth)])
async def automations_list() -> list[dict]:
    return await state["extras"].automations()


class AutomationIn(BaseModel):
    on: bool


@app.put("/v1/automations/{automation_id}", dependencies=[Depends(auth)])
async def automation_set(automation_id: str, body: AutomationIn) -> dict:
    if not await state["extras"].automation_set(automation_id, body.on):
        raise HTTPException(404, "automazione non trovata")
    return {"ok": True}


@app.get("/shopping", include_in_schema=False)
async def shopping_page() -> FileResponse:
    return FileResponse(Path(__file__).parent / "ui" / "shopping.html", headers={"Cache-Control": "no-cache"})


async def _grocery() -> list[dict]:
    """Le liste della spesa di Home Assistant (quelle di settings.shopping_lists), con le voci prese e da prendere."""
    out = []
    for label, entity in settings.shopping_lists.items():
        try:
            got = await state["ha"].service_response("todo", "get_items", {"entity_id": entity})
        except Exception as err:  # noqa: BLE001
            log.warning("lista %s non disponibile: %s", entity, err)
            out.append({"name": label, "entity": entity, "items": [], "error": True})
            continue
        items = [{"uid": str(i.get("uid") or i.get("summary") or ""), "name": str(i.get("summary") or ""), "note": str(i.get("description") or ""),
                  "done": i.get("status") == "completed"} for body in got.values() for i in body.get("items", [])]
        out.append({"name": label, "entity": entity, "items": [i for i in items if i["uid"]][:300]})
    return out


class ShoppingCheckIn(BaseModel):
    entity: str
    uid: str = Field(min_length=1, max_length=300)
    done: bool = True


@app.get("/v1/shopping", dependencies=[Depends(auth)])
async def shopping_list() -> dict:
    return {**state["brain"].tools.shopping.page(), "lists": await _grocery()}


@app.post("/v1/shopping/check", dependencies=[Depends(auth)])
async def shopping_check(body: ShoppingCheckIn) -> dict:
    if body.entity not in settings.shopping_lists.values():
        raise HTTPException(404, "lista sconosciuta")
    try:
        await state["ha"].call_service("todo", "update_item", {"entity_id": body.entity, "item": body.uid, "status": "completed" if body.done else "needs_action"})
    except Exception as err:  # noqa: BLE001
        log.warning("spunta su %s non riuscita: %s", body.entity, err)
        raise HTTPException(502, "Home Assistant non ha accettato la spunta") from err
    return {"ok": True}


@app.get("/v1/shopping/{item_id}/image", dependencies=[Depends(auth)])
async def shopping_image(item_id: int) -> Response:
    got = state["brain"].tools.shopping.picture(item_id)
    if not got:
        raise HTTPException(404, "nessuna foto")
    return Response(got[0], media_type=got[1], headers={"Cache-Control": "private, max-age=86400", "X-Content-Type-Options": "nosniff"})


@app.delete("/v1/shopping/{item_id}", dependencies=[Depends(auth)])
async def shopping_done(item_id: int, remove: bool = False) -> dict:
    return {"text": state["brain"].tools.shopping.done(item_id, remove)}


@app.get("/tasks", include_in_schema=False)
async def tasks_page() -> FileResponse:
    return FileResponse(Path(__file__).parent / "ui" / "tasks.html", headers={"Cache-Control": "no-cache"})


@app.get("/v1/tasks", dependencies=[Depends(auth)])
async def tasks_list() -> dict:
    """Compiti lunghi (rapporti) e controlli ricorrenti."""
    return state["brain"].tools.tasks.page()


@app.get("/v1/tasks/{task_id}", dependencies=[Depends(auth)])
async def task_get(task_id: int) -> dict:
    if not (found := state["brain"].tools.tasks.report(task_id)):
        raise HTTPException(404, "compito non trovato")
    return found


@app.delete("/v1/tasks/{task_id}", dependencies=[Depends(auth)])
async def task_delete(task_id: int) -> dict:
    if not state["brain"].tools.tasks.forget(task_id):
        raise HTTPException(404, "compito non trovato, o ancora in corso")
    return {"ok": True}


@app.get("/v1/files", dependencies=[Depends(auth)])
async def files_list() -> dict:
    """I file che Jarvis ha preparato (PDF, Word, fogli)."""
    return {"files": state["brain"].tools.files.listing()}


@app.get("/v1/files/{file_id}", dependencies=[Depends(auth)])
async def file_get(file_id: int) -> FileResponse:
    if not (found := state["brain"].tools.files.get(file_id)):
        raise HTTPException(404, "file non trovato")
    path, name, mime = found
    return FileResponse(path, media_type=mime, filename=name, headers={"Cache-Control": "no-store"})


@app.delete("/v1/files/{file_id}", dependencies=[Depends(auth)])
async def file_delete(file_id: int) -> dict:
    if not state["brain"].tools.files.remove(file_id):
        raise HTTPException(404, "file non trovato")
    return {"ok": True}


# ---------- Browser di Jarvis: la pagina da cui lui guarda, entra nei siti e risponde ai compiti ----------

class BrowserDo(BaseModel):
    action: str  # tap | write | press | wheel | go | back
    x: float = 0
    y: float = 0
    text: str = ""


class BrowserAnswer(BaseModel):
    yes: bool
    text: str = ""


class BrowserForget(BaseModel):
    site: str


def _browser() -> Browser:
    if not (found := state["brain"].tools.browser):
        raise HTTPException(503, "il browser non è installato sul server di Jarvis")
    return found


@app.get("/browser", include_in_schema=False)
async def browser_page() -> FileResponse:
    return FileResponse(Path(__file__).parent / "ui" / "browser.html", headers={"Cache-Control": "no-cache"})


@app.get("/v1/browser", dependencies=[Depends(auth)])
async def browser_state(sites: bool = False) -> dict:
    """Cosa sta facendo il browser, la domanda aperta di un compito e, se chiesti, i siti con un accesso salvato."""
    b, tasks = _browser(), state["brain"].tools.tasks
    out = {"open": b.open_now, "busy": b.busy, "question": tasks.question(), "page": await b.where() if b.open_now else None}
    if sites:
        out["sites"] = await b.sites()
    return out


@app.get("/v1/browser/shot", dependencies=[Depends(auth)])
async def browser_shot() -> Response:
    return Response(await _browser().shot(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/v1/browser/do", dependencies=[Depends(auth)])
async def browser_do(body: BrowserDo) -> dict:
    """Quello che fa lui sulla pagina: tocco, testo (anche la password: va dritta al sito, non passa dal modello e non si scrive nei log), tasti."""
    b = _browser()
    try:
        if body.action == "tap":
            await b.tap(body.x, body.y)
        elif body.action == "write":
            await b.write(body.text[:2000])
        elif body.action == "press":
            await b.press(body.text)
        elif body.action == "wheel":
            await b.wheel(body.y)
        elif body.action == "go":
            await b.go(body.text.strip())
        elif body.action == "back":
            await b.back()
        else:
            raise HTTPException(422, "azione sconosciuta")
    except Refused as err:
        raise HTTPException(422, str(err)) from None
    return {"ok": True}


@app.post("/v1/browser/answer", dependencies=[Depends(auth)])
async def browser_answer(body: BrowserAnswer) -> dict:
    said = state["brain"].tools.tasks.answer(body.yes, body.text[:600])
    if said.startswith("nessun"):
        raise HTTPException(409, said)
    return {"ok": True}


@app.post("/v1/browser/forget", dependencies=[Depends(auth)])
async def browser_forget(body: BrowserForget) -> dict:
    """Toglie l'accesso salvato a un sito (i suoi cookie nel profilo)."""
    try:
        await _browser().forget(body.site)
    except Refused as err:
        raise HTTPException(422, str(err)) from None
    return {"ok": True}


@app.post("/v1/browser/close", dependencies=[Depends(auth)])
async def browser_close() -> dict:
    b = _browser()
    if b.busy:
        raise HTTPException(409, "un compito lo sta usando")
    await b.close()
    return {"ok": True}


@app.delete("/v1/watches/{watch_id}", dependencies=[Depends(auth)])
async def watch_delete(watch_id: int) -> dict:
    if state["brain"].tools.tasks.unwatch(watch_id) != "tolto":
        raise HTTPException(404, "controllo non trovato")
    return {"ok": True}


@app.get("/skills", include_in_schema=False)
async def skills_page() -> FileResponse:
    return FileResponse(Path(__file__).parent / "ui" / "skills.html", headers={"Cache-Control": "no-cache"})


@app.get("/v1/skills", dependencies=[Depends(auth)])
async def skills_list() -> list[dict]:
    """Le cose che Jarvis fa da solo, una per una: accese o spente, e le loro poche scelte."""
    return state["brain"].tools.skills.listing()


class SkillIn(BaseModel):
    on: bool | None = None
    params: dict[str, int] | None = None


@app.put("/v1/skills/{skill_id}", dependencies=[Depends(auth)])
async def skill_set(skill_id: str, body: SkillIn) -> dict:
    skills = state["brain"].tools.skills
    if not await skills.set(skill_id, body.on, body.params):
        raise HTTPException(404, "skill non trovata")
    log.info("skill %s: %s", skill_id, body.model_dump(exclude_none=True))
    return next(s for s in skills.listing() if s["id"] == skill_id)


@app.get("/v1/glance", dependencies=[Depends(auth)])
async def glance_now() -> dict:
    """Schermo a riposo: le due o tre cose che contano adesso."""
    return {"items": await state["glance"].items()}


def _chat_log() -> list[dict]:
    if "chat" not in state:
        try:
            state["chat"] = json.loads(state["memory"].get("chat_log") or "[]")
        except ValueError:
            state["chat"] = []
    return state["chat"]


def _chat_add(asked: str, said: str, how: str) -> None:
    """Tiene gli ultimi scambi, per rileggerli da qualsiasi schermo."""
    asked, said = asked.strip(), said.strip()
    if not asked or not said:
        return
    log_ = _chat_log()
    log_.append({"at": int(time.time()), "q": asked[:600], "a": said[:3000], "how": how})
    del log_[:-60]
    state["memory"].set("chat_log", json.dumps(log_, ensure_ascii=False))


@app.get("/v1/history", dependencies=[Depends(auth)])
async def history() -> dict:
    """Gli ultimi scambi con Jarvis, i più vecchi per primi."""
    return {"items": _chat_log()[-40:]}


class PrefsIn(BaseModel):
    verbosity: int | None = None
    flirt: bool | None = None


def _avatar_model() -> Path:
    return Path(settings.data_dir) / "avatar" / "model.vrm"


def _avatar_on() -> bool:
    """Il personaggio 3D si mostra? Flirt mode accesa da lui, niente ospiti in casa, e un modello da mostrare."""
    guests = state["ha"].states.get(settings.guests_entity, {}).get("state") == "on"
    return state["memory"].get("flirt") == "1" and not guests and _avatar_model().is_file()


def _avatar_ver() -> int:
    """Cambia quando cambiano modello o avatar.js: la pagina lo mette nell'URL e non resta sulla copia in cache."""
    times = []
    path = _avatar_model()
    if path.is_file():
        times.append(path.stat().st_mtime)
    js = Path(__file__).parent / "ui" / "avatar.js"
    if js.is_file():
        times.append(js.stat().st_mtime)
    return int(max(times)) if times else 0


@app.get("/v1/avatar/model.vrm", dependencies=[Depends(auth)])
async def avatar_model() -> FileResponse:
    if not _avatar_model().is_file():
        raise HTTPException(404, "nessun modello: metti un file VRM in data/avatar/model.vrm")
    return FileResponse(_avatar_model(), media_type="model/gltf-binary", headers={"Cache-Control": "private, no-cache"})


@app.get("/lib/{path:path}", include_in_schema=False)
async def ui_lib(path: str) -> FileResponse:
    """Le librerie 3D del personaggio: file fissi dentro la cartella della pagina."""
    root = (Path(__file__).parent / "ui" / "lib").resolve()
    target = (root / path).resolve()
    if not path.endswith(".js") or root not in target.parents or not target.is_file():
        raise HTTPException(404)
    return FileResponse(target, media_type="text/javascript", headers={"Cache-Control": "public, max-age=86400"})


@app.get("/anim/{name}", include_in_schema=False)
async def ui_anim(name: str) -> FileResponse:
    """Clip VRMA del personaggio (idle, saluti, ballo): pubbliche, senza segreti."""
    if not name.endswith(".vrma") or "/" in name or "\\" in name or name.startswith("."):
        raise HTTPException(404)
    root = (Path(__file__).parent / "ui" / "anim").resolve()
    target = (root / name).resolve()
    if target.parent != root or not target.is_file():
        raise HTTPException(404)
    return FileResponse(target, media_type="model/gltf-binary", headers={"Cache-Control": "public, max-age=86400"})


def _prefs() -> dict:
    mem = state["memory"]
    return {"verbosity": int(mem.get("verbosity") or 3), "flirt": mem.get("flirt") == "1",
            "levels": [{"value": int(k), "name": v[0]} for k, v in VERBOSITY.items()]}


@app.get("/v1/prefs", dependencies=[Depends(auth)])
async def prefs() -> dict:
    """Le scelte fatte nelle impostazioni: quanto parla Jarvis, e se può flirtare."""
    return _prefs()


@app.put("/v1/prefs", dependencies=[Depends(auth)])
async def prefs_set(body: PrefsIn) -> dict:
    if body.verbosity is not None:
        if str(body.verbosity) not in VERBOSITY:
            raise HTTPException(400, "valore non valido")
        state["memory"].set("verbosity", str(body.verbosity))
    if body.flirt is not None:
        state["memory"].set("flirt", "1" if body.flirt else "0")
        log.info("flirt mode: %s", "accesa" if body.flirt else "spenta")
        state["brain"].bus.publish({"type": "ui", "flirt_avatar": _avatar_on(), "avatar_v": _avatar_ver()})
    return _prefs()


@app.get("/v1/costs", dependencies=[Depends(auth)])
async def costs_data(days: int = 14) -> dict:
    return await asyncio.to_thread(state["extras"].costs_data, days)


@app.get("/diary", include_in_schema=False)
async def diary_page() -> FileResponse:
    return FileResponse(Path(__file__).parent / "ui" / "diary.html", headers={"Cache-Control": "no-cache"})


@app.get("/v1/diary", dependencies=[Depends(auth)])
async def diary_list(hours: float = 72) -> list[dict]:
    return await asyncio.to_thread(state["extras"].diary_rows, max(1.0, min(hours, 24 * 60)), 1500)


@app.get("/memory", include_in_schema=False)
async def memory_page() -> FileResponse:
    return FileResponse(Path(__file__).parent / "ui" / "memory.html", headers={"Cache-Control": "no-cache"})


@app.get("/map", include_in_schema=False)
async def map_page() -> FileResponse:
    return FileResponse(Path(__file__).parent / "ui" / "map.html", headers={"Cache-Control": "no-cache"})


@app.get("/v1/memory/graph", dependencies=[Depends(auth)])
async def memory_graph() -> dict:
    """La mappa dei ricordi: nodi (ricordi, fili aperti, momenti) e collegamenti per vicinanza di significato."""
    f = state["bg"].friend
    extra = [{"id": f"t{t['id']}", "kind": "thread", "text": t["text"], "at": t["since"]} for t in f.threads()]
    extra += [{"id": f"s{m['id']}", "kind": "moment", "text": m["text"], "at": m["at"]} for m in f.moments()]
    return await asyncio.to_thread(state["memory"].graph, extra)


@app.get("/v1/memory", dependencies=[Depends(auth)])
async def memory_list() -> list[dict]:
    return await asyncio.to_thread(state["memory"].list, None, 2000)


class MemoryIn(BaseModel):
    text: str


# ---------- WhatsApp: ponte in sola lettura ----------


class WaPair(BaseModel):
    phone: str


class WaChats(BaseModel):
    chats: list[str]


class WaUnlink(BaseModel):
    forget: bool = False


# ---------- Gmail: il collegamento con l'accesso Google ----------
google = GoogleLink(settings.data_dir, settings.public_url or "")


class GoogleClient(BaseModel):
    client_id: str
    client_secret: str


class GoogleStart(BaseModel):
    back: str = ""


class GoogleUnlink(BaseModel):
    address: str


def _back(value: str) -> str:
    """La pagina a cui tornare dopo un login fatto altrove: solo un indirizzo semplice, senza percorso."""
    return value if re.fullmatch(r"https?://[\w.\-]+(:\d+)?", value) else ""


@app.get("/v1/google", dependencies=[Depends(auth)])
async def google_get() -> dict:
    mail = state["brain"].tools.mail
    boxes = mail.boxes()
    errors = await asyncio.gather(*(asyncio.to_thread(b.check) for b in boxes.values()))  # permesso tolto, password cambiata
    return {"client": bool(google.client()), "redirect": google.redirect, "accounts": [{**row, "error": e[:200]} for row, e in zip(mail.listing(), errors)]}


@app.get("/v1/mail/learn", dependencies=[Depends(auth)])
async def mail_learn_get() -> dict:
    s = state["sent"]
    return {"boxes": list(s.boxes()), "last": s.last, "progress": s.progress}


@app.post("/v1/mail/learn", dependencies=[Depends(auth)])
async def mail_learn() -> dict:
    """Legge la posta inviata con il modello di casa e ne ricava ricordi. Va avanti da sola."""
    if not state["sent"].boxes():
        raise HTTPException(400, "Serve almeno una casella collegata con il login Google.")
    return state["sent"].start()


class ImapIn(BaseModel):
    address: str
    password: str
    host: str = ""


@app.post("/v1/mail/imap", dependencies=[Depends(auth)])
async def imap_add(body: ImapIn) -> dict:
    """Una casella con indirizzo e password: prima si prova l'accesso, poi si mette da parte."""
    try:
        address = await asyncio.to_thread(state["brain"].tools.mail.add_imap, body.address, body.password, body.host)
    except (ValueError, RuntimeError) as err:
        raise HTTPException(400, str(err)) from None
    log.info("una casella IMAP collegata dalla pagina delle impostazioni")
    return {"ok": True, "address": address}


@app.post("/v1/mail/imap/unlink", dependencies=[Depends(auth)])
async def imap_unlink(body: GoogleUnlink) -> dict:
    if not state["brain"].tools.mail.remove_imap(body.address):
        raise HTTPException(404, "casella non collegata")
    return {"ok": True}


@app.put("/v1/google/client", dependencies=[Depends(auth)])
async def google_client(body: GoogleClient) -> dict:
    try:
        google.set_client(body.client_id, body.client_secret)
    except ValueError as err:
        raise HTTPException(400, str(err)) from None
    return {"ok": True}


@app.post("/v1/google/start", dependencies=[Depends(auth)])
async def google_start(body: GoogleStart) -> dict:
    try:
        return {"url": google.start(_back(body.back))}
    except ValueError as err:
        raise HTTPException(400, str(err)) from None


def _google_page(title: str, text: str, back: str, where: str = "posta") -> HTMLResponse:
    import html

    link = f'<p><a style="color:#9db4ff" href="{html.escape(back)}/settings#{where}">Torna alle impostazioni</a></p>' if back else "<p>Puoi chiudere questa scheda e tornare a Jarvis.</p>"
    return HTMLResponse(
        '<!doctype html><html lang="it"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Jarvis</title>'
        '<body style="font:17px system-ui;margin:3em auto;max-width:34em;padding:0 1.2em;background:#0b0d12;color:#e8eaf0">'
        f'<h1 style="font-size:22px">{html.escape(title)}</h1><p>{html.escape(text)}</p>{link}</body></html>',
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@app.get("/v1/google/callback")
async def google_callback(state_: str = Query("", alias="state"), code: str = "", error: str = "") -> Response:
    """Qui Google riporta il browser. Niente token: vale solo per una richiesta partita dalle impostazioni
    negli ultimi dieci minuti (lo `state`, usabile una volta)."""
    pending = google.take(state_)
    if not pending:
        return _google_page("Collegamento scaduto", "Riparti dal bottone «Collega Gmail» nelle impostazioni.", "")
    verifier, back = pending
    if error or not code:
        return _google_page("Gmail non collegata", "Hai annullato l'accesso." if error == "access_denied" else f"Google ha risposto: {error[:80] or 'nessun codice'}.", back)
    try:
        await asyncio.to_thread(google.finish, code[:600], verifier)
    except Exception as err:  # noqa: BLE001
        log.warning("collegamento Gmail non riuscito: %s", err)
        return _google_page("Gmail non collegata", str(err)[:300], back)
    state["brain"].tools.mail.reset()
    log.info("una casella Gmail collegata dalla pagina delle impostazioni")
    return RedirectResponse(f"{back}/settings#posta", 303) if back else _google_page("Gmail collegata", "Jarvis ora può leggere la posta e, se hai dato il permesso, inviare dopo il tuo sì.", "")


@app.post("/v1/google/unlink", dependencies=[Depends(auth)])
async def google_unlink(body: GoogleUnlink) -> dict:
    if not await asyncio.to_thread(google.unlink, body.address):
        raise HTTPException(404, "casella non collegata")
    state["brain"].tools.mail.reset()
    log.info("una casella Gmail scollegata")
    return {"ok": True}


@app.get("/v1/whatsapp", dependencies=[Depends(auth)])
async def whatsapp_get() -> dict:
    c = state["chats"]
    return {**await c.status(), "chats": c.listing(), "last": c.last, "progress": c.progress, "keep_days": 120}


@app.post("/v1/whatsapp/pair", dependencies=[Depends(auth)])
async def whatsapp_pair(body: WaPair) -> dict:
    try:
        return await state["chats"].pair(body.phone)
    except RuntimeError as err:
        raise HTTPException(400, str(err)) from None


@app.put("/v1/whatsapp/chats", dependencies=[Depends(auth)])
async def whatsapp_chats(body: WaChats) -> dict:
    return {"chosen": state["chats"].choose(body.chats)}


@app.post("/v1/whatsapp/learn", dependencies=[Depends(auth)])
async def whatsapp_learn() -> dict:
    return state["chats"].start()


@app.post("/v1/whatsapp/unlink", dependencies=[Depends(auth)])
async def whatsapp_unlink(body: WaUnlink) -> dict:
    try:
        return await state["chats"].unlink(body.forget)
    except RuntimeError as err:
        raise HTTPException(400, str(err)) from None


@app.put("/v1/memory/{memory_id}", dependencies=[Depends(auth)])
async def memory_edit(memory_id: int, body: MemoryIn) -> dict:
    """Corregge un ricordo: resta dello stesso tipo, e vale come detto di persona (una deduzione non lo sovrascrive)."""
    memory, text = state["memory"], body.text.strip()[:2000]
    old = next((m for m in await asyncio.to_thread(memory.list, None, 5000) if m["id"] == memory_id), None)
    if not old or not text:
        raise HTTPException(404 if not old else 400, "ricordo non trovato" if not old else "manca il testo")
    await asyncio.to_thread(memory.delete, memory_id)
    return {"id": await asyncio.to_thread(memory.add, text, old["kind"], "said")}


@app.delete("/v1/memory/{memory_id}", dependencies=[Depends(auth)])
async def memory_delete(memory_id: int) -> dict:
    if not await asyncio.to_thread(state["memory"].delete, memory_id):
        raise HTTPException(404, "ricordo non trovato")
    return {"ok": True}


@app.get("/v1/friend", dependencies=[Depends(auth)])
async def friend_get() -> dict:
    """Il ritratto che Jarvis ha di lui e i fili aperti: per la pagina Memoria."""
    f = state["bg"].friend
    text, at = f.portrait()
    t = state["house"].trends
    return {"portrait": text, "at": at, "threads": f.threads(), "moments": f.moments(), "lately": t.lately(), "known": t.known(),
            "places": [{"id": p["id"], "text": t.describe(p).split("] ", 1)[-1], "visits": len(p["visits"])} for p in t.places()]}


@app.put("/v1/friend/portrait", dependencies=[Depends(auth)])
async def friend_portrait(body: MemoryIn) -> dict:
    state["bg"].friend.set_portrait(body.text)
    return {"ok": True}


@app.post("/v1/friend/reflect", dependencies=[Depends(auth)])
async def friend_reflect() -> dict:
    """Riscrive adesso ritratto e fili (di solito succede ogni notte)."""
    return await state["bg"].friend.reflect()


@app.post("/v1/friend/tidy", dependencies=[Depends(auth)])
async def friend_tidy() -> dict:
    """Rimette in ordine i ricordi adesso (di solito succede ogni notte)."""
    f = state["bg"].friend
    return {**await f.tidy(), "faded": await f.fade()}


@app.delete("/v1/friend/moments/{moment_id}", dependencies=[Depends(auth)])
async def friend_moment_delete(moment_id: int) -> dict:
    if not state["bg"].friend.remove_moment(moment_id):
        raise HTTPException(404, "momento non trovato")
    return {"ok": True}


@app.delete("/v1/friend/places/{place_id}", dependencies=[Depends(auth)])
async def friend_place_delete(place_id: int) -> dict:
    if not state["house"].trends.forget(place_id):
        raise HTTPException(404, "posto non trovato")
    return {"ok": True}


@app.delete("/v1/friend/threads/{thread_id}", dependencies=[Depends(auth)])
async def friend_thread_delete(thread_id: int) -> dict:
    if not state["bg"].friend.remove(thread_id):
        raise HTTPException(404, "filo non trovato")
    return {"ok": True}


@app.get("/settings", include_in_schema=False)
async def settings_page() -> FileResponse:
    return FileResponse(Path(__file__).parent / "ui" / "settings.html")


class McpAdd(BaseModel):
    name: str
    url: str
    auth: str = "auto"  # auto (libero oppure accesso nel browser) | bearer | basic
    user: str = ""
    secret: str = ""
    back: str = ""


class McpCallback(BaseModel):
    url: str


class McpOff(BaseModel):
    off: list[str]


def _mcp_entry(name: str) -> None:
    if name not in state["mcp"].entries:
        raise HTTPException(404, "server MCP sconosciuto")


MCP_REGISTRY = "https://registry.modelcontextprotocol.io/v0/servers"  # l'elenco pubblico dei server MCP: si cerca lì, niente lista fissa


@app.get("/v1/mcp/catalog", dependencies=[Depends(auth)])
async def mcp_catalog(q: str = Query(min_length=2, max_length=40)) -> dict:
    """Cerca un servizio nell'elenco pubblico dei server MCP: tornano solo quelli che si collegano con un indirizzo (non quelli da installare)."""
    try:
        async with net_session(15) as http, http.get(MCP_REGISTRY, params={"search": q.strip(), "limit": "60"}) as resp:
            if resp.status != 200:
                raise HTTPException(502, f"l'elenco dei servizi non risponde ({resp.status})")
            data = await resp.json()
    except (aiohttp.ClientError, TimeoutError):
        raise HTTPException(502, "l'elenco dei servizi non risponde") from None
    found: dict[str, dict] = {}
    for item in data.get("servers") or []:
        srv = item.get("server") or item
        meta = (item.get("_meta") or {}).get("io.modelcontextprotocol.registry/official") or {}
        if meta.get("status", "active") != "active":
            continue
        for remote in srv.get("remotes") or []:
            url = str(remote.get("url") or "")
            if remote.get("type") not in ("streamable-http", "sse") or not url.startswith("https://") or "{" in url:
                continue
            key = any(h.get("isRequired") for h in remote.get("headers") or [])
            space, _, last = str(srv.get("name") or "").lower().rpartition("/")
            short = re.sub(r"[^a-z0-9]", "", re.sub(r"mcp|server", "", last))[:20] or re.sub(r"[^a-z0-9]", "", space.rsplit(".", 1)[-1])[:20] or "servizio"
            found[str(srv.get("name"))] = {"name": short, "title": str(srv.get("title") or short.capitalize())[:60], "by": space[:60],
                                           "about": str(srv.get("description") or "")[:200], "url": url, "key": key}  # l'ultima versione vince
            break
    return {"servers": sorted(found.values(), key=lambda x: (x["key"], x["title"].lower()))[:20]}


@app.get("/v1/mcp", dependencies=[Depends(auth)])
async def mcp_list() -> dict:
    return {"servers": state["mcp"].public()}


@app.post("/v1/mcp", dependencies=[Depends(auth)])
async def mcp_add(body: McpAdd) -> dict:
    name, url = body.name.strip().lower(), body.url.strip()
    if not re.fullmatch(r"[a-z0-9]{1,20}", name):
        raise HTTPException(422, "nome: solo lettere minuscole e cifre, massimo 20")
    if not re.match(r"https?://[^\s/]+", url):
        raise HTTPException(422, "indirizzo non valido: deve iniziare con https://")
    headers = None
    if body.auth in ("bearer", "basic"):
        if not body.secret.strip() or (body.auth == "basic" and not body.user.strip()):
            raise HTTPException(422, "manca il token" if body.auth == "bearer" else "mancano utente o token")
        headers = {"Authorization": "Bearer " + body.secret.strip()} if body.auth == "bearer" else {
            "Authorization": "Basic " + base64.b64encode(f"{body.user.strip()}:{body.secret.strip()}".encode()).decode()
        }
    state["mcp"].add(name, url, headers, _back(body.back))
    return {"ok": True}


@app.get("/v1/mcp/callback")
async def mcp_return(request: Request, state_: str = Query("", alias="state"), code: str = "", error: str = "") -> Response:
    """Qui un servizio riporta il browser dopo il login. Niente token: vale solo per un collegamento
    partito dalle impostazioni e ancora in attesa (lo `state`, usabile una volta)."""
    entry = state["mcp"].returned(state_)
    if not entry:
        return _google_page("Collegamento scaduto", "Riparti dal bottone nelle impostazioni.", "", "servizi")
    back = entry.back
    if error or not code:
        state["mcp"].remove(entry.name)
        return _google_page("Servizio non collegato", "Hai annullato l'accesso." if error == "access_denied" else f"Il servizio ha risposto: {error[:80] or 'nessun codice'}.", back, "servizi")
    try:
        state["mcp"].finish(entry.name, str(request.url))
    except ValueError as err:
        return _google_page("Servizio non collegato", str(err)[:300], back, "servizi")
    log.info("servizio %s: login fatto dalla pagina delle impostazioni", entry.name)
    return RedirectResponse(f"{back}/settings#servizi", 303) if back else _google_page("Login fatto", "Jarvis sta finendo il collegamento.", "", "servizi")


@app.post("/v1/mcp/{name}/callback", dependencies=[Depends(auth)])
async def mcp_callback(name: str, body: McpCallback) -> dict:
    _mcp_entry(name)
    try:
        state["mcp"].finish(name, body.url)
    except ValueError as err:
        raise HTTPException(422, str(err)) from None
    return {"ok": True}


@app.post("/v1/mcp/{name}/tools", dependencies=[Depends(auth)])
async def mcp_tools(name: str, body: McpOff) -> dict:
    _mcp_entry(name)
    state["mcp"].set_off(name, body.off)
    return {"ok": True}


@app.post("/v1/mcp/{name}/reconnect", dependencies=[Depends(auth)])
async def mcp_reconnect(name: str) -> dict:
    _mcp_entry(name)
    state["mcp"].reconnect(name)
    return {"ok": True}


@app.delete("/v1/mcp/{name}", dependencies=[Depends(auth)])
async def mcp_remove(name: str) -> dict:
    _mcp_entry(name)
    state["mcp"].remove(name)
    return {"ok": True}


@app.get("/v1/memories", dependencies=[Depends(auth)])
async def memories(kind: str | None = None, q: str | None = None) -> list[dict]:
    mem: Memory = state["memory"]
    return mem.search(q, k=20, min_score=0.0) if q else mem.list(kind, 200)


@app.delete("/v1/memories/{memory_id}", dependencies=[Depends(auth)])
async def forget(memory_id: int) -> dict:
    return {"deleted": state["memory"].delete(memory_id)}


@app.post("/v1/habits/learn", dependencies=[Depends(auth)])
async def learn() -> dict:
    return {"habits": await state["bg"].learn_habits()}


@app.post("/v1/proactive/tick", dependencies=[Depends(auth)])
async def tick(force: bool = False) -> dict:
    return {"result": await state["bg"].proactive_tick("richiesta manuale", force=force)}


# Quel che serve per installare la pagina sul telefono come app.
_APP_FILES = {
    "manifest.webmanifest": "application/manifest+json",
    "icon-192.png": "image/png",
    "icon-512.png": "image/png",
    "apple-touch-icon.png": "image/png",
    "cast-keepalive.js": "text/javascript",  # tiene sveglio il Nest Hub quando la pagina è castata
    "avatar.js": "text/javascript",  # il personaggio 3D della flirt mode, caricato solo quando serve
}


@app.get("/{name}", include_in_schema=False)
async def app_file(name: str) -> FileResponse:
    if name not in _APP_FILES:
        raise HTTPException(404)
    # avatar.js cambia spesso con il personaggio: senza no-cache il browser tiene la copia vecchia
    headers = {"Cache-Control": "no-cache"} if name.endswith(".js") else None
    return FileResponse(Path(__file__).parent / "ui" / name, media_type=_APP_FILES[name], headers=headers)
