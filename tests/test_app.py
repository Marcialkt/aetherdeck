"""The web server: pages, file API safety, login check and the live demo receiver over WebSocket."""
import asyncio
import json
import struct

import numpy as np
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


def test_nobody_gets_in_if_the_owner_is_unknown(monkeypatch):
    monkeypatch.setattr(sp, "NOAUTH", False)
    monkeypatch.setattr(sp, "owner_logins", lambda: set())  # Tailscale stopped or not installed
    monkeypatch.setattr(sp.MGR, "allowed", set())

    async def go(c):
        r = await c.get("/", headers={"Tailscale-User-Login": "anyone@example.com"})
        assert r.status == 403
    run(with_client(go))


def test_other_web_sites_cannot_use_the_panel_without_login():
    async def go(c):
        for path in ("/ws", "/term"):
            r = await c.get(path, headers={"Upgrade": "websocket", "Origin": "https://evil.example"})
            assert r.status == 403, path
        r = await c.post("/api/tool/lsusb", headers={"Origin": "https://evil.example"})
        assert r.status == 403
        r = await c.get("/", headers={"Host": "evil.example:8091"})  # DNS rebinding
        assert r.status == 403
    run(with_client(go))


def test_two_starts_at_once_leave_one_receiver():
    async def go(c):
        await sp.MGR.start_job(sp.Receiver)
        jobs = await asyncio.gather(*(sp.MGR.start_job(sp.Receiver) for _ in range(3)))
        assert sum(j.is_alive() for j in jobs) == 1
        assert sp.MGR.rx() is jobs[-1]
    run(with_client(go))


def test_recordings_in_progress_cannot_be_deleted():
    async def go(c):
        rx = await sp.MGR.start_job(sp.Receiver)
        for _ in range(100):
            if rx.ar:
                break
            await asyncio.sleep(0.05)
        rx.start_wav()
        first = rx.wav["path"]
        assert (await c.delete(f"/api/files/{first.name}")).status == 409
        for _ in range(20):  # start and stop while the receiver is writing
            rx.start_wav()
            rx.stop_wav()
            await asyncio.sleep(0.01)
        assert rx.is_alive() and rx.error is None
        assert (await c.delete(f"/api/files/{first.name}")).status == 200
    run(with_client(go))


@pytest.mark.parametrize("n", [1000, 2048, 2049, 4096, 5999])
def test_sweep_signals_keep_their_frequency(n):
    frames = []

    class Mgr:
        thread_frame = staticmethod(frames.append)
    acc = np.full(n, -100, np.float32)
    k = int(n * 0.9)
    acc[k] = -20
    sp.emit_sweep(Mgr, acc, 100e6, 100e6 + n * 1e4, 3)
    span, center = struct.unpack_from("<fd", frames[0], 4)
    bins = np.frombuffer(frames[0][16:], np.uint8)
    f = center - span / 2 + (int(np.argmax(bins)) + 0.5) / len(bins) * span
    assert abs(f - (100e6 + (k + 0.5) * 1e4)) <= span / len(bins)


def test_demo_station_shows_its_rds_name():
    async def go(c):
        await sp.MGR.start_job(sp.Receiver)
        sp.MGR.st["mode"] = "WFM"
        sp.MGR.set_freq(100e6)
        sp.MGR.rx().push(mode="WFM")
        for _ in range(150):
            if (sp.MGR.rds or {}).get("rt"):
                break
            await asyncio.sleep(0.1)
        assert sp.MGR.rds["ps"] == "AETHER" and "synthetic" in sp.MGR.rds["rt"]
        sp.MGR.set_freq(100.35e6)  # another frequency: the name goes away
        await asyncio.sleep(0.5)
        assert sp.MGR.rds is None
    run(with_client(go))


def test_old_spanish_memory_names_are_updated(monkeypatch):
    f = sp.DATA / "settings-old.json"
    f.write_text(json.dumps({"bookmarks": [{"name": "Hidrogeno 1420", "freq": 1}, {"name": "Mine", "freq": 2}]}))
    monkeypatch.setattr(sp, "SETTINGS_FILE", f)
    assert [b["name"] for b in sp.Settings()["bookmarks"]] == ["Hydrogen line 1420", "Mine"]


def test_demo_sweep_finds_the_station():
    async def go(c):
        frames = []
        sp.MGR.broadcast_bytes = lambda data, audio=False: frames.append(data)
        try:
            job = await sp.MGR.start_job(sp.FastSweep, {"start": 98, "stop": 102, "bin": 10000})
            for _ in range(100):
                if any(f[0] == 3 for f in frames) or not job.is_alive():
                    break
                await asyncio.sleep(0.1)
        finally:
            del sp.MGR.broadcast_bytes
        assert job.error is None
        f = next(f for f in frames if f[0] == 3)
        span, center = struct.unpack_from("<fd", f, 4)
        bins = np.frombuffer(f[16:], np.uint8)
        freqs = center - span / 2 + (np.arange(len(bins)) + 0.5) / len(bins) * span
        at = lambda hz: bins[np.abs(freqs - hz) < 10e3].max()
        assert at(99.7e6) > at(98.7e6) + 20
    run(with_client(go))
