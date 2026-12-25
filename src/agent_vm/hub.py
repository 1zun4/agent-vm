"""Device hub: lists, boots, streams and drives VMs over the part of expo-device-hub's HTTP API that T3 Code speaks.

A disposable VM goes away when it stops, a kept one keeps its disk, and a permanent machine is somebody's own computer: run
by a systemd unit or on another host, and never stopped by the hub itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import io
import itertools
import json
import logging
import math
import os
import re
import struct
import threading
import time
from collections.abc import AsyncGenerator, Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route, WebSocketRoute
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocket, WebSocketDisconnect

from . import core, limits
from .display import LEFT, RETURN, RIGHT, SHIFT, SUPER, TAB, WHEEL_DOWN, WHEEL_UP, Display, watching
from .mcp_server import mcp
from .screen import capture_image

LOG = logging.getLogger(__name__)

OS_NAMES = {"windows": "Windows 11", "linux": "Ubuntu 24.04", "macos": "macOS 14"}
SHORT_NAMES = {"windows": "win", "linux": "linux", "macos": "mac"}
SHELLS = {
    "windows": "PowerShell as SYSTEM; add --desktop to run as user {user} in the visible session",
    "linux": "sh as root; add --desktop to run as user {user} in the visible session",
    "macos": "zsh as user {user}",
}
KEEP_ALIVE, SEED, END = 0, 4, 7
TOUCH, BUTTON, KEY, SCROLL, PASTE = 0x03, 0x04, 0x06, 0x0B, 0x12
SCREEN_CONFIG, INPUT_ADMITTED, PASTE_RESULT = 0x82, 0x83, 0x92

KEYSYMS: dict[int, int] = {
    **{4 + i: ord(c) for i, c in enumerate("abcdefghijklmnopqrstuvwxyz1234567890")},
    **{0x2C + i: ord(c) for i, c in enumerate(" -=[]\\\\;'`,./")},
    **{0x3A + i: 0xFFBE + i for i in range(12)},
    **{0x59 + i: 0xFFB1 + i for i in range(9)},
    0x28: RETURN, 0x29: 0xFF1B, 0x2A: 0xFF08, 0x2B: TAB, 0x39: 0xFFE5, 0x46: 0xFF61, 0x47: 0xFF14, 0x48: 0xFF13,
    0x49: 0xFF63, 0x4A: 0xFF50, 0x4B: 0xFF55, 0x4C: 0xFFFF, 0x4D: 0xFF57, 0x4E: 0xFF56, 0x4F: 0xFF53, 0x50: 0xFF51,
    0x51: 0xFF54, 0x52: 0xFF52, 0x53: 0xFF7F, 0x54: 0xFFAF, 0x55: 0xFFAA, 0x56: 0xFFAD, 0x57: 0xFFAB, 0x58: 0xFF8D,
    0x62: 0xFFB0, 0x63: 0xFFAE, 0x65: 0xFF67, 0xE0: 0xFFE3, 0xE1: SHIFT, 0xE2: 0xFFE9, 0xE3: SUPER, 0xE4: 0xFFE4,
    0xE5: 0xFFE2, 0xE6: 0xFFEA, 0xE7: 0xFFEC,
}

BOOT_SECONDS = 180
BEAT_SECONDS = 60
LOOK_SECONDS = 4
LOOKS: dict[str, Future[bool]] = {}
ANSWERED: dict[str, float] = {}
STOPPED: dict[str, str] = {}
STOPPING: set[str] = set()


def vms(builds: bool = False) -> list[core.Vm]:
    """Return the VMs a hub shows, a build only when asked for.

    @agent claude-opus-5-6
    """
    found = []
    for path in sorted(core.runs_dir().glob("*/state.json")):
        with contextlib.suppress(OSError, ValueError):
            vm = core.Vm(path.parent.name)
            if vm.state and (builds or not vm.name.startswith("build-")):
                found.append(vm)
    return found


def listed_vm(name: str) -> core.Vm | None:
    """Return the VM with that name among those the hub shows.

    @agent claude-opus-5-6
    """
    return next((vm for vm in vms() if vm.name == name), None)


def on(found: Iterable[core.Vm]) -> set[str]:
    """Return the names of the VMs that run, after 4 seconds at most.

    A container's silence is an error: its VM must not be taken for gone. A permanent machine that is silent counts as off,
    but for a minute after its last answer as on, because others may be using its only channel. There is never more than one
    look at it under way.

    @agent claude-opus-5-6
    """

    def look(vm: core.Vm) -> bool:
        runs = vm.running()
        ANSWERED[vm.name] = time.monotonic() if runs else -math.inf
        return runs

    pool, checks, names = ThreadPoolExecutor(), [], set()
    for vm in found:
        if not vm.external or vm.name not in LOOKS or LOOKS[vm.name].done():
            LOOKS[vm.name] = pool.submit(look, vm)
        checks.append((vm, LOOKS[vm.name]))
    pool.shutdown(wait=False)
    deadline = time.monotonic() + LOOK_SECONDS
    for vm, check in checks:
        try:
            runs = check.result(max(0.0, deadline - time.monotonic()))
        except (OSError, RuntimeError, ValueError, LookupError) as error:
            if not vm.external:
                raise RuntimeError(str(error) or f"{vm.name} gives no answer") from None
            runs = not check.done() and time.monotonic() - ANSWERED.get(vm.name, -math.inf) < 60
        if runs and vm.name not in STOPPING:
            names.add(vm.name)
            STOPPED.pop(vm.name, None)
    return names


def guide(vm: core.Vm) -> str:
    """Tell an agent that opened a VM how to drive it.

    @agent claude-opus-5-6
    """
    if vm.external:
        about = f"This is {vm.label}, somebody's own computer and not a test VM"
        end = (
            "Call device_close when you are done, it only detaches. Turning the machine off, resetting it and changing "
            "what is on it beyond your task are its owner's to do."
        )
    else:
        about = "This is a virtual PC"
        end = "Call device_close with shutdown: true when you are done. " + (
            "That deletes the VM and its disk. Without a viewer or a command it does so by itself after 30 minutes."
            if vm.disposable
            else "That shuts the VM down and keeps its disk. Without a viewer or a command it does so by itself after 2 hours."
        )
    note = f"\n{vm.state['note']}" if vm.state.get("note") else ""
    if vm.ssh:
        note += (
            "\nA UAC prompt takes no clicks or keys from here, because this machine runs on another host: start installers "
            "through vm_exec, which has admin rights."
        )
    return f"""\
{about}: agent-vm drives it, not agent-device.{note}
With the agent-vm MCP tools, pass name="{vm.name}": vm_ui lists controls with #index handles, vm_click, vm_set_value, \
vm_type, vm_key, vm_scroll and vm_drag act on them, vm_batch runs several steps at once, vm_screenshot looks, vm_exec \
runs a command, vm_copy moves files.
Without them, use the CLI:
  agent-vm ui {vm.name} --window 'App'
  agent-vm click {vm.name} --text 'Install'
  agent-vm type {vm.name} 'text' --enter
  agent-vm exec {vm.name} '<command>'  # {SHELLS[vm.os].format(user=vm.user)}
  agent-vm cp {vm.name} ./setup.exe ':<path in the VM>'
{end}"""


def devices() -> list[dict[str, Any]]:
    """List golden images and snapshots as stopped devices, and VMs with their state.

    The state of a permanent machine is written by hand. A mistake in it is shown with that machine and hides no other.

    @agent claude-opus-5-6
    """

    def device(id: str, os_name: str, label: str, version: str, booted: bool = False) -> dict[str, Any]:
        name = f"{OS_NAMES[os_name]} ({label})" if label else OS_NAMES[os_name]
        about = {"id": id, "platform": "ios", "os": os_name, "name": name, "version": version}
        return {**about, "booted": booted, "physical": False}

    found = []
    for path in sorted(core.golden_dir().glob("*/golden.json")):
        found.append(device(f"new-{path.parent.name}", json.loads(path.read_text())["os"], "", "New disposable VM"))
    for path in sorted(core.snapshots_dir().glob("*/snapshot.json")):
        meta = json.loads(path.read_text())
        found.append(device(f"from-{path.parent.name}", meta["os"], meta["tag"], "New disposable VM from snapshot"))
    listed = vms()
    booted = on(listed)
    for vm in listed:
        if vm.external or not vm.ours:
            try:
                if not vm.external:
                    raise LookupError("it names neither a unit nor an ssh target")
                state = vm.occupied() or ("shutting down" if vm.name in STOPPING or vm.stopping() else "")
                version = f"Permanent, {state}" if state else "Permanent"
                shown, about = device(vm.name, vm.os, "", version, vm.name in booted), guide(vm)
            except (LookupError, TypeError, AttributeError) as error:
                LOG.exception("%s has a mistake", vm.dir / "state.json")
                about = f"Permanent, mistake in state.json: {error!r}"
                shown = device(vm.name, "windows", "", about)
            shown["name"] = vm.label
            shown["agentTool"] = {"command": "agent-vm", "guide": about, "mayShutDown": False}
        elif vm.disposable and vm.name not in booted:
            continue
        else:
            shown = device(vm.name, vm.os, vm.name, "Disposable VM" if vm.disposable else "Kept VM", vm.name in booted)
            shown["agentTool"] = {"command": "agent-vm", "guide": guide(vm)}
        found.append(shown)
    return found


def wait_painted(vm: core.Vm) -> None:
    """Wait at most 20 seconds until a VM that just started shows its desktop, which takes no input before.

    The session starts on a black screen, then only a panel shows up on it.

    @agent claude-opus-5-6
    """
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if not vm.running():
            core.die(f"{vm.name} stopped while it started")
        with contextlib.suppress(OSError, RuntimeError):
            shades = capture_image(vm).convert("L").histogram()
            if sum(shades[:9]) < sum(shades) / 2:
                return
        time.sleep(0.5)


def sweep(unused: float = 0) -> None:
    """Clean up after the VMs that went off by themselves. Their viewers and names are treated like those of stopped ones.

    @agent claude-opus-5-6
    """
    before = {vm.name for vm in vms()}
    core.sweep_stopped(unused)
    for name in before - {vm.name for vm in vms()}:
        STOPPED.setdefault(name, "went off by itself")


def boot(device_id: str, minutes: float) -> str:
    """Start the VM behind a device id, unless it runs already, and return the VM's name. Its guest gets `minutes` to come up.

    A kept VM starts with the size it had before, a permanent machine through its own unit.

    @agent claude-opus-5-6
    """
    if vm := listed_vm(device_id):
        if vm.name in STOPPING or vm.stopping():
            core.die(f"{vm.label} is still shutting down; try again in a moment")
        if not vm.running():
            if state := vm.occupied():
                core.die(f"{vm.label} cannot start: {state}")
            STOPPED.pop(vm.name, None)
            if vm.external:
                core.up_vm(vm.name, wait=minutes)
            else:
                size = {key: vm.state.get(key) for key in ("ram", "cpus", "gpu")}
                wait_painted(core.up_vm(vm.name, wait=minutes, **size))
        return vm.name

    kind, _, image = device_id.partition("-")
    if kind == "from" and (snapshot := core.snapshots_dir() / core.path_segment(image) / "snapshot.json").exists():
        os_name, source = json.loads(snapshot.read_text())["os"], {"from_snapshot": image}
    elif kind == "new" and image in SHORT_NAMES:
        os_name, source = image, {"os_name": image}
    else:
        core.die(f"no device named {device_id}")

    sweep()
    for number in itertools.count(1):
        name = f"{SHORT_NAMES[os_name]}-{number}"
        if name in STOPPED or core.Vm(name).inspect() is not None:
            continue
        with contextlib.suppress(FileExistsError):
            (core.runs_dir() / name).mkdir(parents=True)
            break
    try:
        wait_painted(core.up_vm(name, wait=minutes, **source))
    except BaseException:
        with contextlib.suppress(RuntimeError):
            core.discard(name)
        if name in STOPPED:
            core.die(f"{name} {STOPPED[name]}")
        raise
    return name


def stop(name: str, reason: str, hurry: Callable[[], bool] = lambda: False) -> None:
    """Stop a VM and tell its viewers why.

    `STOPPED` keeps the reason for viewers that come back later, until the VM runs again, and a disposable VM's name from
    going to another one.

    @agent claude-opus-5-6
    """
    STOPPING.add(name)
    STOPPED[name] = reason
    try:
        core.down_vm(name, keep=not core.Vm(name).disposable, hurry=hurry)
    except BaseException:
        STOPPED.pop(name, None)
        raise
    finally:
        STOPPING.discard(name)


class Guard:
    """Stops the VMs the host has no memory for, and those that are unused or too old.

    @agent claude-opus-5-6
    """

    def __init__(self) -> None:
        self.since = time.time()
        self.suspended = core.suspended()
        self.available = 0
        self.stuck: set[str] = set()

    def run(self) -> None:
        """Look at the host's free memory twice a second and at the VMs' age every minute."""
        for tick in itertools.count():
            try:
                self.look(everything=tick % 120 == 0)
            except (Exception, SystemExit):
                LOG.exception("could not check the VMs")
            time.sleep(0.5)

    def look(self, everything: bool = False) -> None:
        """Stop what is due while memory runs low, and also what is over its time when `everything` counts.

        A VM that does not answer or stop is left out until `everything` counts again, so the others get their turn. Then
        also goes what VMs left that went off by themselves and that nobody used for 10 minutes.
        """
        available, total = core.host_memory()
        low = limits.low_memory(available, total, falling=max(0, self.available - available))
        self.available = available
        if everything:
            self.stuck.clear()
        if not (low or everything):
            return
        for name, reason in limits.due(self.running(), low).items():
            LOG.warning("%s %s", name, reason)
            try:
                stop(name, reason, hurry=lambda: limits.out_of_memory(*core.host_memory()))
            except (Exception, SystemExit):
                LOG.exception("%s does not stop", name)
                self.stuck.add(name)
        if everything:
            try:
                sweep(unused=600)
            except (OSError, RuntimeError, ValueError):
                LOG.exception("could not clean up")

    def running(self) -> list[limits.Running]:
        """Measure every VM that runs."""
        if core.suspended() - self.suspended > 1:
            self.since, self.suspended = time.time(), core.suspended()
        found = []
        for vm in vms(builds=True):
            try:
                if not vm.external and vm.name not in self.stuck | STOPPING and vm.running():
                    found.append(self.measure(vm))
            except (OSError, RuntimeError):
                LOG.exception("%s does not answer", vm.name)
                self.stuck.add(vm.name)
        return found

    def measure(self, vm: core.Vm) -> limits.Running:
        """Say how long a VM runs and was unused, which starts over with the hub and when the host wakes up.

        A build works without anybody using it, so only its age counts.
        """
        build = vm.name.startswith("build-")
        hours = min(vm.state.get("ttl") or 8, 8) if vm.disposable or build else math.inf
        unused = 0 if build else time.time() - max(vm.last_used(), self.since)
        return limits.Running(vm.name, vm.age(), unused, hours, kept=not vm.disposable)


class Hand:
    """One viewer's input as mouse and keys.

    A tap clicks and a still hold right-clicks. A swipe scrolls on a phone and drags elsewhere, or after a hold.

    @agent claude-opus-5-6
    """

    def __init__(self, display: Display, clock: Callable[[], float] = time.monotonic):
        self.display = display
        self.clock = clock
        self.start = (0.0, 0.0, 0.0)
        self.at = (0.0, 0.0)
        self.mode = ""
        self.wheel = 0.0
        self.held: set[int] = set()

    async def touch(self, phase: str, x: float, y: float) -> None:
        moved_up, self.at = self.at[1] - y, (x, y)
        if phase == "begin":
            self.start, self.mode = (x, y, self.clock()), "press"
            self.display.pointer(0, x, y)
            return
        x0, y0, since = self.start
        held = self.clock() - since >= 0.5
        if self.mode == "press" and phase == "move" and max(abs(x - x0), abs(y - y0)) > 0.008:
            self.mode = "scroll" if self.display.phone and not held else "drag"
            if self.mode == "drag":
                self.display.pointer(LEFT, x0, y0)
        if self.mode == "drag":
            self.display.pointer(LEFT if phase == "move" else 0, x, y)
        elif self.mode == "scroll":
            await self.scroll(x0, y0, moved_up)
        elif self.mode == "press" and phase == "end":
            self.display.pointer(RIGHT if held else LEFT, x0, y0)
            await asyncio.sleep(0.15)
            self.display.pointer(0, x0, y0)
        if phase == "end":
            self.mode = ""

    async def scroll(self, x: float, y: float, dy: float) -> None:
        """Turn the wheel one notch for every 50 pixels of `dy`, given as a share of the screen's height.

        The notches stay apart because QEMU merges them otherwise, and X11 apps ignore the first event over a window.
        """
        self.wheel = min(max(self.wheel + dy * self.display.size[1] / 50, -20.0), 20.0)
        notches = int(self.wheel)
        self.wheel -= notches
        for _ in range(abs(notches)):
            self.display.pointer(WHEEL_DOWN if notches > 0 else WHEEL_UP, x, y)
            self.display.pointer(0, x, y)
            await asyncio.sleep(0.01)

    async def handle(self, message: bytes) -> bytes | None:
        """Act on one message of a viewer and return the answer, if it gets one. Unknown and broken ones do nothing."""
        try:
            tag, body = message[0], json.loads(message[1:] or b"{}")
            if tag == TOUCH:
                await self.touch(str(body["type"]), float(body["x"]), float(body["y"]))
            elif tag == KEY and (keysym := KEYSYMS.get(int(body["usage"]))):
                down = body["type"] == "down"
                self.display.key(keysym, down)
                (self.held.add if down else self.held.discard)(keysym)
            elif tag == SCROLL:
                await self.scroll(float(body["x"]), float(body["y"]), float(body["dy"]))
            elif tag == BUTTON:
                self.display.chord(*{"home": (SUPER,), "app_switcher": (SUPER, TAB)}.get(str(body["button"]), ()))
            elif tag == PASTE:
                text = str(body["text"])
                done = await self.display.type(text[:10_000]) and len(text) <= 10_000
                return bytes([PASTE_RESULT]) + json.dumps({"requestId": body["requestId"], "ok": done}).encode()
        except (ValueError, LookupError, TypeError):
            pass
        return None

    def let_go(self) -> None:
        """Release the keys and the button a viewer still held when it left."""
        for keysym in self.held:
            self.display.key(keysym, False)
        if self.mode == "drag":
            self.display.pointer(0, *self.at)


def watchable(name: str) -> core.Vm:
    """Return the running VM `name`, or raise LookupError with the reason there is nothing to watch.

    @agent claude-opus-5-6
    """
    vm = listed_vm(name)
    try:
        if vm is not None and on([vm]):
            return vm
    except RuntimeError as error:
        raise LookupError(str(error)) from None
    raise LookupError(STOPPED.get(name, f"{name} is not running"))


def envelope(tag: int, payload: bytes = b"") -> bytes:
    """Frame one chunk of an AVCC stream.

    @agent claude-opus-5-6
    """
    return struct.pack(">IB", 1 + len(payload), tag) + payload


def ended(name: str, display: Display | None = None) -> str:
    """Say why there is nothing to watch any more.

    @agent claude-opus-5-6
    """
    return STOPPED.get(name) or (display.trouble if display else "") or "the VM stopped"


def farewell(reason: str) -> bytes:
    """Return the chunk that ends an AVCC stream and says why.

    @agent claude-opus-5-6
    """
    return envelope(END, json.dumps({"reason": reason}).encode())


async def frames(
    request: Request, vm: core.Vm, wrap: Callable[[bytes], bytes], end: Callable[[str], bytes]
) -> AsyncGenerator[bytes]:
    """Yield every new frame of a VM, wrapped, and an empty one at least every 5 seconds; `end` once it stopped.

    @agent claude-opus-5-6
    """
    with watching(vm) as display:
        display.phone = "Mobile" in request.headers.get("user-agent", "")
        seen = 0
        while not display.closed:
            seen, jpeg = await display.next_frame(seen)
            yield wrap(jpeg)
    yield end(ended(vm.name, display))


class Video(StreamingResponse):
    """A streaming response that closes its frames in every case, also when the viewer left before the first one.

    @agent claude-opus-5-6
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async with contextlib.aclosing(self.body_iterator):
            await super().__call__(scope, receive, send)


async def avcc(request: Request) -> Response:
    """Stream a VM as length-prefixed chunks: JPEG frames, keep-alives, and the reason when it stops.

    @agent claude-opus-5-6
    """
    name, media_type = request.path_params["name"], "application/octet-stream"
    try:
        vm = await asyncio.to_thread(watchable, name)
    except LookupError as error:
        if name in STOPPED:
            return Response(farewell(ended(name)), media_type=media_type)
        return PlainTextResponse(str(error), 404)

    def wrap(jpeg: bytes) -> bytes:
        return envelope(SEED if jpeg else KEEP_ALIVE, jpeg)

    return Video(frames(request, vm, wrap, farewell), media_type=media_type)


async def mjpeg(request: Request) -> Response:
    """Stream a VM as an endless multipart image.

    @agent claude-opus-5-6
    """
    try:
        vm = await asyncio.to_thread(watchable, request.path_params["name"])
    except LookupError as error:
        return PlainTextResponse(str(error), 404)

    def wrap(jpeg: bytes) -> bytes:
        header = f"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpeg)}\r\n\r\n"
        return header.encode() + jpeg + b"\r\n" if jpeg else b""

    return Video(frames(request, vm, wrap, lambda _: b""), media_type="multipart/x-mixed-replace; boundary=frame")


async def control(websocket: WebSocket) -> None:
    """Take a viewer's touches, keys, wheel and pasted text until it leaves or the VM stops.

    @agent claude-opus-5-6
    """
    name = websocket.query_params.get("device", "")
    await websocket.accept()
    try:
        vm = await asyncio.to_thread(watchable, name)
    except LookupError as error:
        await websocket.close(4001, str(error)[:120])
        return

    async def announce(display: Display) -> None:
        size = None
        while not display.number and not display.closed:
            await display.next_frame(0)
        while not display.closed:
            if display.size != size:
                size = display.size
                orientation = "landscape_left" if size[0] > size[1] else "portrait"
                screen = {"width": size[0], "height": size[1], "orientation": orientation}
                await websocket.send_bytes(bytes([SCREEN_CONFIG]) + json.dumps(screen).encode())
                await websocket.send_bytes(bytes([INPUT_ADMITTED]))
            await asyncio.sleep(1)
        await websocket.close(4001, ended(name, display).encode()[:120].decode(errors="ignore"))

    with contextlib.suppress(WebSocketDisconnect), watching(vm) as display:
        hand = Hand(display)
        announcing = asyncio.create_task(announce(display))
        announcing.add_done_callback(lambda task: task.cancelled() or task.exception())
        try:
            while (message := await websocket.receive())["type"] == "websocket.receive":
                if reply := await hand.handle(message.get("bytes") or b""):
                    await websocket.send_bytes(reply)
        finally:
            announcing.cancel()
            hand.let_go()


async def text_field(request: Request, name: str) -> str:
    """Read one string from a JSON request body.

    @agent claude-opus-5-6
    """
    try:
        return str((await request.json())[name])
    except (ValueError, LookupError, TypeError):
        raise HTTPException(400, f"send a JSON object with {name!r}") from None


async def answer(call: Callable[[], Any], seconds: float, unfinished: dict[str, Any]) -> JSONResponse:
    """Run a blocking call and report how it went, or `unfinished` after that many seconds while it goes on.

    @agent claude-opus-5-6
    """
    running = asyncio.get_running_loop().run_in_executor(None, call)
    done, _ = await asyncio.wait({running}, timeout=seconds)
    if not done:
        running.add_done_callback(lambda late: late.exception() and LOG.error("%s", late.exception()))
        return JSONResponse(unfinished)
    try:
        name = running.result()
        return JSONResponse({"ok": True, "id": name} if name else {"ok": True})
    except SystemExit as refused:
        return JSONResponse({"ok": False, "error": str(refused.code).removeprefix("agent-vm: ")})
    except (OSError, RuntimeError, ValueError, LookupError) as error:
        return JSONResponse({"ok": False, "error": str(error)})


async def list_devices(_: Request) -> Response:
    """Answer with every image and VM. While the container runtime is silent that is an error, not a list without VMs.

    @agent claude-opus-5-6
    """
    try:
        return JSONResponse({"simulators": await asyncio.to_thread(devices), "emulators": []})
    except RuntimeError as error:
        return PlainTextResponse(str(error), 503)


async def boot_device(request: Request) -> StreamingResponse:
    """Boot a device and answer with the id of the VM that runs now, or 10 seconds before the caller gives up.

    T3 Code names its limit in a `Prefer: wait=<seconds>` header, older versions wait 3 minutes and do not say so. Spaces in
    front of the answer keep the connection: T3 Code's HTTP client drops one that is silent for 5 minutes.

    @agent claude-opus-5-6
    """
    device_id = await text_field(request, "id")
    named = re.search(r"\bwait=(\d+)", request.headers.get("prefer", ""))
    seconds = (int(named[1]) if named else BOOT_SECONDS) - 10
    slow = f"it is still starting after a timeout of {seconds} seconds: open it from the device list in a moment"

    async def beats() -> AsyncGenerator[bytes]:
        booting = answer(lambda: boot(device_id, seconds / 60), seconds, {"ok": False, "error": slow})
        answering = asyncio.create_task(booting)
        while not (await asyncio.wait({answering}, timeout=BEAT_SECONDS))[0]:
            yield b" "
        yield bytes(answering.result().body)

    return StreamingResponse(beats(), media_type="application/json")


async def attach_device(_: Request) -> JSONResponse:
    """Accept the start of a stream, which needs no preparation here.

    @agent claude-opus-5-6
    """
    return JSONResponse({"ok": True})


async def shut_down_device(request: Request) -> JSONResponse:
    """Stop a VM, unless the hub did already. A kept one may shut down longer than the caller waits and finishes alone.

    @agent claude-opus-5-6
    """
    name = await text_field(request, "udid")

    def shut_down() -> None:
        if listed_vm(name):
            stop(name, "shut down")
        elif name not in STOPPED:
            core.die(f"no VM named {name}")

    return await answer(shut_down, 10, {"ok": True})


async def screenshot(request: Request) -> Response:
    """Answer with a VM's screen as PNG.

    @agent claude-opus-5-6
    """

    def capture() -> bytes:
        out = io.BytesIO()
        capture_image(core.need_vm(request.query_params.get("device", ""))).save(out, "PNG", compress_level=3)
        return out.getvalue()

    try:
        return Response(await asyncio.to_thread(capture), media_type="image/png")
    except (SystemExit, OSError, RuntimeError) as error:
        return PlainTextResponse(str(error), 404)


ROUTES = [
    Route("/api/devices", list_devices),
    Route("/api/devices/boot", boot_device, methods=["POST"]),
    Route("/vendor/serve-sim/grid/api/start", attach_device, methods=["POST"]),
    Route("/vendor/serve-sim/grid/api/shutdown", shut_down_device, methods=["POST"]),
    Route("/vendor/serve-sim/api/screenshot", screenshot, methods=["GET", "POST"]),
    Route("/vendor/serve-sim/helper/{name}/stream.avcc", avcc),
    Route("/vendor/serve-sim/helper/{name}/stream.mjpeg", mjpeg),
    WebSocketRoute("/vendor/serve-sim/helper/ws", control),
]


class BearerToken:
    """Refuses every request and WebSocket without the hub's token, the MCP endpoint included.

    @agent claude-opus-5-6
    """

    def __init__(self, app: ASGIApp, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            given = dict(scope["headers"]).get(b"authorization", b"")
            if not hmac.compare_digest(given, self.expected):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    await PlainTextResponse("Unauthorized", 401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def application(token: str) -> ASGIApp:
    """Build the hub's web app: the device API and the `vm_*` MCP tools on `/mcp`.

    @agent claude-opus-5-6
    """
    app = mcp.streamable_http_app(
        stateless_http=True, transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False)
    )
    app.routes.extend(ROUTES)
    return BearerToken(app, token)


def serve(host: str, port: int, socket: str | None = None) -> None:
    """Run the hub until it is stopped, on a TCP port or on a Unix socket. Its VMs keep running without it.

    @agent claude-opus-5-6
    """
    token = os.environ.get("AGENT_VM_HUB_TOKEN", "")
    if len(token) < 32:
        core.die("set AGENT_VM_HUB_TOKEN to at least 32 characters")
    threading.Thread(target=Guard().run, daemon=True).start()
    uvicorn.run(application(token), host=host, port=port, uds=socket, access_log=False, timeout_graceful_shutdown=2)
