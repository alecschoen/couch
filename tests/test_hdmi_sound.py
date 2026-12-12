"""The TV's sound device is opened again after Kodi changes the screen mode (#102)."""

import asyncio

import pytest
from fake_kodi import FakeKodi

from couchd.audio import AudioService
from couchd.bus import EventBus
from couchd.commands import Commands
from couchd.fakes import FakeAudio
from couchd.hdmi_sound import HdmiSoundService
from couchd.kodi_rpc import KodiRpc
from couchd.services import Context
from couchd.state import LiveState, SavedState

APPS = [
    {"id": "launcher", "name": "Home", "kind": "launcher"},
    {"id": "plex", "name": "Plex", "kind": "kodi"},
]
SETTLE = 0.05


@pytest.fixture
async def ctx(tmp_path):
    bus = EventBus()
    ctx = Context(bus, LiveState(bus), SavedState(tmp_path / "state.json"), Commands())
    ctx.state.update("apps", {"list": APPS, "foreground": "launcher"})
    return ctx


@pytest.fixture
async def sound(ctx):
    service = AudioService(ctx, FakeAudio(speed=0))
    await service.start()
    yield service
    await service.stop()


@pytest.fixture
async def kodi():
    fake = FakeKodi()
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
async def hdmi(ctx, sound, kodi):
    service = HdmiSoundService(ctx, sound, KodiRpc(port=kodi.port), settle=SETTLE, retry=0.01)
    await service.start()
    yield service
    await service.stop()


async def until(condition):
    for _ in range(200):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out waiting")


async def open_plex(ctx, kodi, sound):
    ctx.state.update("apps", {"foreground": "plex"})
    await until(lambda: kodi.listeners() and sound.backend.reopened == ["tv"])  # Plex opened


async def test_opening_plex_and_each_video_start_and_stop_reopen_the_tv(ctx, sound, kodi, hdmi):
    await open_plex(ctx, kodi, sound)
    await kodi.notify("Player.OnAVStart")
    await until(lambda: len(sound.backend.reopened) == 2)
    await kodi.notify("Player.OnPause")  # no mode change
    await kodi.notify("Player.OnResume")
    await asyncio.sleep(SETTLE * 3)
    assert len(sound.backend.reopened) == 2
    await kodi.notify("Player.OnStop")
    await until(lambda: len(sound.backend.reopened) == 3)


async def test_a_burst_is_one_reopen(ctx, sound, kodi, hdmi):
    await open_plex(ctx, kodi, sound)
    await kodi.notify("Player.OnStop")  # one episode ends, the next starts
    await kodi.notify("Player.OnAVStart")
    await until(lambda: len(sound.backend.reopened) == 2)
    await asyncio.sleep(SETTLE * 3)
    assert len(sound.backend.reopened) == 2


async def test_leaving_plex_reopens_the_tv_and_stops_listening(ctx, sound, kodi, hdmi):
    await open_plex(ctx, kodi, sound)
    ctx.state.update("apps", {"foreground": "launcher"})
    await until(lambda: len(sound.backend.reopened) == 2 and not kodi.listeners())


async def test_nothing_while_the_sound_is_elsewhere(ctx, sound, kodi, hdmi):
    await sound.choose("jack")
    ctx.state.update("apps", {"foreground": "plex"})
    await until(kodi.listeners)
    await kodi.notify("Player.OnAVStart")
    await asyncio.sleep(SETTLE * 3)
    assert sound.backend.reopened == []


async def test_kodi_that_is_not_up_yet_is_tried_again(ctx, sound):
    late = FakeKodi()
    await late.start()
    port = late.port
    await late.stop()  # nothing on the port yet
    service = HdmiSoundService(ctx, sound, KodiRpc(port=port), settle=SETTLE, retry=0.01)
    await service.start()
    try:
        ctx.state.update("apps", {"foreground": "plex"})
        await asyncio.sleep(SETTLE * 3)
        assert sound.backend.reopened == []
        server = await asyncio.start_server(late._client, "127.0.0.1", port)
        try:
            await until(lambda: sound.backend.reopened == ["tv"])
        finally:
            server.close()
            for writer in list(late._writers):
                writer.close()
    finally:
        await service.stop()


async def test_without_kodi_rpc_leaving_plex_still_reopens(ctx, sound):
    service = HdmiSoundService(ctx, sound, None, settle=SETTLE)
    await service.start()
    try:
        ctx.state.update("apps", {"foreground": "plex"})
        await asyncio.sleep(SETTLE)
        ctx.state.update("apps", {"foreground": "launcher"})
        await until(lambda: sound.backend.reopened == ["tv"])
    finally:
        await service.stop()
