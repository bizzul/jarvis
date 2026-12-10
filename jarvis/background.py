"""Lavori in background: archiviazione conversazioni, apprendimento abitudini, proattività."""

import asyncio
import json
import logging
import time
from collections import Counter
from datetime import datetime, timedelta

from .brain import Brain, steps, transcript
from .config import Settings
from .ha import HomeAssistant
from .memory import Memory
from .tools import PROACTIVE_TOOLS, ToolBox

log = logging.getLogger("jarvis.background")

# Sensori che giustificano un avviso immediato, a qualsiasi ora.
SAFETY = {"smoke": "fumo", "gas": "una fuga di gas", "carbon_monoxide": "monossido di carbonio", "moisture": "una perdita d'acqua"}
OPENINGS = {"door", "window", "garage_door", "opening"}

ARCHIVE_SCHEMA = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "profile": {"type": "array", "items": {"type": "string"}},
        "how": {"type": "array", "items": {"type": "string"}},
        "facts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"text": {"type": "string"}, "said": {"type": "boolean"}},
                "required": ["text", "said"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "profile", "facts", "how"],
    "additionalProperties": False,
}
PROPOSAL_SCHEMA = {
    "type": "object",
    "properties": {"habit": {"type": "string"}, "question": {"type": "string"}},
    "required": ["habit", "question"],
    "additionalProperties": False,
}
HABITS_SCHEMA = {
    "type": "object",
    "properties": {"habits": {"type": "array", "items": {"type": "string"}}},
    "required": ["habits"],
    "additionalProperties": False,
}


class Background:
    def __init__(self, settings: Settings, ha: HomeAssistant, memory: Memory, brain: Brain, tools: ToolBox) -> None:
        self.s, self.ha, self.memory, self.brain, self.tools = settings, ha, memory, brain, tools
        self._tasks: list[asyncio.Task] = []
        self._spoken_today: list[tuple[float, str]] = []
        self._open: dict[str, float] = {}  # porte e finestre aperte: da quando
        self._told: set[str] = set()  # motivi già segnalati (impegni, aperture, allarmi)
        self._alarms: dict[str, float] = {}
        brain.on_session_end = self.archive_session
        from .friend import Friend

        self.friend = brain.friend = tools.friend = Friend(self)  # il ritratto di lui e i fili aperti
        tools.on_speak = self._speak
        ha.listeners.append(self._on_state)
        ha.event_listeners.append(self._on_event)
        self.routines = None  # Routines: aggiunge i fatti utili al buongiorno e al rientro
        self._last_satellite: tuple[str, float] = ("", 0.0)  # lo speaker a cui si è parlato per ultimo, e quando

    def start(self) -> None:
        self._tasks = [asyncio.create_task(self._habits_loop()), asyncio.create_task(self._proactive_loop()), asyncio.create_task(self._archive_loop())]

    def stop(self) -> None:
        for t in self._tasks:
            t.cancel()

    # ---------- Eventi di casa ----------

    async def _on_state(self, entity_id: str, old: dict | None, new: dict | None) -> None:
        domain = entity_id.split(".", 1)[0]
        if not old or not new or old["state"] == new["state"]:
            return
        if new["state"] in ("unavailable", "unknown") or old["state"] in ("unavailable", "unknown"):
            return
        name = new["attributes"].get("friendly_name", entity_id)
        if domain == "assist_satellite":  # uno speaker ascolta / elabora / parla: il display lo segue
            if new["state"] == "listening":
                self._last_satellite = (entity_id, time.time())
            self.brain.bus.publish({"type": "satellite", "state": new["state"], "room": self.ha.entity_area.get(entity_id, "")})
        if domain == "binary_sensor":
            kind = new["attributes"].get("device_class")
            if kind in SAFETY and new["state"] == "on":
                asyncio.create_task(self._alarm(entity_id, name, SAFETY[kind]))
            elif kind in OPENINGS and entity_id not in self.ha.ignore:
                if new["state"] == "on":
                    self._open[entity_id] = time.time()
                else:
                    self._open.pop(entity_id, None)
                    self._told.discard(f"open:{entity_id}")
        if domain not in self.s.tracked or self._noise(entity_id, domain, old, new):
            return
        self.memory.log_event(entity_id, old["state"], new["state"])
        if domain == "person" and new["state"] == "home":
            asyncio.create_task(self._delayed_tick(90, f"{name} è appena rientrato a casa"))
        now = self.brain.now()
        if self.s.quiet_end_hour <= now.hour < self.s.quiet_end_hour + 3 and self.memory.get("briefing_day") != f"{now:%Y-%m-%d}":
            self.memory.set("briefing_day", f"{now:%Y-%m-%d}")
            asyncio.create_task(self._delayed_tick(60, "prima attività in casa della mattina: se in agenda o nel meteo di oggi c'è qualcosa che merita, dillo in un breve buongiorno"))

    async def _alarm(self, entity_id: str, name: str, what: str) -> None:
        """Pericolo: avviso diretto, senza passare dal modello e senza limiti di orario."""
        if not self.s.proactive or time.time() - self._alarms.get(entity_id, 0) < 1800:
            return
        self._alarms[entity_id] = time.time()
        log.warning("allarme: %s (%s)", name, what)
        try:
            await self._speak(f"Attenzione: il sensore {name} segnala {what}.", False)
        except Exception:  # noqa: BLE001
            log.exception("avviso di allarme fallito")

    async def _delayed_tick(self, delay: float, reason: str) -> None:
        await asyncio.sleep(delay)
        if self.routines:
            reason += await self.routines.facts(reason)
        await self.proactive_tick(reason)

    def _noise(self, entity_id: str, domain: str, old: dict, new: dict) -> bool:
        """Cambi di stato che non dicono nulla sulle abitudini di chi vive in casa."""
        if "linus_dashboard" in entity_id or "entity_id" in new.get("attributes", {}):
            return True  # riepiloghi e gruppi: ripetono le entità vere
        if entity_id in self.ha.voice_players:
            return True  # è Jarvis che parla dallo speaker, non musica
        # Un display che passa da fermo a in pausa è una pagina tenuta aperta, non qualcuno che ascolta.
        return domain == "media_player" and "playing" not in (old["state"], new["state"])

    # ---------- Archiviazione conversazioni ----------

    async def flush(self) -> None:
        """Archivia subito la conversazione in corso (a pausa lunga o prima di spegnersi)."""
        sess = self.brain.session
        async with sess.lock:
            old, sess.messages = sess.messages, []
        if old:
            await self.archive_session(old)

    async def _archive_loop(self) -> None:
        """La conversazione si archivia quando resta ferma, senza aspettare il messaggio successivo."""
        while True:
            await asyncio.sleep(60)
            sess = self.brain.session
            if sess.messages and time.time() - sess.last_active > self.s.session_gap_minutes * 60:
                try:
                    await self.flush()
                except Exception:  # noqa: BLE001
                    log.exception("archiviazione a riposo fallita")

    async def archive_session(self, messages: list) -> None:
        """A sessione chiusa: riassunto episodico + fatti duraturi nella memoria."""
        text = transcript(messages)
        if len(text) < 80:
            return
        learn, done = self.tools.skills is None or self.tools.skills.on("learn"), steps(messages)
        used = f"<strumenti_usati>\n{done}\n</strumenti_usati>\n\n" if learn and done else ""
        try:
            data = await self.brain.ask_json(
                f"Questa è una conversazione vocale appena conclusa tra {self.s.user_name} e Jarvis, il suo "
                f"assistente di casa ({self.brain.now():%d/%m/%Y %H:%M}).\n\n<conversazione>\n{text}\n</conversazione>\n\n{used}"
                "Prepara ciò che Jarvis deve ricordare in futuro:\n"
                "- summary: due o tre frasi, con la data, su cosa si è parlato, a che punto è rimasto il "
                "ragionamento e cosa resta aperto. Distingui ciò che ha detto lui da ciò che ha stimato o proposto "
                "Jarvis («Jarvis ha stimato...», «ha chiesto...»): una domanda non è una decisione.\n"
                f"- profile: fatti stabili sulla persona che {self.s.user_name} ha detto di sé in modo esplicito (gusti, "
                "relazioni, lavoro, salute, preferenze sulla casa). Frasi complete e autosufficienti. Niente che sia "
                "solo dedotto dal suo comportamento o detto da Jarvis. Vuoto se non c'è nulla di nuovo.\n"
                "- facts: informazioni puntuali utili più avanti (decisioni, impegni con data, cose da fare), ognuna "
                f"con said: true solo se l'ha affermato {self.s.user_name} con parole sue; false se è una deduzione. "
                "Non sono fatti da ricordare: le risposte, i calcoli e le stime di Jarvis (tempi di viaggio, orari di "
                "partenza, meteo, stato della casa), le domande e le ipotesi («quanto ci vuole per...», «e se "
                "andassi...»), ciò che vale solo per oggi. Chiedere quanto ci vuole per arrivare in un posto non "
                "significa avere un appuntamento lì. Nel dubbio lascia fuori. Vuoto se non c'è nulla.\n"
                "- how: come si fa una cosa, da riusare la prossima volta. Solo in tre casi: Jarvis ha dovuto fare più tentativi prima di "
                f"riuscire (si vede dagli errori negli strumenti usati), oppure {self.s.user_name} lo ha corretto sul modo in cui l'ha fatta, oppure "
                "gli ha spiegato come vuole che sia fatta. Ognuna è una ricetta autosufficiente che inizia con «Per …:» e dice la strada che ha "
                "funzionato, con gli strumenti e le entità esatte, e l'errore da non ripetere. Niente per un comando riuscito al primo colpo, "
                "niente che riguardi solo oggi. Quasi sempre è vuoto"
                + ("." if learn else ": qui lascialo sempre vuoto.") + "\n"
                "Non includere comandi di routine alla casa.",
                ARCHIVE_SCHEMA,
            )
        except Exception:  # noqa: BLE001
            log.exception("archiviazione sessione fallita")
            return
        await asyncio.to_thread(self.memory.add, data["summary"], "episode", "inferred")
        for t in data["profile"]:
            await asyncio.to_thread(self.memory.add, t, "profile", "said")
        for f in data["facts"]:
            await asyncio.to_thread(self.memory.add, f["text"], "fact", "said" if f["said"] else "inferred")
        hows = data.get("how", []) if learn else []
        for h in hows[:3]:
            await asyncio.to_thread(self.memory.add, h, "how", "inferred")
        self._learned()
        log.info("sessione archiviata: %d profile, %d fact, %d how", len(data["profile"]), len(data["facts"]), len(hows))

    def _learned(self) -> None:
        if self.tools.skills is not None:
            n = len(self.memory.list("how", 500))
            self.tools.skills.status["learn"] = "Nessuna procedura imparata finora." if not n else "1 procedura imparata." if n == 1 else f"{n} procedure imparate."

    # ---------- Abitudini ----------

    def _event_stats(self) -> str:
        """Riassume gli eventi: per entità e transizione, quante volte per fascia (feriale/weekend, ora)."""
        tz = self.brain.now().tzinfo
        counts: Counter = Counter()
        for ts, entity_id, _old, new in self.memory.events_since(time.time() - self.s.habits_days * 86400):
            dt = datetime.fromtimestamp(ts, tz)
            counts[(entity_id, new, "weekend" if dt.weekday() >= 5 else "feriale", dt.hour)] += 1
        rows = [
            f"{e} -> {new} | {day} | ore {hour:02d} | {n} volte"
            for (e, new, day, hour), n in sorted(counts.items(), key=lambda kv: -kv[1])
            if n >= 3
        ]
        return "\n".join(rows[:400])

    async def learn_habits(self) -> int:
        stats = self._event_stats()
        if not stats:
            return 0
        names = "\n".join(
            self.ha.describe(e) for e in sorted({r.split(" -> ")[0] for r in stats.splitlines()}) if e in self.ha.states
        )
        data = await self.brain.ask_json(
            f"Sono gli eventi della casa di {self.s.user_name} negli ultimi {self.s.habits_days} giorni, aggregati "
            "per entità, nuovo stato, tipo di giorno e ora.\n\n"
            f"<eventi>\n{stats}\n</eventi>\n\n<entità>\n{names}\n</entità>\n\n"
            "Deduci le abitudini reali e ricorrenti della persona (orari di sveglia e rientro, routine serali, "
            "uso di luci, clima, musica e tv, differenze tra feriali e weekend). Ogni abitudine è una frase "
            "completa in italiano con orari indicativi, scritta per un assistente che vuole anticipare i "
            "bisogni. Riporta solo schemi sostenuti dai dati; ignora rumore e automazioni evidenti. Massimo venti.",
            HABITS_SCHEMA,
        )
        await asyncio.to_thread(self.memory.replace_kind, "habit", data["habits"])
        self.memory.prune_events()
        log.info("abitudini aggiornate: %d", len(data["habits"]))
        return len(data["habits"])

    async def propose_routine(self) -> str:
        """Sceglie un'abitudine molto regolare e chiede se farla diventare una routine automatica. Una alla volta."""
        habits = [m["text"] for m in self.memory.list("habit", 25)]
        done = json.loads(self.memory.get("habits_proposed") or "[]")
        if not habits:
            return "nessuna abitudine osservata"
        data = await self.brain.ask_json(
            f"Sono le abitudini di {self.s.user_name} osservate in casa:\n" + "\n".join(f"- {h}" for h in habits) + "\n\n"
            "Già proposte in passato (non riproporle, nemmeno con altre parole):\n" + ("\n".join(f"- {h}" for h in done) or "nessuna") + "\n\n"
            "Scegline al massimo una che sia un gesto semplice e ripetuto alla stessa ora (accendere o spegnere luci, tende, "
            "clima, musica) e che un'automazione a orario farebbe bene al posto suo. In «habit» riportala; in «question» scrivi "
            f"la domanda da fargli a voce, una frase sola e naturale, tipo: «{self.s.user_name}, ho notato che ogni sera verso le "
            "22:30 spegni le luci del soggiorno: vuoi che lo faccia io ogni giorno a quell'ora?». Se nessuna è adatta, lascia "
            "entrambi i campi vuoti.",
            PROPOSAL_SCHEMA,
        )
        if not data["habit"].strip() or not data["question"].strip():
            return "nessuna abitudine adatta"
        self.memory.set("habits_proposed", json.dumps([*done, data["habit"]][-40:]))
        await self._speak(data["question"].strip(), True)
        return data["question"].strip()

    async def _habits_loop(self) -> None:
        while True:
            await asyncio.sleep(1800)
            now = self.brain.now()
            today = f"{now:%Y-%m-%d}"
            if now.hour == self.s.habits_hour and self.memory.get("habits_day") != today:
                self.memory.set("habits_day", today)
                try:
                    await self.learn_habits()
                except Exception:  # noqa: BLE001
                    log.exception("apprendimento abitudini fallito")
                try:  # prima le chat, così il riordino e il ritratto di stanotte ne tengono conto
                    if getattr(self, "chats", None):
                        await self.chats.learn()
                    if getattr(self, "sent", None):
                        await self.sent.learn()
                except Exception:  # noqa: BLE001
                    log.exception("lettura delle chat fallita")
                await self.friend.nightly()

    # ---------- Proattività ----------

    def _satellites(self, one: bool) -> list[str]:
        """Da quali speaker parlare di propria iniziativa: quello usato negli ultimi minuti; altrimenti tutti
        quelli accesi per un annuncio, uno solo (il predefinito) se poi deve ascoltare la risposta."""
        up = [e for e, s in self.ha.states.items() if e.startswith("assist_satellite.") and s["state"] not in ("unavailable", "unknown")]
        last, when = self._last_satellite
        if last in up and time.time() - when < 15 * 60:
            return [last]
        if one or not up:
            return [self.s.default_satellite if self.s.default_satellite in up or not up else up[0]]
        return up

    async def _on_event(self, event_type: str, data: dict) -> None:
        """Un'automazione di casa ha fatto dire qualcosa a Jarvis: lo mostrano le pagine e lui se ne ricorda."""
        message = str(data.get("message") or "").strip()
        if event_type == "jarvis_said" and message:
            self.brain.session.notes.append(message)
            self.brain.bus.publish({"type": "say", "text": message})

    async def _speak(self, message: str, expects_reply: bool, on: str = "") -> None:
        service = "start_conversation" if expects_reply else "announce"
        key = "start_message" if expects_reply else "message"
        where = [on] if on and self.ha.states.get(on, {}).get("state") not in (None, "unavailable", "unknown") else self._satellites(one=expects_reply)
        # Il servizio torna solo ad annuncio finito: le pagine lo mostrano mentre lo dice, non dopo.
        show = asyncio.get_running_loop().call_later(1.0, self.brain.bus.publish, {"type": "say", "text": message})
        try:
            await self.ha.call_service("assist_satellite", service, {"entity_id": where, key: message})
        except BaseException:
            show.cancel()  # non è partito: se cade subito, niente testo senza voce
            raise
        self._spoken_today.append((time.time(), message))
        self.brain.session.notes.append(message)

    def _may_speak(self, priority: bool = False) -> str | None:
        """None se può parlare, altrimenti il motivo per cui deve tacere."""
        now = self.brain.now()
        q0, q1 = self.s.quiet_start_hour, self.s.quiet_end_hour
        if (q0 > q1 and (now.hour >= q0 or now.hour < q1)) or (q0 <= q1 and q0 <= now.hour < q1):
            return "ore di silenzio"
        if not priority and self.ha.states.get(self.s.guests_entity, {}).get("state") == "on":
            return "ci sono ospiti"
        day_start = now.replace(hour=0, minute=0, second=0).timestamp()
        self._spoken_today = [x for x in self._spoken_today if x[0] >= day_start]
        if not priority and len(self._spoken_today) >= self.s.proactive_max_per_day:
            return "limite giornaliero raggiunto"
        if not priority and self._spoken_today and time.time() - self._spoken_today[-1][0] < self.s.proactive_min_gap_minutes * 60:
            return "ha parlato da poco"
        if time.time() - self.brain.session.last_active < 300:
            return "conversazione in corso"
        if not any(s["state"] == "home" for e, s in self.ha.states.items() if e.startswith("person.")):
            return "nessuno in casa"
        return None

    async def _agenda(self) -> list[str]:
        """Impegni delle prossime 24 ore, da tutti i calendari di Home Assistant."""
        calendars = [e for e in self.ha.states if e.startswith("calendar.")]
        if not calendars:
            return []
        now = self.brain.now()
        try:
            data = await self.ha.service_response(
                "calendar", "get_events",
                {"entity_id": calendars, "start_date_time": now.isoformat(), "end_date_time": (now + timedelta(hours=24)).isoformat()},
            )
        except Exception as err:  # noqa: BLE001
            log.warning("agenda non disponibile: %s", err)
            return []
        rows = []
        for cal, body in data.items():
            for ev in body.get("events", []):
                where = f" ({ev['location']})" if ev.get("location") else ""
                rows.append((str(ev.get("start")), f"{ev.get('start')} {ev.get('summary')}{where} [{cal.split('.', 1)[1]}]"))
        return [r for _, r in sorted(rows)][:25]

    async def proactive_tick(self, reason: str = "controllo periodico", force: bool = False, priority: bool = False) -> str:
        if not self.s.proactive and not force:
            return "proattività disattivata"
        if not self.ha.connected:
            return "HA non connesso"
        if (why := self._may_speak(priority)) and not force:
            return why
        now = self.brain.now()
        recent = [
            f"{datetime.fromtimestamp(ts, now.tzinfo):%H:%M} {self.ha.describe(e).split(' | ')[1] or e}: {old} -> {new}"
            for ts, e, old, new in self.memory.events_since(time.time() - 3600)[-40:]
        ]
        people = [self.ha.describe(e) for e in self.ha.states if e.startswith("person.")]
        weather = [self.ha.describe(e) for e in self.ha.states if e.startswith("weather.")][:2]
        habits = [m["text"] for m in self.memory.list("habit", 25)]
        todo = [f"({'detto da lui' if m['source'] == 'said' else 'dedotto, non confermato'}, {datetime.fromtimestamp(m['updated'], now.tzinfo):%d/%m}) {m['text']}"
                for m in self.memory.list("fact", 15)]
        said = [f"{datetime.fromtimestamp(ts, now.tzinfo):%H:%M} {m}" for ts, m in self._spoken_today]
        agenda = await self._agenda()
        prompt = (
            f"<contesto>\nOra: {now:%A %d %B %Y, %H:%M}\nMotivo del controllo: {reason}\n"
            f"Persone:\n" + "\n".join(people) + "\nMeteo:\n" + "\n".join(weather) + "\n"
            "Eventi dell'ultima ora:\n" + ("\n".join(recent) or "nessuno") + "\n"
            "Agenda delle prossime 24 ore:\n" + ("\n".join(agenda) or "nessun impegno") + "\n"
            "Abitudini osservate (cosa fa di solito, non cosa farà oggi):\n" + ("\n".join(habits) or "ancora nessuna") + "\n"
            "Appunti dalla memoria (non sono l'agenda: un impegno è certo solo se sta nell'agenda qui sopra o se "
            "l'appunto è «detto da lui»; quelli «dedotti» non vanno mai annunciati come impegni):\n" + ("\n".join(todo) or "nessuno") + "\n"
            "Già detto oggi di tua iniziativa:\n" + ("\n".join(said) or "niente") + "\n</contesto>\n\n"
            f"Questo non è un messaggio di {self.s.user_name}: ti sei attivato per il motivo indicato sopra. "
            "Guarda il contesto, verifica con gli strumenti ciò che serve e decidi se c'è qualcosa "
            f"che {self.s.user_name} vorrebbe davvero sentirsi dire adesso: un consiglio utile, un impegno che "
            "si avvicina, qualcosa di anomalo o dimenticato, un'abitudine che puoi anticipare. Se sì, dillo "
            "con speak in una o due frasi. Se no, non parlare: il silenzio è la scelta giusta la maggior parte "
            "delle volte, e ripetere cose già dette oggi è peggio che tacere. Chiudi con una riga che spiega "
            "la decisione."
        )
        messages = [{"role": "user", "content": prompt}]
        out = "".join([d async for d in self.brain.run(messages, PROACTIVE_TOOLS, self.s.bg_model, self.s.bg_effort)])
        log.info("proattivo (%s): %s", reason, out.strip()[:200])
        return out.strip()

    async def _watch(self) -> None:
        """Controlli locali, senza modello: cerca un motivo valido per attivarsi."""
        now = self.brain.now()
        for entity_id, state in list(self.ha.states.items()):
            if not entity_id.startswith("calendar."):
                continue
            a = state["attributes"]
            if a.get("all_day") or not a.get("start_time"):
                continue
            try:
                start = datetime.strptime(a["start_time"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=now.tzinfo)
            except ValueError:
                continue
            minutes = (start - now).total_seconds() / 60
            key = f"cal:{entity_id}:{a['start_time']}:{a.get('message')}"
            if 0 < minutes <= self.s.calendar_lead_minutes and key not in self._told:
                self._told.add(key)
                where = f", luogo: {a['location']}" if a.get("location") else ""
                await self.proactive_tick(
                    f"tra {round(minutes)} minuti inizia l'impegno «{a.get('message')}» (calendario {a.get('friendly_name', entity_id)}{where})",
                    priority=True,
                )
        for entity_id, since in list(self._open.items()):
            key = f"open:{entity_id}"
            if self.ha.stale(entity_id):  # l'auto dorme: quel finestrino "aperto" è un valore vecchio
                continue
            if time.time() - since > self.s.open_alert_minutes * 60 and key not in self._told:
                self._told.add(key)
                name = self.ha.states.get(entity_id, {}).get("attributes", {}).get("friendly_name", entity_id)
                await self.proactive_tick(f"{name} risulta aperta da {round((time.time() - since) / 60)} minuti")

    async def _proactive_loop(self) -> None:
        last_periodic = time.time()
        while True:
            await asyncio.sleep(60)
            if not self.s.proactive or not self.ha.connected:
                continue
            try:
                await self._watch()
                every = self.s.proactive_interval_minutes * 60
                if every and time.time() - last_periodic >= every:
                    last_periodic = time.time()
                    await self.proactive_tick()
            except Exception:  # noqa: BLE001
                log.exception("controllo proattivo fallito")
