"""The web server: pages, file API safety, login check and the live demo receiver over WebSocket."""
import asyncio
import json
import struct

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import sdrpanel as sp


def run(coro):
    return asyncio.run(coro)


async def with_client(fn):
    client = TestClient(TestServer(sp.make_app()))
    await client.start_server()
    try:
        return await fn(client)
    finally:
        await sp.MGR.stop_job()
        await client.close()


def test_safe_name_blocks_path_tricks():
    for bad in ("../etc/passwd", ".hidden", "a/b", "", "x" * 200):
        with pytest.raises(web.HTTPBadRequest):
            sp.safe_name(bad)
    assert sp.safe_name("audio_100000000Hz_WFM.wav").name == "audio_100000000Hz_WFM.wav"


def test_settings_merge_keeps_defaults(monkeypatch):
    f = sp.DATA / "settings-test.json"
    f.write_text(json.dumps({"bw": {"NFM": 6250}, "squelch": -80}))
    monkeypatch.setattr(sp, "SETTINGS_FILE", f)
    s = sp.Settings()
    assert s["bw"]["NFM"] == 6250
    assert s["bw"]["WFM"] == sp.DEFAULTS["bw"]["WFM"]  # untouched default survives
    assert s["squelch"] == -80
    s["fps"] = 10
    s.save()
    assert json.loads(f.read_text())["fps"] == 10


def test_index_and_static_are_served():
    async def go(c):
        r = await c.get("/")
        assert r.status == 200 and "AetherDeck" in await r.text()
        r = await c.get("/static/app.js")
        assert r.status == 200
        r = await c.get("/api/files")
        assert r.status == 200 and isinstance(await r.json(), list)
        r = await c.get("/api/files/..%2Fsdrpanel.py")
        assert r.status in (400, 404)
    run(with_client(go))


def test_login_required_without_noauth(monkeypatch):
    monkeypatch.setattr(sp, "NOAUTH", False)
    monkeypatch.setattr(sp.MGR, "allowed", {"owner@example.com"})

    async def go(c):
        assert (await c.get("/")).status == 403
        r = await c.get("/", headers={"Tailscale-User-Login": "someone-else@example.com"})
        assert r.status == 403
        r = await c.get("/", headers={"Tailscale-User-Login": "owner@example.com"})
        assert r.status == 200
        r = await c.post("/api/tool/lsusb", headers={"Tailscale-User-Login": "owner@example.com",
                                                     "Origin": "https://evil.example"})
        assert r.status == 403  # cross-site requests are refused
    run(with_client(go))


def test_demo_receiver_streams_spectrum_and_audio():
    async def go(c):
        ws = await c.ws_connect("/ws")
        await ws.send_json({"cmd": "hello"})
        await ws.send_json({"cmd": "audio", "on": True})
        got = {"state": False, "spectrum": False, "audio": False, "caps": False}
        loop = asyncio.get_running_loop()
        end = loop.time() + 15
        while not all(got.values()) and loop.time() < end:
            msg = await ws.receive(timeout=end - loop.time())
            if msg.type.name == "TEXT":
                m = json.loads(msg.data)
                if m.get("t") == "state":
                    got["state"] = True
                elif m.get("t") == "caps":
                    got["caps"] = True
            elif msg.type.name == "BINARY":
                kind = msg.data[0]
                if kind == 1:
                    fs, center = struct.unpack_from("<fd", msg.data, 4)
                    assert fs > 0 and center > 0
                    got["spectrum"] = True
                elif kind == 2:
                    got["audio"] = True
        await ws.send_json({"cmd": "freq", "value": 100_250_000})
        await ws.close()
        assert all(got.values()), got
        assert sp.MGR.st["freq"] == 100_250_000
    run(with_client(go))
