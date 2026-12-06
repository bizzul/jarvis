"""Canale eventi live: ciò che Jarvis sente, pensa e dice, per l'interfaccia grafica."""

import asyncio
import time


class Bus:
    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()

    def publish(self, event: dict) -> None:
        event.setdefault("t", time.time())  # quando è successo: chi lo riceve in ritardo non lo ripete come fosse di adesso
        for q in list(self._subs):
            if q.full():  # client lento: scarta il più vecchio
                q.get_nowait()
            q.put_nowait(event)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)
