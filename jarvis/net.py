"""Sessioni HTTP con i certificati di certifi: non dipendono da quelli installati nel sistema."""

import ssl

import aiohttp
import certifi

_SSL = ssl.create_default_context(cafile=certifi.where())


def session(total: float) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=total),
        connector=aiohttp.TCPConnector(ssl=_SSL),
    )
