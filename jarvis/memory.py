"""Memoria a lungo termine: SQLite + embedding locali (RAG) + log eventi di casa per le abitudini.

Tipi di ricordo (kind):
  profile  - fatti stabili sulla persona (gusti, famiglia, lavoro, preferenze)
  fact     - informazioni utili da ricordare (promemoria, decisioni, cose dette)
  habit    - abitudini dedotte dagli eventi di casa (rigenerate ogni notte)
  episode  - riassunto di una conversazione passata
"""

from __future__ import annotations  # il metodo `list` oscura il builtin nelle annotazioni

import sqlite3
import threading
import time
from pathlib import Path

import numpy as np

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    created REAL NOT NULL,
    updated REAL NOT NULL,
    embedding BLOB NOT NULL
);
CREATE INDEX IF NOT EXISTS memories_kind ON memories(kind);
CREATE TABLE IF NOT EXISTS events (
    ts REAL NOT NULL,
    entity_id TEXT NOT NULL,
    old TEXT,
    new TEXT
);
CREATE INDEX IF NOT EXISTS events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Memory:
    def __init__(self, data_dir: str, embed_model: str, cache_dir: str = "") -> None:
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(Path(data_dir) / "jarvis.db", check_same_thread=False)
        self._db.executescript(SCHEMA)
        # Da dove viene un ricordo: "said" = l'ha detto la persona; "inferred" = dedotto (riassunti, stime,
        # conclusioni di Jarvis); "observed" = schema statistico sugli eventi di casa. Vuoto (ricordi vecchi)
        # vale come dedotto: non si può più sapere.
        if "source" not in [c[1] for c in self._db.execute("PRAGMA table_info(memories)")]:
            self._db.execute("ALTER TABLE memories ADD COLUMN source TEXT NOT NULL DEFAULT ''")
            self._db.commit()
        self._lock = threading.Lock()
        self._embed_lock = threading.Lock()
        self._embed_model = embed_model
        self._cache_dir = cache_dir or str(Path(data_dir) / "models")
        self.ready = False  # True quando il modello di embedding è caricato
        self._embedder = None

    # ---------- Embedding ----------

    def _embed(self, text: str) -> np.ndarray:
        with self._embed_lock:  # un solo caricamento del modello e un'inferenza alla volta
            if self._embedder is None:
                from fastembed import TextEmbedding

                self._embedder = TextEmbedding(self._embed_model, cache_dir=self._cache_dir)
                self.ready = True
            vec = np.asarray(next(iter(self._embedder.embed([text]))), dtype=np.float32)
        return vec / (np.linalg.norm(vec) or 1.0)

    def warmup(self) -> None:
        self._embed("ciao")

    # ---------- Ricordi ----------

    def add(self, text: str, kind: str = "fact", source: str = "") -> int:
        """Salva un ricordo; se ne esiste uno quasi identico dello stesso tipo lo aggiorna.

        Un ricordo detto dalla persona non viene declassato da una deduzione successiva sullo stesso tema."""
        text = text.strip()
        vec = self._embed(text)
        now = time.time()
        with self._lock:
            for mid, blob, old in self._db.execute("SELECT id, embedding, source FROM memories WHERE kind=?", (kind,)).fetchall():
                if float(np.frombuffer(blob, dtype=np.float32) @ vec) > 0.92:
                    if old == "said" and source != "said":
                        return mid  # resta ciò che ha detto lui
                    self._db.execute(
                        "UPDATE memories SET text=?, updated=?, embedding=?, source=? WHERE id=?",
                        (text, now, vec.tobytes(), source, mid),
                    )
                    self._db.commit()
                    return mid
            cur = self._db.execute(
                "INSERT INTO memories(kind, text, created, updated, embedding, source) VALUES (?,?,?,?,?,?)",
                (kind, text, now, now, vec.tobytes(), source),
            )
            self._db.commit()
            return int(cur.lastrowid)

    def search(self, query: str, k: int = 6, kinds: tuple[str, ...] | None = None, min_score: float = 0.3) -> list[dict]:
        vec = self._embed(query)
        sql, args = "SELECT id, kind, text, updated, embedding, source FROM memories", ()
        if kinds:
            sql += f" WHERE kind IN ({','.join('?' * len(kinds))})"
            args = kinds
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        scored = [
            {"id": r[0], "kind": r[1], "text": r[2], "updated": r[3], "source": r[5], "score": float(np.frombuffer(r[4], dtype=np.float32) @ vec)}
            for r in rows
        ]
        scored = [m for m in scored if m["score"] >= min_score]
        return sorted(scored, key=lambda m: m["score"], reverse=True)[:k]

    def list(self, kind: str | None = None, limit: int = 100) -> list[dict]:
        sql = "SELECT id, kind, text, updated, source FROM memories"
        args: tuple = ()
        if kind:
            sql += " WHERE kind=?"
            args = (kind,)
        sql += " ORDER BY updated DESC LIMIT ?"
        with self._lock:
            rows = self._db.execute(sql, (*args, limit)).fetchall()
        return [{"id": r[0], "kind": r[1], "text": r[2], "updated": r[3], "source": r[4]} for r in rows]

    def delete(self, memory_id: int) -> bool:
        with self._lock:
            cur = self._db.execute("DELETE FROM memories WHERE id=?", (memory_id,))
            self._db.commit()
            return cur.rowcount > 0

    def retire(self, ids: list[int]) -> int:
        """Mette da parte dei ricordi (tipo «old»): non entrano più nelle conversazioni, ma restano un po' nella pagina Memoria."""
        with self._lock:
            n = sum(self._db.execute("UPDATE memories SET kind='old', updated=? WHERE id=? AND kind!='old'", (time.time(), int(i))).rowcount for i in ids)
            self._db.execute("DELETE FROM memories WHERE kind='old' AND updated<?", (time.time() - 60 * 86400,))
            self._db.commit()
        return n

    def graph(self, extra: list[dict] | None = None, k: int = 5, min_score: float = 0.35) -> dict:
        """I ricordi come nodi e la loro vicinanza di significato come collegamenti (gli stessi con cui vengono ripescati).

        `extra` sono nodi in più (fili aperti, momenti): {id, kind, text, at}; vengono collegati allo stesso modo."""
        with self._lock:
            rows = self._db.execute("SELECT id, kind, text, updated, source, embedding FROM memories WHERE kind!='old' ORDER BY id").fetchall()
        nodes = [{"id": f"m{r[0]}", "kind": r[1], "text": r[2], "at": r[3], "source": r[4] or ""} for r in rows]
        vecs = [np.frombuffer(r[5], dtype=np.float32) for r in rows]
        for x in extra or []:
            nodes.append({"id": x["id"], "kind": x["kind"], "text": x["text"], "at": x.get("at", 0), "source": ""})
            vecs.append(self._embed(x["text"]))
        if len(nodes) < 2:
            return {"nodes": nodes, "edges": []}
        m = np.stack(vecs)
        sim = m @ m.T
        np.fill_diagonal(sim, 0)
        edges: dict[tuple[int, int], float] = {}
        for i in range(len(nodes)):
            for j in np.argsort(sim[i])[-k:]:
                if sim[i, j] >= min_score:
                    edges[(min(i, int(j)), max(i, int(j)))] = float(sim[i, j])
        return {"nodes": nodes, "edges": [{"a": nodes[a]["id"], "b": nodes[b]["id"], "w": round(w, 3)} for (a, b), w in edges.items()]}

    def first_ts(self) -> float:
        with self._lock:
            row = self._db.execute("SELECT MIN(created) FROM memories").fetchone()
        return float(row[0] or time.time())

    def replace_kind(self, kind: str, texts: list[str]) -> None:
        with self._lock:
            self._db.execute("DELETE FROM memories WHERE kind=?", (kind,))
            self._db.commit()
        for t in texts:
            self.add(t, kind, "observed" if kind == "habit" else "")

    # ---------- Eventi di casa ----------

    def log_event(self, entity_id: str, old: str | None, new: str | None) -> None:
        with self._lock:
            self._db.execute("INSERT INTO events VALUES (?,?,?,?)", (time.time(), entity_id, old, new))
            self._db.commit()

    def events_since(self, since_ts: float, limit: int = 100000) -> list[tuple]:
        with self._lock:
            return self._db.execute(
                "SELECT ts, entity_id, old, new FROM events WHERE ts>=? ORDER BY ts LIMIT ?", (since_ts, limit)
            ).fetchall()

    def prune_events(self, keep_days: int = 90) -> None:
        with self._lock:
            self._db.execute("DELETE FROM events WHERE ts<?", (time.time() - keep_days * 86400,))
            self._db.commit()

    # ---------- KV ----------

    def get(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, key: str, value: str) -> None:
        with self._lock:
            self._db.execute("INSERT INTO kv VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
            self._db.commit()
