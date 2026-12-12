"""Sound on the TV speakers after the screen mode changes (#102).

The Pi's HDMI driver (vc4_hdmi) works out the audio clock it sends the TV (HDMI's N and CTS
values, from the pixel clock) only when the sound device is opened. A screen mode change
doesn't redo it. PipeWire keeps the device open as long as anything plays, so when Kodi
switches the TV from 1080p60 to 1080p23.976 for a film (videoplayer.adjustrefreshrate) and
back, the TV can be left with the audio clock of the other mode. Some TVs then show
"Unsupported audio signal" and stay silent until they're switched off or the sound device is
closed and opened again.

So couchd opens the TV's sound device again (AudioService.reopen) a moment after each time
the mode may have changed, while the sound is on the TV:

- Kodi starts or stops a video (its Player.OnAVStart and Player.OnStop notifications);
- Kodi comes up (its JSON-RPC answers once its screen is set up) or leaves the screen.

That's a fraction of a second of silence at those moments, none at other times.
"""

import asyncio
import contextlib
import logging

from couchd.audio import AudioService
from couchd.commands import CommandError
from couchd.kodi_rpc import KodiRpc, KodiRpcError
from couchd.services import Context, Service

log = logging.getLogger(__name__)

OUTPUT = "tv"
MODE_CHANGES = {"Player.OnAVStart": "a video started", "Player.OnStop": "a video stopped"}
# The mode change comes just before Player.OnAVStart and just after Player.OnStop, and the
# TV takes a moment to show the new mode; wait that long, and one reopen covers a burst.
SETTLE = 2.0
RETRY = 1.0  # Kodi's JSON-RPC comes up a few seconds after Kodi has the screen


class HdmiSoundService(Service):
    name = "hdmi_sound"

    def __init__(
        self,
        ctx: Context,
        sound: AudioService,
        rpc: KodiRpc | None,
        *,
        settle: float = SETTLE,
        retry: float = RETRY,
    ) -> None:
        self.ctx = ctx
        self.sound = sound
        self.rpc = rpc  # None: nothing to hear from Kodi (dev mode)
        self.settle = settle
        self.retry = retry
        self._watch: asyncio.Task | None = None
        self._listen: asyncio.Task | None = None
        self._pending: asyncio.TimerHandle | None = None
        self._reopening: set[asyncio.Task] = set()

    async def start(self) -> None:
        self._watch = asyncio.create_task(self._watch_apps())

    async def stop(self) -> None:
        if self._pending is not None:
            self._pending.cancel()
        tasks = [t for t in (self._watch, self._listen, *self._reopening) if t is not None]
        self._watch = self._listen = None
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def kodi_in_front(self) -> bool:
        apps = self.ctx.state.get("apps")
        front = apps.get("foreground")
        return any(a.get("id") == front and a.get("kind") == "kodi" for a in apps.get("list", ()))

    async def _watch_apps(self) -> None:
        in_front = False
        with self.ctx.bus.subscribe() as sub:
            while True:
                now = self.kodi_in_front()
                if now and not in_front:
                    if self.rpc is not None:
                        self._listen = asyncio.create_task(self._listen_to_kodi(self.rpc))
                elif in_front and not now:
                    if self._listen is not None:
                        self._listen.cancel()
                        self._listen = None
                    self.mode_may_have_changed("Plex closed")
                in_front = now
                async for message in sub:
                    data = message.get("data")
                    if message.get("type") == "state" and isinstance(data, dict) and "apps" in data:
                        break

    async def _listen_to_kodi(self, rpc: KodiRpc) -> None:
        up = False
        while True:
            try:
                await rpc.call("JSONRPC.Ping")
                if not up:
                    up = True
                    self.mode_may_have_changed("Plex opened")
                async with contextlib.aclosing(rpc.notifications()) as notes:
                    async for note in notes:
                        why = MODE_CHANGES.get(note.get("method", ""))
                        if why:
                            self.mode_may_have_changed(why)
            except KodiRpcError as e:
                log.debug("not hearing from Kodi", extra={"error": str(e)})
            await asyncio.sleep(self.retry)

    def mode_may_have_changed(self, why: str) -> None:
        """Open the TV's sound device again in `settle` seconds (once, for a burst)."""
        if self._pending is not None:
            self._pending.cancel()
        self._pending = asyncio.get_running_loop().call_later(self.settle, self._reopen_now, why)

    def _reopen_now(self, why: str) -> None:
        self._pending = None
        task = asyncio.create_task(self._reopen(why))
        self._reopening.add(task)
        task.add_done_callback(self._reopening.discard)

    async def _reopen(self, why: str) -> None:
        if self.ctx.state.get("audio").get("current") != OUTPUT:
            return  # the TV's device isn't in use; it's opened afresh when it is
        try:
            await self.sound.reopen(OUTPUT, why=why)
        except CommandError as e:
            log.warning("couldn't open the TV's sound again", extra={"error": str(e)})
