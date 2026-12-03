"""Finto ElevenLabs per provare la catena audio senza chiave: usa la voce `say` di macOS.
Avvio: .venv/bin/python tests/mock_tts.py  (porta 18999)"""
import asyncio, re, tempfile, os
from aiohttp import web

async def stream(request):
    text = re.sub(r"\[[^\]]{1,30}\]", "", (await request.json())["text"])
    out = tempfile.mktemp(suffix=".wav")
    proc = await asyncio.create_subprocess_exec("say", "-v", "Alice", "-o", out, "--data-format=LEI16@22050", text)
    await proc.wait()
    data = open(out, "rb").read(); os.unlink(out)
    return web.Response(body=data, content_type="audio/wav")

async def dialogue(request):
    """Finto WebSocket Text to Dialogue (formato messaggi della documentazione)."""
    import base64, json
    ws = web.WebSocketResponse(); await ws.prepare(request)
    text = ""
    async for msg in ws:
        data = json.loads(msg.data)
        for item in data.get("inputs", []):
            text += item["text"]
        if data.get("close_socket"):
            out = tempfile.mktemp(suffix=".wav")
            proc = await asyncio.create_subprocess_exec("say", "-v", "Alice", "-o", out, "--data-format=LEI16@22050", re.sub(r"\[[^\]]{1,30}\]", "", text))
            await proc.wait()
            audio = open(out, "rb").read(); os.unlink(out)
            half = len(audio) // 2
            await ws.send_json({"audio": base64.b64encode(audio[:half]).decode()})
            await ws.send_json({"audio": base64.b64encode(audio[half:]).decode(), "is_final": True})
            break
    await ws.close()
    return ws

app = web.Application()
app.add_routes([web.post("/v1/text-to-speech/{voice}/stream", stream), web.get("/v1/text-to-dialogue/stream-input", dialogue)])
web.run_app(app, port=18999, print=None)
