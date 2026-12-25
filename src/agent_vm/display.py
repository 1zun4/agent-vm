"""A VM's live display that its viewers share, for video and input: over VNC, or from inside a permanent machine."""

from __future__ import annotations

import asyncio
import contextlib
import io
import itertools
import struct
import time
from collections.abc import Callable, Iterator
from typing import Any

from PIL import Image

from .core import Vm
from .input import SHIFTED, controls, qcode
from .screen import check_size, paint, strips
from .ui import GuestInput, capture_desktop, paste_text

RAW, DESKTOP_SIZE, LED_STATE = 0, -223, -261
LEFT, RIGHT, WHEEL_UP, WHEEL_DOWN = 1, 4, 8, 16
SHIFT, SUPER, TAB, RETURN = 0xFFE1, 0xFFEB, 0xFF09, 0xFF0D
QCODES: dict[int, str] = {
    **{ord(c): qcode(c) for c in "abcdefghijklmnopqrstuvwxyz1234567890 -=[]\\;'`,./"},
    **{0xFFBE + i: f"f{i + 1}" for i in range(12)},
    **{0xFFB0 + i: f"kp_{i}" for i in range(10)},
    RETURN: "ret", 0xFF1B: "esc", 0xFF08: "backspace", TAB: "tab", 0xFFE5: "caps_lock", 0xFF61: "print",
    0xFF14: "scroll_lock", 0xFF13: "pause", 0xFF63: "insert", 0xFF50: "home", 0xFF55: "pgup", 0xFFFF: "delete",
    0xFF57: "end", 0xFF56: "pgdn", 0xFF53: "right", 0xFF51: "left", 0xFF54: "down", 0xFF52: "up", 0xFF7F: "num_lock",
    0xFFAF: "kp_divide", 0xFFAA: "kp_multiply", 0xFFAD: "kp_subtract", 0xFFAB: "kp_add", 0xFF8D: "kp_enter",
    0xFFAE: "kp_decimal", 0xFF67: "menu", 0xFFE3: "ctrl", SHIFT: "shift", 0xFFE9: "alt", SUPER: "meta_l",
    0xFFE4: "ctrl_r", 0xFFE2: "shift_r", 0xFFEA: "alt_r", 0xFFEC: "meta_r",
}
MOUSE = {LEFT: "left", RIGHT: "right", WHEEL_UP: "wheel-up", WHEEL_DOWN: "wheel-down"}
PATIENCE = 20


class Display:
    """A VM's screen that its viewers share: the newest frame as JPEG, plus pointer and keys.

    @agent claude-opus-5-6
    """

    def __init__(self, vm: Vm):
        self.vm = vm
        self.viewers = 0
        self.phone = False
        self.trouble = ""
        self.size = (0, 0)
        self.frame = b""
        self.number = 0
        self.changed = asyncio.Event()
        self.connection = asyncio.create_task(self.connect())

    @property
    def closed(self) -> bool:
        return self.connection.done()

    def close(self) -> None:
        """Let go of the VM once the last viewer left."""
        self.connection.cancel()

    async def connect(self) -> None:
        """Keep `frame` current until the VM stops."""
        raise NotImplementedError

    def show(self, jpeg: bytes) -> None:
        self.frame = jpeg
        self.number += 1
        self.changed.set()
        self.changed = asyncio.Event()

    async def next_frame(self, seen: int) -> tuple[int, bytes]:
        """Wait up to 5 seconds for a frame after number `seen`; without one the bytes are empty."""
        if self.number == seen and not self.closed:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.changed.wait(), 5)
        return self.number, self.frame if self.number != seen else b""

    def pointer(self, buttons: int, x: float, y: float) -> None:
        raise NotImplementedError

    def key(self, keysym: int, down: bool) -> None:
        raise NotImplementedError

    def chord(self, *keysyms: int) -> None:
        for keysym in keysyms:
            self.key(keysym, True)
        for keysym in reversed(keysyms):
            self.key(keysym, False)

    async def type(self, text: str) -> bool:
        """Type ASCII characters on a US layout, no faster than QEMU passes keys on; false if some are left out."""
        complete = True
        for char in text.replace("\r\n", "\n"):
            if char in "\n\t":
                keys = (RETURN if char == "\n" else TAB,)
            elif " " <= char <= "~":
                key = ord(SHIFTED.get(char, char.lower()))
                keys = (SHIFT, key) if char in SHIFTED or char.isupper() else (key,)
            else:
                complete = False
                continue
            self.chord(*keys)
            await asyncio.sleep(0.02 * len(keys))
        return complete

    async def attempt(self, act: Callable[..., None], *args: Any) -> bool:
        try:
            await asyncio.to_thread(act, *args)
        except (OSError, RuntimeError, ValueError, SystemExit):
            return False
        return True


class VncDisplay(Display):
    """The screen of a VM in a container, over one VNC connection.

    @agent claude-opus-5-6
    """

    def __init__(self, vm: Vm):
        self.image = Image.new("RGB", (1, 1))
        self.writer: asyncio.StreamWriter | None = None
        super().__init__(vm)

    async def connect(self) -> None:
        try:
            port = int(self.vm.state["ports"]["vnc"])
            reader, self.writer = await asyncio.open_connection("127.0.0.1", port, limit=1 << 22)
            await self.follow(reader, self.writer)
        except (OSError, EOFError):
            pass
        except RuntimeError as error:
            self.trouble = str(error)
        finally:
            if self.writer:
                self.writer.close()
            self.changed.set()

    async def follow(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Open a shared RFB session, then ask for one update after another, at most 12 a second."""
        read = reader.readexactly
        writer.write(await read(12))
        if 1 not in await read((await read(1))[0]):
            raise ConnectionError("VNC asks for a password")
        writer.write(b"\x01")
        if any(await read(4)):
            raise ConnectionError("VNC refused the connection")
        writer.write(b"\x01")
        self.resize(*struct.unpack(">HH", await read(4)))
        await read(16)
        await read(int.from_bytes(await read(4)))
        writer.write(struct.pack(">B3xBBBBHHHBBB3x", 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0))
        writer.write(struct.pack(">BxH3i", 2, 3, RAW, DESKTOP_SIZE, LED_STATE))
        incremental = 0
        while True:
            started = time.monotonic()
            writer.write(struct.pack(">BBHHHH", 3, incremental, 0, 0, *self.size))
            size, painted = self.size, await self.update(read)
            incremental = int(self.size == size)
            if painted:
                self.show(await asyncio.to_thread(self.encode))
            await asyncio.sleep(max(0.0, 0.08 - (time.monotonic() - started)))

    def resize(self, width: int, height: int) -> None:
        check_size(width, height)
        self.size, self.image = (width, height), Image.new("RGB", (width, height))

    async def update(self, read: Callable[[int], Any]) -> bool:
        """Read up to the next framebuffer update, paint it and return whether anything changed."""
        while kind := (await read(1))[0]:
            if kind == 1:
                await read(6 * struct.unpack(">xxxH", await read(5))[0])
            elif kind == 3:
                await read(struct.unpack(">xxxI", await read(7))[0])
        painted = False
        for _ in range(struct.unpack(">xH", await read(3))[0]):
            x, y, width, height, encoding = struct.unpack(">HHHHi", await read(12))
            if encoding == DESKTOP_SIZE:
                self.resize(width, height)
            elif encoding == LED_STATE:
                await read(1)
            else:
                painted = True
                for top, rows in strips(y, width, height):
                    paint(self.image, (x, top, width, rows), await read(width * rows * 4))
        return painted

    def encode(self) -> bytes:
        out = io.BytesIO()
        self.image.save(out, "JPEG", quality=70)
        return out.getvalue()

    def pointer(self, buttons: int, x: float, y: float) -> None:
        across, down = (round(min(max(at, 0.0), 1.0) * (size - 1)) for at, size in zip((x, y), self.size))
        self.send(struct.pack(">BBHH", 5, buttons, across, down))

    def key(self, keysym: int, down: bool) -> None:
        self.send(struct.pack(">BBxxI", 4, down, keysym))

    def send(self, message: bytes) -> None:
        if self.number and self.writer and not self.closed:
            self.writer.write(message)

    async def type(self, text: str) -> bool:
        """Have the helper in Windows write what a US keyboard has no keys for, since VNC only passes keys on."""
        if self.vm.os != "windows" or text.isascii():
            return await super().type(text)
        return await self.attempt(self.insert, text)

    def insert(self, text: str) -> None:
        """Type a single letter, which leaves the clipboard alone, and paste more than one."""
        if len(text) > 1 or ord(text) > 0xFFFF:
            paste_text(self.vm, text)
            return
        with GuestInput(self.vm) as helper:
            helper.call("input-send-event", events=[{"type": "letter", "data": text}])


def switch(events: list[dict[str, Any]]) -> tuple[str, bool]:
    """Return the key or button that input events are about and whether it goes down, or an empty name for a move or letter.

    @agent claude-opus-5-6
    """
    kind, data = events[0]["type"], events[0]["data"]
    if kind == "key":
        return data["key"]["data"], data["down"]
    return (data["button"], data["down"]) if kind == "btn" else ("", False)


class GuestDisplay(Display):
    """The screen of a permanent machine, pictured from inside.

    Its QEMU draws into a window or on a passed-through GPU, or runs on another host, so nothing outside sees the screen. A
    picture takes the guest 0.2 to 0.9 seconds, the first one about 16.

    @agent claude-opus-5-6
    """

    def __init__(self, vm: Vm):
        self.inputs: asyncio.Queue[list[dict[str, Any]] | tuple[str, asyncio.Future[bool]] | None] = asyncio.Queue()
        self.buttons = 0
        self.held: set[str] = set()
        self.sending = asyncio.create_task(self.send_inputs())
        super().__init__(vm)

    def close(self) -> None:
        super().close()
        self.inputs.put_nowait(None)

    async def connect(self) -> None:
        """Take one picture after another, and give up when each one failed for `PATIENCE` seconds.

        Until then the network may only be gone for a moment, or Windows shows a prompt nobody can see from here.
        """
        before, failing = b"", 0.0
        try:
            while True:
                started = time.monotonic()
                try:
                    jpeg = await asyncio.to_thread(capture_desktop, self.vm, jpeg=True)
                    if jpeg != before:
                        with Image.open(io.BytesIO(jpeg)) as image:
                            self.size = image.size
                        self.show(jpeg)
                    before, failing, pause = jpeg, 0.0, max(0.05, 0.2 - (time.monotonic() - started))
                except (OSError, RuntimeError, ValueError, SystemExit) as error:
                    failing = failing or time.monotonic()
                    if self.vm.unit and not await asyncio.to_thread(self.vm.running):
                        return
                    if time.monotonic() - failing > PATIENCE:
                        self.trouble = f"{self.vm.label} gives no picture: {str(error).removeprefix('agent-vm: ')}"
                        return
                    pause = 1
                await asyncio.sleep(pause)
        finally:
            self.changed.set()

    def pointer(self, buttons: int, x: float, y: float) -> None:
        def event(kind: str, **data: Any) -> dict[str, Any]:
            return {"type": kind, "data": data}

        at = {"x": x, "y": y}
        self.inputs.put_nowait([event("abs", axis=axis, value=round(min(max(at[axis], 0), 1) * 32767)) for axis in at])
        for bit, button in MOUSE.items():
            if (buttons ^ self.buttons) & bit:
                self.inputs.put_nowait([event("btn", button=button, down=bool(buttons & bit))])
        self.buttons = buttons

    def key(self, keysym: int, down: bool) -> None:
        if code := QCODES.get(keysym):
            self.inputs.put_nowait([{"type": "key", "data": {"down": down, "key": {"type": "qcode", "data": code}}}])

    async def type(self, text: str) -> bool:
        if self.vm.os != "windows":
            return await super().type(text)
        if len(text) == 1 and text != "\n" and ord(text) < 0x10000:
            self.inputs.put_nowait([{"type": "letter", "data": text}])
            return True
        pasted = asyncio.get_running_loop().create_future()
        self.inputs.put_nowait((text, pasted))
        await asyncio.wait({pasted, self.connection}, return_when=asyncio.FIRST_COMPLETED)
        return pasted.done() and pasted.result()

    async def send_inputs(self) -> None:
        """Pass input on in the order it came in: events in one go, and text pasted between them.

        It ends with the None after the last viewer's input, so the keys that one held are still released, also when the
        picture ended before.
        """
        while True:
            batch = [await self.inputs.get()]
            while not self.inputs.empty():
                batch.append(self.inputs.get_nowait())
            for kind, items in itertools.groupby(batch, key=type):
                if kind is list:
                    await self.attempt(self.deliver, list(items))
                elif kind is tuple:
                    for text, pasted in items:
                        pasted.set_result(await self.attempt(paste_text, self.vm, text))
                else:
                    return

    def deliver(self, batch: list[list[dict[str, Any]]]) -> None:
        """Pass events on, but no move to where the pointer is already.

        The helper in Windows spaces them itself. QEMU does not: there a button stays down for 60 ms, because games look at
        it once per frame, and the wheel's notches stay apart. Only the helper can type a letter, and it takes a while for
        each request, so what follows a letter goes along.
        """
        place = None
        with controls(self.vm) as channel:
            while batch:
                if batch[0][0]["type"] == "letter" and not self.vm.ssh:
                    count, place = self.along(batch), None
                    with GuestInput(self.vm) as helper:
                        for events in batch[:count]:
                            helper.call("input-send-event", events=events)
                    batch = batch[count:]
                    continue
                events, *batch = batch
                if events == place:
                    continue
                kind, data = events[0]["type"], events[0]["data"]
                if kind == "abs":
                    place = events
                channel.call("input-send-event", events=events)
                name, down = switch(events)
                (self.held.add if down else self.held.discard)(name)
                if kind == "btn" and down and not self.vm.ssh:
                    time.sleep(0.01 if data["button"].startswith("wheel") else 0.06)

    def along(self, batch: list[list[dict[str, Any]]]) -> int:
        """Return how many events the helper gets with the letter in front: up to where none of their keys is down any more.

        QEMU ignores the release of a key it did not press, and nobody else releases one that it did.
        """
        count, pressed = 1, set()
        for number, events in enumerate(batch[1:], 2):
            name, down = switch(events)
            if name in self.held:
                break
            (pressed.add if down else pressed.discard)(name)
            if not pressed:
                count = number
        return count


DISPLAYS: dict[str, Display] = {}


@contextlib.contextmanager
def watching(vm: Vm) -> Iterator[Display]:
    """Share a running VM's display: connected for its first viewer and closed with the last, however that one leaves.

    Joining and leaving never wait for anything, so no viewer can be cancelled halfway and keep the connection open.

    @agent claude-opus-5-6
    """
    display = DISPLAYS.get(vm.name)
    if display is None or display.closed:
        display = DISPLAYS[vm.name] = GuestDisplay(vm) if vm.external else VncDisplay(vm)
    display.viewers += 1
    try:
        with vm.in_use():
            yield display
    finally:
        display.viewers -= 1
        if not display.viewers:
            display.close()
            if DISPLAYS.get(vm.name) is display:
                del DISPLAYS[vm.name]
