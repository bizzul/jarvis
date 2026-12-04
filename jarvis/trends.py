"""Come sta ultimamente, capito dai sensori di casa: sonno, movimento, peso, battito, e i posti dove torna.

Tutto il calcolo resta in casa. I numeri di ogni giorno stanno nel database locale; dei posti si tengono solo
quelli dove torna, mai il percorso. Da qui escono poche frasi senza numeri né indirizzi («questa settimana dorme
meno del solito»): solo quelle entrano nel ritratto e nelle conversazioni.
"""

import json
import logging
import math
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger("jarvis.trends")

STAY_METERS = 150  # entro questa distanza è lo stesso posto
STAY_MINUTES = 20  # una sosta più corta non è una visita
DAYS = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]


def meters(a: tuple[float, float], b: tuple[float, float]) -> float:
    la1, lo1, la2, lo2 = (math.radians(v) for v in (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371000 * 2 * math.asin(math.sqrt(h))


def mean(xs: list[float]) -> float:
    return sum(xs) / len(xs)


class Trends:
    def __init__(self, house) -> None:
        self.s, self.ha, self.memory, self.brain = house.s, house.ha, house.memory, house.brain
        self._stay: dict | None = None  # la sosta in corso: solo in memoria, mai su disco
        self.ha.listeners.append(self._on_state)

    # ---------- I numeri di ogni giorno ----------

    def _day(self, day: str) -> dict:
        try:
            return json.loads(self.memory.get(f"body:{day}") or "{}")
        except ValueError:
            return {}

    def sample(self) -> None:
        """Ogni dieci minuti: i valori di oggi (il massimo per ciò che si accumula, l'ultimo per il resto)."""
        now = self.brain.now()
        day, rec, changed = f"{now:%Y-%m-%d}", None, False
        for key, (entity, how) in self.s.body_entities.items():
            st = self.ha.states.get(entity) or {}
            try:
                value = float(st.get("state"))
                fresh = datetime.fromisoformat(st.get("last_updated", "")).astimezone(now.tzinfo).date() == now.date()
            except (TypeError, ValueError):
                continue
            if not fresh or (how == "morning" and not 5 <= now.hour < 12):  # un valore di ieri non è di oggi; quelli della notte si leggono al mattino
                continue
            rec = self._day(day) if rec is None else rec
            new = max(rec.get(key, 0), value) if how == "max" else value
            if rec.get(key) != new:
                rec[key], changed = round(new, 2), True
        if changed:
            self.memory.set(f"body:{day}", json.dumps(rec))

    async def backfill(self) -> None:
        """La prima volta: i giorni passati che Home Assistant ricorda ancora, per avere subito un «solito»."""
        if self.memory.get("body:backfilled3") or not self.s.body_entities:
            return
        now = self.brain.now()
        start = (now - timedelta(days=12)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        how = {e: (k, h) for k, (e, h) in self.s.body_entities.items()}
        end = now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # senza la fine Home Assistant dà un giorno solo
        rows = json.loads(await self.ha.fetch(f"/api/history/period/{start}?end_time={end}&filter_entity_id={','.join(how)}&minimal_response&no_attributes"))
        days: dict[str, dict] = {}
        for series in rows:
            if not series or series[0].get("entity_id") not in how:
                continue
            key, kind = how[series[0]["entity_id"]]
            for row in series[1:]:  # la prima riga è lo stato all'inizio del periodo, non una misura di quel giorno
                try:
                    value, at = float(row["state"]), datetime.fromisoformat(row["last_changed"]).astimezone(now.tzinfo)
                except (KeyError, TypeError, ValueError):
                    continue
                if kind == "morning" and not 5 <= at.hour < 12:
                    continue
                rec = days.setdefault(f"{at:%Y-%m-%d}", {})
                rec[key] = round(max(rec.get(key, 0), value) if kind == "max" else value, 2)
        for day, rec in days.items():
            if day != f"{now:%Y-%m-%d}":
                keep = {k: v for k, v in self._day(day).items() if self.s.body_entities.get(k, ["", ""])[1] != "morning"}  # i valori della notte letti a fine giornata erano sbagliati
                self.memory.set(f"body:{day}", json.dumps({**rec, **keep}))
        self.memory.set("body:backfilled3", "1")
        log.info("tendenze: recuperati %d giorni dallo storico di Home Assistant", len(days))

    def _series(self, key: str, days: int = 35) -> list[tuple[int, float]]:
        """(giorni fa, valore) per i giorni in cui c'è il dato, dal più vecchio; oggi escluso perché non è finito."""
        now, out = self.brain.now(), []
        for d in range(days, 0, -1):
            day = f"{now - timedelta(days=d):%Y-%m-%d}"
            if key == "sleep":
                try:
                    v = self._day(day).get("sleep_score") or json.loads(self.memory.get(f"sleep:{day}") or "{}").get("punteggio")
                except ValueError:
                    v = None
            elif key == "goal":
                done, _, goal = (self.memory.get(f"exercise:{day}") or "").partition("/")
                v = (1.0 if float(done) >= float(goal or 30) else 0.0) if done else None
            else:
                v = self._day(day).get(key)
            if v is not None:
                out.append((d, float(v)))
        return out

    def _shift(self, key: str) -> float | None:
        """Quanto l'ultima settimana si scosta dalle tre prima, in proporzione. None se i dati non bastano."""
        rows = self._series(key)
        recent, base = [v for d, v in rows if d <= 7], [v for d, v in rows if 7 < d <= 28]
        if len(recent) < 4 or len(base) < 5 or not mean(base):
            return None
        return mean(recent) / mean(base) - 1

    def lately(self) -> list[str]:
        """Le frasi su come sta ultimamente: senza numeri, solo quando qualcosa si scosta davvero dal suo solito."""
        out = []
        if (x := self._shift("sleep")) is not None and abs(x) >= 0.08:
            out.append("Questa settimana dorme peggio del suo solito." if x < 0 else "Questa settimana dorme meglio del suo solito.")
        if (x := self._shift("slept_s")) is not None and abs(x) >= 0.1:
            out.append("Questa settimana dorme meno ore del suo solito." if x < 0 else "Questa settimana dorme più ore del suo solito.")
        if (x := self._shift("steps")) is not None and abs(x) >= 0.25:
            out.append("Questa settimana si muove molto meno del suo solito." if x < 0 else "Questa settimana cammina e si muove più del suo solito.")
        goals = self._series("goal", 14)
        week = [v for d, v in goals if d <= 7]
        if len(week) >= 5:
            if sum(week) >= len(week) - 1:
                out.append("Questa settimana ha raggiunto l'obiettivo di esercizio quasi ogni giorno.")
            elif not sum(week) and len(goals) >= 10 and sum(v for d, v in goals if d > 7):
                out.append("Non raggiunge l'obiettivo di esercizio da una settimana, mentre prima sì.")
        if (x := self._shift("rhr")) is not None and x >= 0.08:
            out.append("Il battito a riposo è più alto del suo solito da qualche giorno: può voler dire stanchezza, stress o un malanno in arrivo.")
        if (x := self._shift("hrv")) is not None and x <= -0.2:
            out.append("Il recupero notturno (variabilità del battito) è più basso del solito: sembra affaticato.")
        w = self._series("weight", 45)
        old, new = [v for d, v in w if d > 21], [v for d, v in w if d <= 10]
        if len(old) >= 2 and len(new) >= 2 and abs(mean(new) - mean(old)) >= 1.2:
            out.append("Nell'ultimo mese sta perdendo peso." if mean(new) < mean(old) else "Nell'ultimo mese ha preso peso.")
        return out

    def known(self) -> str:
        """Quanti giorni di dati ci sono, per chi guarda la pagina Memoria."""
        return ", ".join(f"{name} {len(self._series(key, 35))} giorni" for key, name in (("sleep", "sonno"), ("steps", "passi"), ("goal", "esercizio"), ("weight", "peso"), ("rhr", "battito a riposo")))

    # ---------- I posti dove torna ----------

    def places(self) -> list[dict]:
        try:
            return json.loads(self.memory.get("places") or "[]")
        except ValueError:
            return []

    def _save(self, rows: list[dict]) -> None:
        keep = [p for p in rows if len(p["visits"]) > 1 or p.get("label") or time.time() - p["visits"][-1][0] < 30 * 86400]  # un posto visto una volta sola, dopo un mese si dimentica
        self.memory.set("places", json.dumps(sorted(keep, key=lambda p: -len(p["visits"]))[:40]))

    async def _on_state(self, entity_id: str, old: dict | None, new: dict | None) -> None:
        if entity_id != self.s.person_entity or not new or not self.s.places_learn:
            return
        a, now = new.get("attributes", {}), time.time()
        if new.get("state") == "home" or "latitude" not in a:
            self._commit(now)
            return
        here = (float(a["latitude"]), float(a["longitude"]))
        if self._stay and meters(here, self._stay["at"]) <= STAY_METERS:
            self._stay["until"] = now
            return
        self._commit(now)
        self._stay = {"at": here, "since": now, "until": now}

    def _commit(self, now: float) -> None:
        """La sosta è finita: se è durata abbastanza diventa una visita a un posto (nuovo o già noto)."""
        stay, self._stay = self._stay, None
        if not stay or (minutes := (max(stay["until"], now if now - stay["until"] < 900 else stay["until"]) - stay["since"]) / 60) < STAY_MINUTES:
            return
        rows = self.places()
        place = next((p for p in rows if meters(stay["at"], (p["lat"], p["lon"])) <= STAY_METERS * 1.4), None)
        if not place:
            place = {"id": max((p["id"] for p in rows), default=0) + 1, "lat": round(stay["at"][0], 4), "lon": round(stay["at"][1], 4), "label": "", "visits": []}
            rows.append(place)
        place["visits"] = [*place["visits"], [int(stay["since"]), int(minutes)]][-20:]
        self._save(rows)
        log.info("tendenze: una sosta di %d minuti in un posto %s", minutes, "già noto" if len(place["visits"]) > 1 else "nuovo")

    def label(self, place_id: int, label: str) -> str:
        rows = self.places()
        place = next((p for p in rows if p["id"] == place_id), None)
        if not place:
            return "non trovo questo posto"
        place["label"] = " ".join(label.split())[:40]
        self._save(rows)
        return f"fatto: quel posto è «{place['label']}»"

    def forget(self, place_id: int) -> bool:
        rows = self.places()
        kept = [p for p in rows if p["id"] != place_id]
        self.memory.set("places", json.dumps(kept))
        return len(kept) != len(rows)

    def describe(self, p: dict) -> str:
        """Un posto in parole: quando ci va e per quanto, senza dire dov'è."""
        visits = [(datetime.fromtimestamp(ts), m) for ts, m in p["visits"]]
        days = sorted({v.weekday() for v, _ in visits}, key=lambda d: -sum(1 for v, _ in visits if v.weekday() == d))
        usual = [d for d in days if sum(1 for v, _ in visits if v.weekday() == d) >= max(2, len(visits) / 4)]
        when = "di solito " + " e ".join(("la " if d == 6 else "il ") + DAYS[d] for d in sorted(usual[:3])) if usual else "in giorni diversi"
        hour = sorted(v.hour for v, _ in visits)[len(visits) // 2]
        part = "di mattina" if hour < 12 else "di pomeriggio" if hour < 18 else "di sera"
        mins = sorted(m for _, m in visits)[len(visits) // 2]
        long = "meno di un'ora" if mins < 50 else "circa un'ora" if mins < 80 else "un paio d'ore" if mins < 170 else "mezza giornata" if mins < 420 else "tutto il giorno"
        ago = (datetime.now() - visits[-1][0]).days
        last = "oggi" if ago == 0 else "ieri" if ago == 1 else f"{ago} giorni fa" if ago < 14 else "da più di due settimane non ci va"
        name = p.get("label") or "un posto di cui non sai ancora il nome"
        return f"[posto {p['id']}] {name}: ci va {when}, {part}, per {long}; l'ultima volta {last}"

    def habits(self) -> list[str]:
        return [self.describe(p) for p in self.places() if len(p["visits"]) >= 3][:6]

    # ---------- Per il ritratto e per la conversazione ----------

    def context(self) -> str:
        lately, places = self.lately(), self.habits()
        if not (lately or places):
            return ""
        out = "Come sta ultimamente, capito dai sensori (calcolato in casa; a te arrivano solo queste frasi). Non recitarle e non citare i sensori: tienine conto come farebbe un amico attento, con tatto, e mai davanti ad altri.\n"
        out += "\n".join(f"- {x}" for x in lately)
        if places:
            out += ("\n" if lately else "") + "Posti dove torna (non sai dove sono, solo quando ci va; se uno non ha nome puoi chiederglielo una volta, quando viene naturale, e segnarlo con place_label):\n" + "\n".join(f"- {x}" for x in places)
        return out
