"""Where the sound goes: one place that picks the output, and moves it when that changes.

The rule is simple, and re-applied whenever the backend reports a change:

1. the output the user last picked (saved across reboots), if it's around;
2. otherwise the TV;
3. otherwise whatever is playing now, or the first output there is.

So a Bluetooth speaker that drops out sends sound back to the TV, and when it comes back
the sound goes back to it.

Volume is remembered per output and put back whenever sound moves to it, at boot too. For
VOLUME_SETTLE after that, a change couchd didn't make is the sound system still setting
up (at boot, WirePlumber and ALSA can set the jack's level after couchd has, and a
Bluetooth speaker reports its own level once it's connected), so couchd puts the saved
volume back. After that, a change couchd didn't make is someone's (a speaker's own
buttons, pactl) and becomes the remembered volume. Both are logged with their numbers.

Every change of output, whatever caused it, gets one "Sound now on X" toast. A change the
user made is announced at once. One that just happened is announced once it has held for
ANNOUNCE_DELAY: the TV's HDMI sink vanishes for under a second whenever the TV switches to
our input, and that blip shouldn't produce two toasts. The Red button cycles through the
outputs that are available.

Every volume or mute change couchd makes goes out as a `volume_changed` message, saying
what caused it (`source`: "tv_remote", "command" or "limit"), for the volume panel (#18).
The TV remote's volume buttons reach here through couchd/tv_volume.py.

The real backend is `couchd/pipewire.py`; the dev-mode fake is in `couchd/fakes.py`.
"""

import asyncio
import contextlib
import logging
from dataclasses import asdict
from typing import Any

from couchd.backends import AudioBackend, BackendError, Output
from couchd.commands import CommandError, arg
from couchd.services import Context, Service

log = logging.getLogger(__name__)

SAVED_OUTPUT = "audio.output"
SAVED_VOLUMES = "audio.volumes"
FALLBACK = "tv"
VOLUME_LIMIT = "audio.volume_limit"  # a setting (couchd/settings.py)
CYCLE_KEY = "red"
ANNOUNCE_DELAY = 1.5
VOLUME_STEP = 2  # one press of a volume button
VOLUME_SETTLE = 15.0  # seconds after an output gets its volume back, see above
VOLUME_PUT_BACKS = 5  # at most this many in that time: don't fight something forever


class AudioService(Service):
    """Live state section `audio`: outputs, current output id, volume (0-100), muted."""

    name = "audio"

    def __init__(self, ctx: Context, backend: AudioBackend) -> None:
        self.ctx = ctx
        self.backend = backend
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        # The output last announced with a toast. None until the first one is settled at
        # startup, which isn't announced (nobody needs "Sound now on TV" at every boot).
        self._announced: str | None = None
        self._announcing: tuple[str, asyncio.Task] | None = None  # a delayed toast
        self._volume_for: str | None = None  # output whose saved volume was last applied
        self._volume_settles = 0.0  # loop time until which other changes get put back
        self._put_backs = 0
        self._gave_up: tuple | None = None  # (target, outputs) a switch failed for
        self._unwatch = None

    async def start(self) -> None:
        await self.backend.start()
        self.backend.on_change(self._on_change)
        self._sync()
        await self.reconcile()
        commands = self.ctx.commands
        commands.add("audio.set_output", self._set_output)
        commands.add("audio.cycle_output", self._cycle_output)
        commands.add("audio.set_volume", self._set_volume)
        commands.add("audio.set_muted", self._set_muted)
        commands.add("audio.step_volume", self._step_volume)
        commands.add("audio.toggle_muted", self._toggle_muted)
        commands.add("audio.reopen", self._reopen)
        self._unwatch = self.ctx.settings.on_change(self._setting_changed)
        self._tasks = [
            asyncio.create_task(self._reconcile_loop()),
            asyncio.create_task(self._watch_keys()),
        ]

    async def stop(self) -> None:
        self.ctx.commands.remove_prefix("audio.")
        if self._unwatch is not None:
            self._unwatch()
        tasks, self._tasks = self._tasks, []
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._cancel_announcement()
        await self.backend.stop()

    # --- keeping state and the output in line ----------------------------------------------

    def _on_change(self) -> None:
        self._sync()
        self._wake.set()

    def _sync(self) -> None:
        self.ctx.state.update(
            "audio",
            {
                "outputs": [asdict(o) for o in self.backend.outputs()],
                "current": self.backend.current(),
                "volume": self.backend.volume(),
                "muted": self.backend.muted(),
            },
        )

    async def _reconcile_loop(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            try:
                await self.reconcile()
            except Exception:
                log.exception("couldn't settle the audio output")

    async def reconcile(self, *, chosen: bool = False) -> None:
        """Put sound where the rule says, with that output's volume, and announce it:
        at once if the user `chosen` it, else once it has held for ANNOUNCE_DELAY."""
        async with self._lock:
            outputs = self.backend.outputs()
            if not outputs:
                self._announced = None  # PipeWire went away; its return isn't news
                self._volume_for = None
                return
            target = self._target(outputs)
            if target is not None and target != self.backend.current():
                await self._switch(target, outputs)
            current = self.backend.current()
            if current is None:
                return
            await self._apply_saved_volume(current)
            self._announce(current, now=chosen)

    def _target(self, outputs: list[Output]) -> str | None:
        available = [o.id for o in outputs if o.available]
        for candidate in (self.ctx.saved.get(SAVED_OUTPUT), FALLBACK, self.backend.current()):
            if candidate in available:
                return candidate
        return available[0] if available else None

    async def _switch(self, target: str, outputs: list[Output]) -> None:
        # If a switch didn't take, don't retry it on every change event until the set of
        # outputs changes, or one stuck sink would have us calling PipeWire in a loop.
        attempt = (target, tuple(outputs))
        if attempt == self._gave_up:
            return
        try:
            await self.backend.set_output(target)
        except BackendError as e:
            log.warning("couldn't switch output", extra={"output": target, "error": str(e)})
        if self.backend.current() == target:
            self._gave_up = None
        else:
            self._gave_up = attempt

    async def _apply_saved_volume(self, current: str) -> None:
        """Give `current` its saved volume when sound moves there, and keep it that way."""
        now = asyncio.get_running_loop().time()
        if current != self._volume_for:
            self._volume_for = current
            self._volume_settles = now + VOLUME_SETTLE
            self._put_backs = 0
            await self._restore_volume(current, why="output")
            return
        saved = self._saved_volume(current)
        volume = self.backend.volume()
        if saved is None or volume == saved:
            if saved is None and now >= self._volume_settles:
                self._remember_volume(current, volume)
            return
        if now < self._volume_settles and self._put_backs < VOLUME_PUT_BACKS:
            self._put_backs += 1
            log.info(
                "volume changed while the output was settling, putting it back",
                extra={"output": current, "volume": volume, "saved": saved},
            )
            await self._restore_volume(current, why="settling")
        elif now >= self._volume_settles:
            log.info(
                "volume changed outside couchd, remembering it",
                extra={"output": current, "volume": volume, "saved": saved},
            )
            if volume > self._limit():
                await self.set_volume(self._limit(), source="limit")
            else:
                self._remember_volume(current, volume)

    def _saved_volume(self, output_id: str) -> int | None:
        saved = (self.ctx.saved.get(SAVED_VOLUMES) or {}).get(output_id)
        return min(saved, self._limit()) if isinstance(saved, int) else None

    def _remember_volume(self, output_id: str, volume: int) -> None:
        volumes = dict(self.ctx.saved.get(SAVED_VOLUMES) or {})
        volumes[output_id] = volume
        self.ctx.saved.set(SAVED_VOLUMES, volumes)

    async def _restore_volume(self, current: str, *, why: str) -> None:
        saved = self._saved_volume(current)
        if saved is None or saved == self.backend.volume():
            return
        try:
            await self.backend.set_volume(saved)
        except BackendError as e:
            log.warning("couldn't restore volume", extra={"output": current, "error": str(e)})
            return
        log.info("volume restored", extra={"output": current, "volume": saved, "why": why})

    def _announce(self, current: str, *, now: bool) -> None:
        if current == self._announced:
            self._cancel_announcement()  # it came back before anyone was told it left
            return
        if self._announced is None:
            self._announced = current
            return
        if now:
            self._cancel_announcement()
            self._toast(current)
        elif self._announcing is None or self._announcing[0] != current:
            self._cancel_announcement()
            self._announcing = (current, asyncio.create_task(self._announce_later(current)))

    async def _announce_later(self, output_id: str) -> None:
        await asyncio.sleep(ANNOUNCE_DELAY)
        self._announcing = None
        if self.backend.current() == output_id != self._announced:
            self._toast(output_id)

    def _cancel_announcement(self) -> None:
        if self._announcing is not None:
            self._announcing[1].cancel()
            self._announcing = None

    def _toast(self, output_id: str) -> None:
        self._announced = output_id
        output = self._output(output_id)
        if output is not None:
            self.ctx.bus.toast(f"Sound now on {output.name}", icon="speaker")

    def _output(self, output_id: str) -> Output | None:
        return next((o for o in self.backend.outputs() if o.id == output_id), None)

    # --- the Red button ------------------------------------------------------------------

    async def _watch_keys(self) -> None:
        while True:
            with self.ctx.bus.subscribe() as sub:
                async for message in sub:
                    data = message.get("data")
                    if (
                        message.get("type") == "key"
                        and isinstance(data, dict)
                        and data.get("key") == CYCLE_KEY
                        and not data.get("repeat")
                        and not data.get("raw")  # a screen has the keys (remote.raw_keys)
                    ):
                        await self._cycle_from_remote()

    async def _cycle_from_remote(self) -> None:
        try:
            await self._cycle_output({})
        except (CommandError, BackendError) as e:
            self.ctx.bus.toast(str(e), "error")

    # --- commands --------------------------------------------------------------------------

    async def _set_output(self, args: dict[str, Any]) -> None:
        await self.choose(arg(args, "output", str))

    async def choose(self, output_id: str) -> None:
        """The user picked `output_id`: remember it and move the sound there."""
        output = self._output(output_id)
        if output is None:
            raise CommandError(f"no output {output_id!r}")
        if not output.available:
            raise CommandError(f"{output.name} isn't available")
        previous = self.ctx.saved.get(SAVED_OUTPUT)
        self.ctx.saved.set(SAVED_OUTPUT, output_id)
        try:
            async with self._lock:
                self._gave_up = None
                await self.backend.set_output(output_id)
        except BackendError:
            self.ctx.saved.set(SAVED_OUTPUT, previous)
            raise
        await self.reconcile(chosen=True)

    async def _reopen(self, args: dict[str, Any]) -> None:
        await self.reopen(arg(args, "output", str), why="asked")

    async def reopen(self, output_id: str, *, why: str) -> None:
        """Open the output's sound device again (AudioBackend.reopen)."""
        if self._output(output_id) is None:
            raise CommandError(f"no output {output_id!r}")
        try:
            async with self._lock:
                await self.backend.reopen(output_id)
        except BackendError as e:
            raise CommandError(str(e)) from e
        log.info("sound device opened again", extra={"output": output_id, "why": why})

    async def _cycle_output(self, args: dict[str, Any]) -> None:
        available = [o for o in self.backend.outputs() if o.available]
        if not available:
            raise CommandError("There's no sound output right now")
        ids = [o.id for o in available]
        current = self.backend.current()
        if len(available) == 1 and current == ids[0]:
            self.ctx.bus.toast(f"Sound is on {available[0].name}, the only output", icon="speaker")
            return
        nxt = ids[(ids.index(current) + 1) % len(ids)] if current in ids else ids[0]
        await self.choose(nxt)

    async def _set_volume(self, args: dict[str, Any]) -> None:
        volume = arg(args, "volume", int)
        if not 0 <= volume <= 100:
            raise CommandError("'volume' must be 0-100")
        await self.set_volume(volume, source="command")

    async def set_volume(self, volume: int, *, source: str) -> None:
        """Set the current output's volume, at most the limit, and remember it for that
        output. `source` says why, in the `volume_changed` message."""
        volume = max(0, min(volume, self._limit()))
        current = self.backend.current()
        # Saved first: PipeWire's change event can arrive before set_volume returns, and
        # then this is couchd's own change, not one to put back or remember.
        before = self.ctx.saved.get(SAVED_VOLUMES) or {}
        if current is not None:
            self._remember_volume(current, volume)
        try:
            await self.backend.set_volume(volume)
        except BackendError:
            self.ctx.saved.set(SAVED_VOLUMES, before)
            raise
        self._volume_changed(source)

    async def step_volume(self, by: int, *, source: str) -> None:
        """Turn the volume up or down by `by`. Turning it up unmutes, like a TV."""
        if by > 0 and self.backend.muted():
            await self.backend.set_muted(False)
        await self.set_volume(self.backend.volume() + by, source=source)

    async def set_muted(self, muted: bool, *, source: str) -> None:
        await self.backend.set_muted(muted)
        self._volume_changed(source)

    def _volume_changed(self, source: str) -> None:
        current = self.backend.current()
        output = self._output(current) if current is not None else None
        self.ctx.bus.publish(
            "volume_changed",
            {
                "output": current,
                "kind": output.kind if output else None,
                "name": output.name if output else None,
                "volume": self.backend.volume(),
                "muted": self.backend.muted(),
                "limit": self._limit(),
                "source": source,
            },
        )

    async def _step_volume(self, args: dict[str, Any]) -> None:
        by = arg(args, "by", int)
        if not -100 <= by <= 100:
            raise CommandError("'by' must be -100 to 100")
        await self.step_volume(by, source="command")

    async def _toggle_muted(self, args: dict[str, Any]) -> None:
        await self.set_muted(not self.backend.muted(), source="command")

    def _limit(self) -> int:
        return self.ctx.settings.get(VOLUME_LIMIT)

    def _setting_changed(self, key: str, value) -> None:
        if key == VOLUME_LIMIT and self.backend.volume() > value:
            task = asyncio.create_task(self._turn_down_to(value))
            self._tasks.append(task)
            task.add_done_callback(lambda t: t in self._tasks and self._tasks.remove(t))

    async def _turn_down_to(self, limit: int) -> None:
        try:
            await self.set_volume(limit, source="limit")
        except BackendError as e:
            log.warning("couldn't apply the volume limit", extra={"error": str(e)})

    async def _set_muted(self, args: dict[str, Any]) -> None:
        await self.set_muted(arg(args, "muted", bool), source="command")
