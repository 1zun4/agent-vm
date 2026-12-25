"""Tests for the device hub over real sockets, with a stand-in container runtime and VNC server."""

from __future__ import annotations

import contextlib
import io
import json
import os
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Self
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest
import uvicorn
from PIL import Image
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import ClientConnection, connect

from agent_vm import core, display, hub, ui
from agent_vm.display import DISPLAYS, LED_STATE
from agent_vm.limits import GIB
from agent_vm.remote import virtual_key
from agent_vm.screen import vnc_capture_image

TOKEN = "t" * 40


class Runtime:
    """A container runtime that remembers which containers run and how they were started.

    @agent claude-opus-5-6
    """

    def __init__(self) -> None:
        self.running: dict[str, list[str]] = {}
        self.calls: list[tuple[str, ...]] = []
        self.silent = False

    def option(self, container: str, name: str) -> str:
        return self.running[container][self.running[container].index(name) + 1]

    def __call__(self, *args: str, **_: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(args)
        out = ""
        if self.silent:
            return subprocess.CompletedProcess(args, 1, "", "dial unix /var/run/docker.sock: connect: no such file or directory")
        if args[0] == "run":
            self.running[args[args.index("--name") + 1]] = list(args)
        elif args[0] == "rm":
            self.running.pop(args[-1], None)
        elif args[0] == "ps":
            out = "\n".join(self.running)
        elif args[0] == "stats":
            out = "\n".join(f"{name} 1GiB / 4GiB" for name in args[4:])
        elif args[:2] == ("inspect", "-f"):
            if args[-1] not in self.running:
                return subprocess.CompletedProcess(args, 1, "\n", f"error: no such object: {args[-1]}")
            [home] = [option.partition("=")[2] for option in self.running[args[-1]] if option.startswith("agent-vm-home=")]
            out = f"true {home}\n"
        elif args[0] == "inspect":
            caps = {name: int(self.option(name, "--memory")) for name in args[1:]}
            out = json.dumps([{"Name": f"/{n}", "Config": {"Env": []}, "HostConfig": {"Memory": m}} for n, m in caps.items()])
        return subprocess.CompletedProcess(args, 0, out, "")

    def agent(self, vm: core.Vm, **_: float) -> Any:
        """Answer for a guest agent whose guest goes off as soon as it is asked to."""
        channel = mock.Mock()
        channel.sock.sendall = lambda request: self.running.pop(vm.container) if b"guest-shutdown" in request else None
        return channel


class Screen(socketserver.ThreadingTCPServer):
    """A VNC server that records pointer and key events.

    Its screen is one colour, or noise that never stands still when `restless`; a `silent` one never even says hello.

    @agent claude-opus-5-6
    """

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), self.Session)
        self.width, self.height = 320, 200
        self.silent = self.restless = False
        self.open: set[Any] = set()
        self.events: list[tuple[int, ...]] = []
        threading.Thread(target=self.serve_forever, daemon=True).start()

    class Session(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            screen, read = self.server, self.rfile.read
            screen.open.add(self)
            try:
                if screen.silent:
                    read(1)
                    return
                self.wfile.write(b"RFB 003.008\n")
                read(12)
                self.wfile.write(b"\x01\x01")
                read(1)
                self.wfile.write(b"\0\0\0\0")
                read(1)
                self.wfile.write(struct.pack(">HH16xI", screen.width, screen.height, 4) + b"fake")
                painted = False
                while kind := read(1):
                    if kind == b"\0":
                        read(19)
                    elif kind == b"\x02":
                        read(4 * struct.unpack(">xH", read(3))[0])
                        self.wfile.write(struct.pack(">BxHHHHHiB", 0, 1, 0, 0, 1, 1, LED_STATE, 0))
                    elif kind == b"\x03":
                        read(9)
                        if screen.restless or not painted:
                            painted = True
                            size = screen.width * screen.height
                            pixels = os.urandom(4 * size) if screen.restless else b"\x20\x40\x80\0" * size
                            self.wfile.write(struct.pack(">BxHHHHHi", 0, 1, 0, 0, screen.width, screen.height, 0) + pixels)
                    elif kind == b"\x04":
                        screen.events.append(struct.unpack(">BxxI", read(7)))
                    elif kind == b"\x05":
                        screen.events.append(struct.unpack(">BHH", read(5)))
            except (OSError, struct.error):
                pass
            finally:
                screen.open.discard(self)

    def hang_up(self) -> None:
        for session in list(self.open):
            session.connection.shutdown(socket.SHUT_RDWR)


class Hub:
    """The hub on a free port, and the requests T3 Code makes to it.

    @agent claude-opus-5-6
    """

    def __init__(self, home: Path, runtime: Runtime, screen: Screen):
        self.home, self.runtime, self.screen, self.guard = home, runtime, screen, hub.Guard()
        self.server = uvicorn.Server(
            uvicorn.Config(hub.application(TOKEN), port=0, log_level="warning", timeout_graceful_shutdown=1)
        )
        self.thread = threading.Thread(target=self.server.run)
        self.thread.start()
        wait_until(lambda: self.server.started)
        self.port = self.server.servers[0].sockets[0].getsockname()[1]

    def request(self, path: str, body: Any = None, token: str = TOKEN, **headers: str) -> Any:
        data = None if body is None else json.dumps(body).encode()
        headers["Authorization"] = f"Bearer {token}"
        return urlopen(Request(f"http://127.0.0.1:{self.port}{path}", data, headers), timeout=10)

    def json(self, path: str, body: Any = None) -> Any:
        with self.request(path, body) as response:
            return json.load(response)

    def boot(self, device: str) -> Any:
        return self.json("/api/devices/boot", {"platform": "ios", "id": device, "name": "x"})

    def shut_down(self, name: str) -> Any:
        return self.json("/vendor/serve-sim/grid/api/shutdown", {"udid": name})

    def booted(self) -> list[str]:
        return [device["id"] for device in self.json("/api/devices")["simulators"] if device["booted"]]

    def video(self, name: str, **headers: str) -> Any:
        return self.request(f"/vendor/serve-sim/helper/{name}/stream.avcc", **headers)

    def control(self, name: str, token: str = TOKEN) -> ClientConnection:
        url = f"ws://127.0.0.1:{self.port}/vendor/serve-sim/helper/ws?device={name}"
        return connect(url, additional_headers={"Authorization": f"Bearer {token}"})

    def events(self) -> list[tuple[int, ...]]:
        time.sleep(0.25)
        seen, self.screen.events = self.screen.events, []
        return seen

    def age(self, name: str, minutes: float) -> None:
        """Make a VM look as if it was started and last used that long ago."""
        folder, then = self.home / "runs" / name, time.time() - 60 * minutes
        for path in (folder / "state.json", *(folder / "ctl").glob("*.lock")):
            os.utime(path, (then, then))


def wait_until(done: Callable[[], bool], seconds: float = 5) -> None:
    """Wait at most that many seconds for a condition.

    @agent claude-opus-5-6
    """
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def chunk(video: Any) -> tuple[int, bytes]:
    """Read one tagged chunk of an AVCC stream.

    @agent claude-opus-5-6
    """
    size, tag = struct.unpack(">IB", video.read(5))
    return tag, video.read(size - 1)


def message(tag: int, **body: Any) -> bytes:
    """Build one input message as T3 Code's viewer sends it.

    @agent claude-opus-5-6
    """
    return bytes([tag]) + json.dumps(body).encode()


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Hub]:
    """A running hub with a 3 GB Linux image on a host with plenty of memory.

    @agent claude-opus-5-6
    """
    golden = tmp_path / "golden" / "linux"
    golden.mkdir(parents=True)
    (golden / "golden.json").write_text(json.dumps({"os": "linux", "ram": "3G", "cpus": "2", "disk": "40G", "built": "today"}))
    runtime, screen, exists = Runtime(), Screen(), Path.exists
    monkeypatch.setattr(Path, "exists", lambda path, **options: str(path) == "/dev/kvm" or exists(path, **options))
    monkeypatch.setenv("AGENT_VM_HOME", str(tmp_path))
    monkeypatch.setenv("AGENT_VM_RUNTIME", "docker")
    monkeypatch.setattr(core, "run_runtime", runtime)
    monkeypatch.setattr(core, "qga", runtime.agent)
    monkeypatch.setattr(core, "has_dri_gpu", lambda: False)
    monkeypatch.setattr(core, "free_port", lambda: screen.server_address[1])
    monkeypatch.setattr(core, "wait_ready", lambda vm, minutes: None)
    monkeypatch.setattr(core, "host_memory", lambda: (30 * GIB, 32 * GIB))
    monkeypatch.setattr(hub, "capture_image", lambda vm: Image.new("RGB", (320, 200), "teal"))
    for memory in ("STOPPED", "LOOKS", "ANSWERED"):
        monkeypatch.setattr(hub, memory, {})
    running = Hub(tmp_path, runtime, screen)
    running.guard.since = 0
    yield running
    running.server.should_exit = True
    running.thread.join(10)
    screen.shutdown()
    screen.server_close()


def test_a_vm_is_booted_watched_and_shut_down(live: Hub) -> None:
    """Verify the whole life of a disposable VM, and that its container is capped and first in line for the OOM killer.

    @agent claude-opus-5-6
    """
    [image] = live.json("/api/devices")["simulators"]
    assert (image["id"], image["platform"], image["os"], image["booted"]) == ("new-linux", "ios", "linux", False)
    assert live.boot("new-linux") == {"ok": True, "id": "linux-1"}
    assert live.booted() == ["linux-1"]
    tool = live.json("/api/devices")["simulators"][1]["agentTool"]
    assert tool["command"] == "agent-vm" and "agent-vm exec linux-1 '<command>'  # sh as root" in tool["guide"]
    assert live.boot("linux-1") == {"ok": True, "id": "linux-1"}
    assert live.runtime.option("vm-linux-1", "--memory") == str(4 * GIB)
    assert live.runtime.option("vm-linux-1", "--memory-swap") == str(4 * GIB)
    assert live.runtime.option("vm-linux-1", "--oom-score-adj") == "1000"

    with live.video("linux-1") as video:
        tag, jpeg = chunk(video)
        assert tag == hub.SEED
        assert Image.open(io.BytesIO(jpeg)).size == (320, 200)
        assert live.shut_down("linux-1") == {"ok": True}
        live.screen.hang_up()
        while (last := chunk(video))[0] != hub.END:
            pass
        assert json.loads(last[1]) == {"reason": "shut down"}

    assert not (live.home / "runs" / "linux-1").exists()
    assert live.booted() == []
    with live.video("linux-1") as video:
        assert chunk(video) == (hub.END, b'{"reason": "shut down"}')
    assert live.boot("new-linux") == {"ok": True, "id": "linux-2"}


def test_a_vm_that_could_exhaust_the_host_is_not_started(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify the refusal reaches the caller, counts what the first VM may still take, and leaves nothing behind.

    @agent claude-opus-5-6
    """
    monkeypatch.setattr(core, "host_memory", lambda: (8 * GIB, 32 * GIB))
    assert live.boot("new-linux")["ok"]
    refused = live.boot("new-linux")
    assert refused["ok"] is False
    assert refused["error"].startswith("not enough free memory to start linux-2: it can use up to 4.0 GiB")
    assert refused["error"].endswith("only 8.0 GiB is free, 3.0 GiB of it promised to running VMs")
    assert list(live.runtime.running) == ["vm-linux-1"]
    assert not (live.home / "runs" / "linux-2").exists()


def test_viewers_that_leave_at_any_moment_close_the_vnc_connection(live: Hub) -> None:
    """Verify the last viewer takes the VNC connection along, however early it goes, and an earlier one does not.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    avcc, mjpeg = (f"/vendor/serve-sim/helper/linux-1/stream.{kind}" for kind in ("avcc", "mjpeg"))
    upgrade = ("Connection: Upgrade", "Upgrade: websocket", "Sec-WebSocket-Version: 13", "Sec-WebSocket-Key: " + "A" * 22 + "==")

    def leave_after(seconds: float, path: str, *headers: str) -> None:
        with socket.socket() as viewer:
            viewer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            viewer.connect(("127.0.0.1", live.port))
            lines = [f"GET {path} HTTP/1.1", "Host: hub", f"Authorization: Bearer {TOKEN}", *headers]
            viewer.sendall("\r\n".join([*lines, "", ""]).encode())
            time.sleep(seconds)

    for seconds in (0, 0.001, 0.003, 0.01, 0.03, 0.1):
        leave_after(seconds, avcc)
        leave_after(seconds, mjpeg)
        leave_after(seconds, "/vendor/serve-sim/helper/ws?device=linux-1", *upgrade)
    wait_until(lambda: not DISPLAYS and not live.screen.open)

    with live.video("linux-1") as staying:
        chunk(staying)
        leave_after(0.1, mjpeg)
        with live.control("linux-1") as viewer:
            viewer.recv()
        assert len(live.screen.open) == 1
        assert DISPLAYS["linux-1"].viewers == 1
    wait_until(lambda: not DISPLAYS and not live.screen.open)

    live.screen.silent = True
    leave_after(0.1, avcc)
    wait_until(lambda: not DISPLAYS and not live.screen.open)

    live.screen.silent, live.screen.restless = False, True
    live.screen.width, live.screen.height = 1280, 800
    leave_after(1.5, avcc)
    wait_until(lambda: not DISPLAYS and not live.screen.open)


def test_input_becomes_mouse_and_keys(live: Hub) -> None:
    """Verify taps, holds, drags, the wheel, shifted keys and pasted text, and that nothing stays pressed.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    x, y = round(0.5 * 319), round(0.5 * 199)
    with live.control("linux-1") as viewer:
        assert json.loads(viewer.recv()[1:]) == {"width": 320, "height": 200, "orientation": "landscape_left"}
        assert viewer.recv() == bytes([hub.INPUT_ADMITTED])
        for broken in (b"", b"\x03", b"\x03{}", b"\x03[1]", b"\x03not json", b"\xff{}", message(hub.KEY, type="down", usage=9999)):
            viewer.send(broken)
        assert live.events() == []

        viewer.send(message(hub.TOUCH, type="begin", x=0.5, y=0.5))
        viewer.send(message(hub.TOUCH, type="end", x=0.5, y=0.5))
        assert live.events() == [(0, x, y), (hub.LEFT, x, y), (0, x, y)]

        viewer.send(message(hub.TOUCH, type="begin", x=0.5, y=0.5))
        time.sleep(0.6)
        viewer.send(message(hub.TOUCH, type="end", x=0.5, y=0.5))
        assert live.events()[1:] == [(hub.RIGHT, x, y), (0, x, y)]

        viewer.send(message(hub.TOUCH, type="begin", x=0, y=0))
        viewer.send(message(hub.TOUCH, type="move", x=0.5, y=0.5))
        viewer.send(message(hub.TOUCH, type="end", x=7, y=1))
        assert live.events()[1:] == [(hub.LEFT, 0, 0), (hub.LEFT, x, y), (0, 319, 199)]

        viewer.send(message(hub.SCROLL, x=0.5, y=0.5, dx=0, dy=0.5))
        assert live.events() == [(hub.WHEEL_DOWN, x, y), (0, x, y)] * 2

        viewer.send(message(hub.PASTE, requestId=3, text="aB!\n"))
        assert json.loads(viewer.recv()[1:]) == {"requestId": 3, "ok": True}
        a, b, one = ord("a"), ord("b"), ord("1")
        assert live.events() == [
            *((1, a), (0, a)),
            *((1, hub.SHIFT), (1, b), (0, b), (0, hub.SHIFT)),
            *((1, hub.SHIFT), (1, one), (0, one), (0, hub.SHIFT)),
            *((1, hub.RETURN), (0, hub.RETURN)),
        ]
        viewer.send(message(hub.PASTE, requestId=4, text="ä\u0130"))
        assert json.loads(viewer.recv()[1:]) == {"requestId": 4, "ok": False}

        with live.video("linux-1", **{"User-Agent": "Mozilla/5.0 (Linux; Android 16) Mobile Safari/537.36"}) as phone:
            chunk(phone)
            viewer.send(message(hub.TOUCH, type="begin", x=0.5, y=0.75))
            viewer.send(message(hub.TOUCH, type="move", x=0.5, y=0.5))
            viewer.send(message(hub.TOUCH, type="end", x=0.5, y=0.5))
            assert live.events()[1:] == [(hub.WHEEL_DOWN, x, 149), (0, x, 149)]

            viewer.send(message(hub.KEY, type="down", usage=0xE1))
            assert live.events() == [(1, hub.SHIFT)]
            viewer.close()
            assert live.events() == [(0, hub.SHIFT)]


def test_text_without_us_keys_reaches_a_windows_vm(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify its helper writes a letter or pastes more, that plain text stays with VNC, and that a loss is reported.

    @agent claude-opus-5-6
    """
    (live.home / "golden" / "windows").mkdir()
    golden = {"os": "windows", "ram": "3G", "cpus": "2", "disk": "64G", "built": "today"}
    (live.home / "golden" / "windows" / "golden.json").write_text(json.dumps(golden))
    asked: list[dict[str, Any]] = []
    monkeypatch.setattr(ui, "_windows_rpc", lambda vm, payload: asked.append(payload) or {"ok": payload.get("text") != "§1"})
    assert live.boot("new-windows") == {"ok": True, "id": "win-1"}
    with live.control("win-1") as viewer:
        viewer.recv()
        viewer.recv()
        for text in ("ä", "Grüße, 5 €\n", "😀", "§1", "a\r\n"):
            viewer.send(message(hub.PASTE, requestId=1, text=text))
            assert json.loads(viewer.recv()[1:]) == {"requestId": 1, "ok": text != "§1"}
    assert asked == [
        {"op": "input", "events": [{"letter": "ä"}]},
        *({"op": "paste", "text": text} for text in ("Grüße, 5 €\r\n", "😀", "§1")),
    ]
    assert live.events() == [(1, ord("a")), (0, ord("a")), (1, hub.RETURN), (0, hub.RETURN)]


def test_low_memory_stops_the_newest_vm_and_says_why(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify the check takes disposable VMs one by one, then shuts a kept one down, and tells their viewers.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    live.boot("new-linux")
    core.up_vm("mine", os_name="linux", keep=True)
    for minutes, name in enumerate(("mine", "linux-2", "linux-1")):
        live.age(name, minutes)
    monkeypatch.setattr(core, "host_memory", lambda: (GIB // 2, 32 * GIB))

    with live.video("linux-2") as video, live.control("linux-2") as viewer:
        chunk(video)
        live.guard.look()
        live.screen.hang_up()
        while (last := chunk(video))[0] != hub.END:
            pass
        reason = "stopped because its host ran low on memory (0.5 GiB free)"
        assert json.loads(last[1]) == {"reason": reason}
        with pytest.raises(ConnectionClosed) as closed:
            while True:
                viewer.recv()
        assert (closed.value.rcvd.code, closed.value.rcvd.reason) == (4001, reason)
    assert list(live.runtime.running) == ["vm-linux-1", "vm-mine"]
    assert live.shut_down("linux-2") == {"ok": True}
    assert hub.STOPPED["linux-2"] == reason
    live.guard.look()
    assert list(live.runtime.running) == ["vm-mine"]
    live.guard.look()
    assert not live.runtime.running
    assert (live.home / "runs" / "mine" / "storage" / "golden.json").exists()


def test_memory_that_shrinks_fast_counts_as_gone(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify the check does not wait until the memory another program takes is used up.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    for available, running in ((1.5, 1), (6, 1), (4, 1), (2, 1), (1.5, 0)):
        monkeypatch.setattr(core, "host_memory", lambda available=available: (int(available * GIB), 32 * GIB))
        live.guard.look()
        assert len(live.runtime.running) == running


def test_a_slow_runtime_does_not_switch_the_memory_check_off(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify the check waits longer for an answer than a list does, because a host without memory is slow.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    monkeypatch.setattr(core, "run_runtime", lambda *args, **how: time.sleep(0.1) or live.runtime(*args, **how))
    monkeypatch.setattr(core, "host_memory", lambda: (GIB // 2, 32 * GIB))
    monkeypatch.setattr(hub, "LOOK_SECONDS", 0.02)
    with pytest.raises(HTTPError):
        live.booted()
    live.guard.look()
    assert not live.runtime.running


def test_a_vm_that_does_not_stop_lets_the_others_go_first(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify one stuck container does not switch the check off for the rest, and is tried again later.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    live.boot("new-linux")
    live.age("linux-1", 1)
    remove = core.remove_container
    monkeypatch.setattr(core, "remove_container", lambda vm: core.die("stuck") if vm.name == "linux-2" else remove(vm))
    monkeypatch.setattr(core, "host_memory", lambda: (GIB // 2, 32 * GIB))
    live.guard.look()
    assert len(live.runtime.running) == 2
    live.guard.look()
    assert list(live.runtime.running) == ["vm-linux-2"]
    monkeypatch.setattr(core, "remove_container", remove)
    live.guard.look()
    assert list(live.runtime.running) == ["vm-linux-2"]
    live.guard.look(everything=True)
    assert not live.runtime.running


def test_a_build_without_its_builder_is_stopped_too(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify a build runs at most 8 hours, gives way when memory runs low, and keeps its disk.

    @agent claude-opus-5-6
    """
    for name in ("build-linux", "build-windows"):
        vm = core.Vm(name)
        (vm.dir / "storage").mkdir(parents=True)
        with vm.changing():
            core.start_vm(vm, "linux", "3G", "2", "40G", None)
    live.age("build-linux", 7 * 60)
    live.guard.look(everything=True)
    assert len(live.runtime.running) == 2
    live.age("build-linux", 8 * 60)
    live.guard.look(everything=True)
    assert list(live.runtime.running) == ["vm-build-windows"]
    monkeypatch.setattr(core, "host_memory", lambda: (GIB // 2, 32 * GIB))
    live.guard.look()
    assert not live.runtime.running
    assert (live.home / "runs" / "build-linux" / "storage").exists()


def test_a_vm_counts_as_booted_once_its_desktop_shows(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify a start waits through the black screen and the lone panel that come first.

    @agent claude-opus-5-6
    """
    black, panel = Image.new("RGB", (320, 200)), Image.new("RGB", (320, 200))
    panel.paste("grey", (0, 0, 320, 10))
    screens = [black, panel, Image.new("RGB", (320, 200), "darkgreen")]
    monkeypatch.setattr(hub, "capture_image", lambda vm: screens.pop(0))
    assert live.boot("new-linux") == {"ok": True, "id": "linux-1"}
    assert screens == []


def test_a_slow_start_is_announced_and_goes_on(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify the hub answers before T3 Code gives up, and that the VM is there to open afterwards.

    @agent claude-opus-5-6
    """
    ready = threading.Event()
    monkeypatch.setattr(hub, "BOOT_SECONDS", 10.2)
    monkeypatch.setattr(core, "wait_ready", lambda vm, minutes: ready.wait(5))
    slow = live.boot("new-linux")
    assert slow["ok"] is False and "still starting after a timeout" in slow["error"]
    wait_until(lambda: live.booted() == ["linux-1"])
    ready.set()
    assert live.boot("linux-1") == {"ok": True, "id": "linux-1"}


def test_a_caller_with_patience_hears_of_a_slow_start_at_its_end(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify T3 Code's own limit counts for the guest too when it names one, and that something comes meanwhile, or its
    client hangs up.

    @agent claude-opus-5-6
    """
    ready = threading.Event()
    patience: list[float] = []
    monkeypatch.setattr(hub, "BOOT_SECONDS", 10)
    monkeypatch.setattr(hub, "BEAT_SECONDS", 0.05)
    monkeypatch.setattr(core, "wait_ready", lambda vm, minutes: patience.append(minutes * 60) or ready.wait(5))
    with live.request("/api/devices/boot", {"id": "new-linux"}, Prefer="wait=600") as response:
        assert response.read(3) == b"   "
        ready.set()
        assert json.load(response) == {"ok": True, "id": "linux-1"}
    assert patience == [pytest.approx(590)]


def test_a_vm_that_was_stopped_can_come_back(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify a slow shutdown holds back the next start, and a VM started outside the hub is shown and guarded again.

    @agent claude-opus-5-6
    """
    core.up_vm("mine", os_name="linux", keep=True)
    live.boot("new-linux")
    assert live.shut_down("linux-1") == {"ok": True}
    down, off = core.down_vm, threading.Event()
    monkeypatch.setattr(core, "down_vm", lambda name, **how: off.wait(5) and down(name, **how))
    stopping = threading.Thread(target=live.shut_down, args=("mine",))
    stopping.start()
    wait_until(lambda: live.booted() == [])
    assert live.boot("mine") == {"ok": False, "error": "mine is still shutting down; try again in a moment"}
    off.set()
    stopping.join()

    core.up_vm("mine")
    core.up_vm("linux-1", os_name="linux")
    assert live.booted() == ["linux-1", "mine"]
    assert live.boot("mine") == {"ok": True, "id": "mine"}
    monkeypatch.setattr(core, "host_memory", lambda: (GIB // 2, 32 * GIB))
    live.guard.look()
    assert live.booted() == ["mine"]


def test_a_vm_in_use_does_not_count_as_unused(live: Hub) -> None:
    """Verify a viewer, a running guest command and an SSH session all keep a VM, due 30 minutes after the last of them.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    vm = core.Vm("linux-1")
    live.age("linux-1", 31)
    with vm.in_use():
        live.guard.look(everything=True)
    with (vm.dir / "ctl" / "qga.lock").open("w") as command:
        core.fcntl.flock(command, core.fcntl.LOCK_EX)
        live.age("linux-1", 31)
        live.guard.look(everything=True)
    live.age("linux-1", 31)
    with socket.create_connection(live.screen.server_address):
        live.guard.look(everything=True)
    with live.video("linux-1") as video:
        chunk(video)
        live.age("linux-1", 31)
        live.guard.look(everything=True)
    wait_until(lambda: not DISPLAYS and not vm.busy())
    assert time.time() - vm.last_used() < 5
    live.age("linux-1", 29)
    live.guard.look(everything=True)
    assert live.booted() == ["linux-1"]
    live.age("linux-1", 31)
    live.guard.look(everything=True)
    assert live.booted() == []
    assert hub.STOPPED == {"linux-1": "stopped after 30 minutes without use"}


def test_a_forgotten_kept_vm_is_shut_down_with_its_disk_kept(live: Hub) -> None:
    """Verify a kept VM gives its memory back after 2 hours without use and starts from the same disk again.

    @agent claude-opus-5-6
    """
    core.up_vm("mine", os_name="linux", keep=True)
    (live.home / "runs" / "mine" / "storage" / "work").touch()
    live.age("mine", 119)
    live.guard.look(everything=True)
    assert live.booted() == ["mine"]
    live.age("mine", 121)
    live.guard.look(everything=True)
    assert live.booted() == [] and hub.STOPPED == {"mine": "stopped after 2 hours without use"}
    assert live.boot("mine") == {"ok": True, "id": "mine"}
    assert (live.home / "runs" / "mine" / "storage" / "work").exists()


def test_time_nobody_could_look_does_not_count_as_unused(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify a VM that was watched outlives a new hub, and one that ran while its host slept outlives the wake-up.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    live.age("linux-1", 31)
    hub.Guard().look(everything=True)
    assert live.booted() == ["linux-1"]

    slept = core.suspended()
    monkeypatch.setattr(core, "suspended", lambda: slept + 9 * 3600)
    live.age("linux-1", 9 * 60 + 10)
    live.guard.look(everything=True)
    assert live.booted() == ["linux-1"]
    assert 9 * 60 < core.Vm("linux-1").age() < 11 * 60


def test_a_vm_stays_while_its_snapshot_is_saved_or_restored(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify another VM's start does not clean up one that is off only because its disk is being copied.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    clone, copies = core.clone_dir, []

    def slow(source: Path, target: Path) -> None:
        clone(source, target)
        copies.append(target)
        if target.parent.name in ("signed-in.part", "linux-1"):
            assert live.boot("new-linux")["ok"]

    monkeypatch.setattr(core, "clone_dir", slow)
    core.snapshot_save("linux-1", "signed-in")
    core.snapshot_restore("linux-1", "signed-in")
    assert len(copies) == 4
    assert live.booted() == ["linux-1", "linux-2", "linux-3"]
    assert (live.home / "runs" / "linux-1" / "storage" / "golden.json").exists()
    core.snapshot_restore("case-2", "signed-in")
    assert core.Vm("case-2").disposable


def test_the_regular_check_deletes_what_a_vm_that_went_off_left(live: Hub) -> None:
    """Verify a disposable VM's disk goes 10 minutes after the VM shut down from inside, and that a kept one's stays.

    Whoever had it open may still close it, and never finds another VM under its name.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    core.up_vm("mine", os_name="linux", keep=True)
    broken = live.home / "runs" / "a" / "state.json"
    broken.parent.mkdir()
    broken.write_text("{")
    live.runtime.running.clear()
    live.guard.look(everything=True)
    assert (live.home / "runs" / "linux-1" / "storage").exists()
    for name in ("linux-1", "mine"):
        live.age(name, 11)
    live.guard.look(everything=True)
    assert sorted(path.name for path in (live.home / "runs").iterdir()) == ["a", "mine"]
    assert (live.home / "runs" / "mine" / "storage" / "golden.json").exists()
    broken.unlink()
    assert live.shut_down("linux-1") == {"ok": True}
    with live.video("linux-1") as video:
        assert chunk(video) == (hub.END, b'{"reason": "went off by itself"}')
    assert live.boot("new-linux") == {"ok": True, "id": "linux-2"}
    live.runtime.running.clear()
    assert live.boot("new-linux") == {"ok": True, "id": "linux-3"}


def test_a_disk_is_not_touched_while_it_is_copied(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify nothing starts, stops or sweeps a VM whose disk another process copies.

    @agent claude-opus-5-6
    """
    core.up_vm("mine", os_name="linux", keep=True)
    live.boot("new-linux")
    clone, refused = core.clone_dir, []

    def attempt(source: Path, target: Path) -> None:
        name = "mine" if target.parent.name == "signed-in.part" else target.parent.name
        for act in (lambda: core.up_vm(name, os_name="linux"), lambda: core.down_vm(name)):
            with pytest.raises(SystemExit, match=f"{name} is being started, stopped, saved or restored"):
                act()
            refused.append(name)
        core.sweep_stopped()
        clone(source, target)

    monkeypatch.setattr(core, "clone_dir", attempt)
    core.snapshot_save("mine", "signed-in")
    core.up_vm("linux-7", os_name="linux")
    assert refused == ["mine", "mine", "linux-7", "linux-7"]
    assert live.booted() == ["linux-1", "linux-7", "mine"]


def test_a_failed_snapshot_loses_neither_the_vm_nor_the_older_one(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify the VM runs on as before, or is kept when it cannot start again, whatever happens to the copy.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    core.snapshot_save("linux-1", "signed-in")
    monkeypatch.setattr(core, "clone_dir", lambda source, target: core.die("copying the disk failed: disk full"))
    with pytest.raises(SystemExit, match="disk full"):
        core.snapshot_save("linux-1", "signed-in")
    assert live.booted() == ["linux-1"]
    assert core.Vm("linux-1").disposable
    assert [path.name for path in (live.home / "snapshots").iterdir()] == ["signed-in"]

    monkeypatch.setattr(core, "host_memory", lambda: (2 * GIB, 32 * GIB))
    with pytest.raises(SystemExit, match="not enough free memory"):
        core.snapshot_save("linux-1", "signed-in")
    core.sweep_stopped()
    assert (live.home / "runs" / "linux-1" / "storage" / "golden.json").exists()
    assert [device["id"] for device in live.json("/api/devices")["simulators"] if device["version"] == "Kept VM"] == ["linux-1"]


def test_a_vm_whose_starter_dies_is_seen_or_swept(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify a container always has its state, and a copy without a container does not stay.

    @agent claude-opus-5-6
    """

    def die_after_run(*args: str, **how: Any) -> subprocess.CompletedProcess[str]:
        done = live.runtime(*args, **how)
        if args[0] == "run":
            raise KeyboardInterrupt
        return done

    with monkeypatch.context() as patched:
        patched.setattr(core, "run_runtime", die_after_run)
        with pytest.raises(KeyboardInterrupt):
            core.up_vm("linux-1", os_name="linux")
    assert live.booted() == ["linux-1"]
    live.age("linux-1", 31)
    live.guard.look(everything=True)
    assert live.booted() == [] and not (live.home / "runs" / "linux-1").exists()

    with monkeypatch.context() as patched:
        patched.setattr(core, "start_vm", mock.Mock(side_effect=KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            core.up_vm("linux-2", os_name="linux")
    assert (live.home / "runs" / "linux-2" / "storage").exists()
    core.sweep_stopped()
    assert not (live.home / "runs" / "linux-2").exists()


@pytest.mark.parametrize("state", [None, {"os": "linux", "units": "desk.service", "user": "Ada"}], ids=["lost", "misspelled"])
def test_a_folder_whose_state_is_lost_or_wrong_is_left_alone(live: Hub, state: dict[str, str] | None) -> None:
    """Verify the cleanups, a start and a stop keep the disk of a machine whose state leads nowhere for a while, or in which
    `unit` is misspelled.

    @agent claude-opus-5-6
    """
    own = live.home / "own"
    own.mkdir()
    (own / "disk.raw").write_text("mine")
    (own / "state.json").symlink_to(live.home / "moved.json")
    (live.home / "runs").mkdir()
    (live.home / "runs" / "desk").symlink_to(own)
    if state:
        (live.home / "moved.json").write_text(json.dumps(state))
        live.age("desk", 11)
    live.guard.look(everything=True)
    assert live.boot("new-linux") == {"ok": True, "id": "linux-1"}
    assert live.boot("desk")["ok"] is False
    for act in (lambda: core.up_vm("desk", os_name="linux"), lambda: core.down_vm("desk"), lambda: core.discard("desk")):
        with contextlib.suppress(SystemExit):
            act()
        assert (own / "disk.raw").read_text() == "mine"
    with pytest.raises(SystemExit, match="desk has files but no valid state.json"):
        core.down_vm("desk")
    assert "linux-1" in core.list_state()


def test_a_silent_runtime_is_no_reason_to_delete_a_vm(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify a VM whose state is unknown keeps its disk, and that T3 Code gets an error and not a list without it.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    live.runtime.silent = True
    for act in (core.sweep_stopped, lambda: core.down_vm("linux-1")):
        with pytest.raises(RuntimeError, match="docker does not answer: .* no such file or directory"):
            act()
    with pytest.raises(HTTPError) as unknown:
        live.json("/api/devices")
    assert unknown.value.code == 503
    live.guard.look(everything=True)
    live.runtime.silent = False
    assert live.booted() == ["linux-1"]
    assert (live.home / "runs" / "linux-1" / "storage").exists()


def test_two_data_directories_do_not_take_each_others_vms(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify names are shared with the VMs of another directory, but not the VMs themselves.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    with monkeypatch.context() as patched:
        patched.setenv("AGENT_VM_HOME", str(live.home / "second"))
        (live.home / "second").mkdir()
        (live.home / "second" / "golden").symlink_to(live.home / "golden")
        assert not core.Vm("linux-1").running()
        for act in (lambda: core.up_vm("linux-1", os_name="linux"), lambda: core.down_vm("linux-1")):
            with pytest.raises(SystemExit, match="the name linux-1 is taken by a VM in "):
                act()
        assert live.boot("new-linux") == {"ok": True, "id": "linux-2"}
        core.sweep_stopped()
    assert list(live.runtime.running) == ["vm-linux-1", "vm-linux-2"]
    assert live.booted() == ["linux-1"]


def test_what_others_take_during_a_start_does_not_count_as_free(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify free memory is read after the other VMs' use, and once more when the new VM runs.

    @agent claude-opus-5-6
    """
    free = [30 * GIB]
    monkeypatch.setattr(core, "host_memory", lambda: (free[0], 32 * GIB))
    live.boot("new-linux")

    def grow(after: str, left: int) -> Callable[..., subprocess.CompletedProcess[str]]:
        def run(*args: str, **how: Any) -> subprocess.CompletedProcess[str]:
            done = live.runtime(*args, **how)
            free[0] = left if args[0] == after else free[0]
            return done

        return run

    for after, left, refusal in (("stats", 8 * GIB, "3.0 GiB of it promised"), ("run", 4 * GIB, "at the same moment")):
        free[0] = 30 * GIB
        with monkeypatch.context() as patched:
            patched.setattr(core, "run_runtime", grow(after, left))
            assert refusal in live.boot("new-linux")["error"]
        assert list(live.runtime.running) == ["vm-linux-1"]
        assert [path.name for path in (live.home / "runs").iterdir()] == ["linux-1"]


def test_a_screen_too_large_to_hold_is_not_read(live: Hub) -> None:
    """Verify a guest that sets a huge resolution gets an answer that says so, and costs the hub no memory.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    live.screen.width, live.screen.height = 8192, 7168
    reason = "its screen of 8192x7168 is too large to show"
    with live.video("linux-1") as video:
        while (last := chunk(video))[0] != hub.END:
            assert last == (hub.KEEP_ALIVE, b"")
        assert json.loads(last[1]) == {"reason": reason}
    with live.control("linux-1") as viewer, pytest.raises(ConnectionClosed) as closed:
        viewer.recv()
    assert closed.value.rcvd.reason == reason
    with pytest.raises(RuntimeError, match="8192x7168 is too large"):
        vnc_capture_image(live.screen.server_address[1])
    assert live.booted() == ["linux-1"]


def test_a_unix_socket_serves_the_hub_without_a_port(tmp_path: Path) -> None:
    """Verify `agent-vm hub --socket` answers on the socket alone, for requests and WebSockets, and wants the token.

    @agent claude-opus-5-6
    """
    path = tmp_path / "hub.sock"
    environment = {**os.environ, "AGENT_VM_HOME": str(tmp_path), "AGENT_VM_HUB_TOKEN": TOKEN}
    served = subprocess.Popen([sys.executable, "-m", "agent_vm.cli", "hub", "--socket", str(path)], env=environment)

    def ask(target: str, *headers: str) -> bytes:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(5)
            client.connect(str(path))
            client.sendall("\r\n".join([f"GET {target} HTTP/1.1", "Host: hub", *headers, "", ""]).encode())
            return client.recv(4096)

    try:
        with socket.socket(socket.AF_UNIX) as client:
            wait_until(lambda: client.connect_ex(str(path)) == 0, seconds=30)
        known = f"Authorization: Bearer {TOKEN}"
        assert ask("/api/devices", known).startswith(b"HTTP/1.1 200")
        assert ask("/api/devices").startswith(b"HTTP/1.1 401")
        upgrade = ("Connection: Upgrade", "Upgrade: websocket", "Sec-WebSocket-Version: 13", "Sec-WebSocket-Key: " + "A" * 22 + "==")
        assert ask("/vendor/serve-sim/helper/ws?device=x", known, *upgrade).startswith(b"HTTP/1.1 101")
        inodes = {link.resolve().name for link in Path(f"/proc/{served.pid}/fd").iterdir()}
        listening = [line.split()[9] for line in Path("/proc/net/tcp").read_text().splitlines()[1:] if line.split()[3] == "0A"]
        assert not inodes & {f"socket:[{inode}]" for inode in listening}
    finally:
        served.terminate()
        served.wait(10)


def test_nothing_answers_without_the_token(live: Hub) -> None:
    """Verify every kind of endpoint is closed to a caller with another token.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    for path in ("/api/devices", "/vendor/serve-sim/helper/linux-1/stream.avcc", "/vendor/serve-sim/api/screenshot", "/mcp"):
        for token in ("", "x" * 40, "tökén"):
            with pytest.raises(HTTPError) as refused:
                live.request(path, token=token)
            assert refused.value.code == 401
    with pytest.raises(InvalidStatus), live.control("linux-1", token="x" * 40):
        pass
    assert not live.screen.open


def test_names_cannot_leave_their_folder(live: Hub) -> None:
    """Verify device, VM and snapshot names are single path segments of something that exists.

    @agent claude-opus-5-6
    """
    outside = live.home / "elsewhere"
    outside.mkdir()
    (outside / "state.json").write_text(json.dumps({"os": "linux", "ports": {"vnc": 1}}))
    (outside / "snapshot.json").write_text(json.dumps({"os": "linux", "tag": "x"}))
    for device in ("../elsewhere", "new-../../elsewhere", "from-../elsewhere", "from-", "new-plan9", "..", ""):
        assert live.boot(device)["ok"] is False
    assert live.shut_down("../elsewhere")["ok"] is False
    for name in ("..", "..%2Felsewhere", "nobody"):
        with pytest.raises(HTTPError) as missing:
            live.video(name)
        assert missing.value.code == 404
    for call in (
        lambda: core.Vm("../elsewhere"),
        lambda: core.snapshot_delete("../elsewhere"),
        lambda: core.up_vm("w1", from_snapshot="../elsewhere"),
    ):
        with pytest.raises(SystemExit):
            call()
    assert outside.exists()
    assert live.runtime.running == {}


def test_a_container_that_does_not_stop_keeps_its_disk(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify `docker rm` gets no option it lacks, and that a VM which still runs is reported and not deleted.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    stubborn = live.runtime.running["vm-linux-1"]

    def refuse(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if args[0] == "rm":
            return subprocess.CompletedProcess(args, 1, "", "device or resource busy")
        return live.runtime(*args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(core, "run_runtime", refuse)
        assert live.shut_down("linux-1") == {"ok": False, "error": "linux-1 is still running: device or resource busy"}
    assert live.runtime.running == {"vm-linux-1": stubborn}
    assert live.booted() == ["linux-1"]
    assert live.shut_down("linux-1") == {"ok": True}
    assert ("rm", "-f", "vm-linux-1") in live.runtime.calls
    assert live.booted() == []


class Computer:
    """Somebody's own Windows machine: a stand-in for its systemd units, its picture from inside and its input channel.

    @agent claude-opus-5-6
    """

    def __init__(self) -> None:
        self.units = {"studio.service": "inactive", "studio-gpu.service": "inactive"}
        self.colour = "navy"
        self.events: list[dict[str, Any]] = []
        self.rows: list[list[str]] = []
        self.asked = 0
        self.free = threading.Event()
        self.free.set()
        self.stop_allowed = threading.Event()
        folder = core.runs_dir() / "studio"
        folder.mkdir(parents=True)
        state = {"os": "windows", "unit": "studio.service", "user": "Sam", "keep": True, "ram": "3G"}
        about = {"label": "Sam's Windows", "note": "Mute it first.", "occupied": {"studio-gpu.service": "it has the whole GPU"}}
        (folder / "state.json").write_text(json.dumps({**state, **about}))

    def systemctl(self, action: str, unit: str, user: bool = True) -> subprocess.CompletedProcess[str]:
        assert user or unit == "studio-gpu.service"
        if action == "start":
            self.units[unit] = "active"
        elif action == "stop":
            self.units[unit] = "deactivating"
            self.stop_allowed.wait(5)
            self.units[unit] = "inactive"
        state = self.units[unit]
        return subprocess.CompletedProcess([], 0 if state == "active" else 3, f"{state}\n", "")

    def picture(self, vm: core.Vm, jpeg: bool = False) -> bytes:
        assert jpeg and vm.name == "studio"
        out = io.BytesIO()
        Image.new("RGB", (640, 360), self.colour).save(out, "JPEG")
        return out.getvalue()

    def paste(self, vm: core.Vm, text: str) -> None:
        if text == "refused":
            core.die("pasting failed: the clipboard is busy")
        self.events.append({"type": "paste", "data": text})

    @contextlib.contextmanager
    def helper(self, vm: core.Vm) -> Iterator[Any]:
        """Take what goes to Windows in one request."""
        row: list[dict[str, Any]] = []
        yield mock.Mock(call=lambda command, events: row.extend(events))
        self.rows.append([e["data"]["key"]["data"] if e["type"] == "key" else e["data"] for e in row])
        self.events += row

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        pass

    def call(self, command: str, events: list[dict[str, Any]]) -> None:
        assert command == "input-send-event"
        self.asked += 1
        self.free.wait(5)
        self.events += events


@pytest.fixture
def computer(monkeypatch: pytest.MonkeyPatch, live: Hub) -> Computer:
    """A permanent machine next to the hub's images.

    @agent claude-opus-5-6
    """
    machine = Computer()
    monkeypatch.setattr(core, "systemctl", machine.systemctl)
    monkeypatch.setattr(core, "unit_memory", lambda unit: GIB)
    monkeypatch.setattr(display, "capture_desktop", machine.picture)
    monkeypatch.setattr(display, "controls", lambda vm: machine)
    monkeypatch.setattr(display, "paste_text", machine.paste)
    monkeypatch.setattr(display, "GuestInput", machine.helper)
    return machine


def listed(live: Hub) -> dict[str, Any]:
    """Return the permanent machine as T3 Code sees it.

    @agent claude-opus-5-6
    """
    return next(d for d in live.json("/api/devices")["simulators"] if d["id"] == "studio")


def test_a_permanent_machine_is_shown_as_somebodys_own(live: Hub, computer: Computer) -> None:
    """Verify its label and note reach the panel and the agents, who are told that they may not turn it off.

    @agent claude-opus-5-6
    """
    shown = listed(live)
    assert (shown["name"], shown["version"], shown["booted"]) == ("Sam's Windows", "Permanent", False)
    tool = shown["agentTool"]
    assert tool["mayShutDown"] is False
    assert "Mute it first." in tool["guide"] and "as user Sam" in tool["guide"] and "only detaches" in tool["guide"]
    assert "shutdown: true" not in tool["guide"]
    hint = "A UAC prompt takes no clicks or keys from here"
    far = core.Vm("far")
    far.state = {"os": "windows", "ssh": "Sam@far", "user": "Sam"}
    assert hint in hub.guide(far) and hint not in tool["guide"]


def test_a_permanent_machine_is_watched_and_driven_from_inside(live: Hub, computer: Computer) -> None:
    """Verify its picture, mouse, keys and any pasted text go through the machine itself, in their order.

    @agent claude-opus-5-6
    """
    assert live.boot("studio") == {"ok": True, "id": "studio"}
    assert live.booted() == ["studio"]
    with live.video("studio") as video, live.control("studio") as viewer:
        tag, jpeg = chunk(video)
        assert tag == hub.SEED and Image.open(io.BytesIO(jpeg)).size == (640, 360)
        computer.colour = "red"
        while chunk(video)[0] != hub.SEED:
            pass
        screen = json.loads(viewer.recv()[1:])
        assert screen == {"width": 640, "height": 360, "orientation": "landscape_left"}
        viewer.recv()
        viewer.send(message(hub.TOUCH, type="begin", x=0.5, y=1))
        viewer.send(message(hub.TOUCH, type="end", x=0.5, y=1))
        viewer.send(message(hub.KEY, type="down", usage=0x04))
        viewer.send(message(hub.KEY, type="up", usage=0x04))
        viewer.send(message(hub.PASTE, requestId=7, text="Grüße, z!"))
        viewer.send(message(hub.PASTE, requestId=8, text="refused"))
        viewer.send(message(hub.KEY, type="down", usage=0x05))
        viewer.send(message(hub.KEY, type="up", usage=0x05))
        assert json.loads(viewer.recv()[1:]) == {"requestId": 7, "ok": True}
        assert json.loads(viewer.recv()[1:]) == {"requestId": 8, "ok": False}
        viewer.send(message(hub.PASTE, requestId=9, text="ä"))
        assert json.loads(viewer.recv()[1:]) == {"requestId": 9, "ok": True}
        wait_until(lambda: computer.events[-1] == {"type": "letter", "data": "ä"})
        viewer.send(message(hub.PASTE, requestId=10, text="😀"))
        assert json.loads(viewer.recv()[1:]) == {"requestId": 10, "ok": True}
        assert computer.events.pop() == {"type": "paste", "data": "😀"}
    assert {"type": "abs", "data": {"axis": "y", "value": 32767}} in computer.events
    pressed = [e["data"] for e in computer.events if e["type"] == "btn"]
    assert pressed == [{"button": "left", "down": True}, {"button": "left", "down": False}]
    typed = [(e["data"]["key"]["data"], e["data"]["down"]) if e["type"] == "key" else e["data"] for e in computer.events[-6:]]
    assert typed == [("a", True), ("a", False), "Grüße, z!", ("b", True), ("b", False), "ä"]


def test_a_viewer_who_leaves_a_busy_machine_holds_no_key_down(live: Hub, computer: Computer) -> None:
    """Verify what a viewer sent while the machine was slow still arrives once it left, without repeated moves.

    @agent claude-opus-5-6
    """
    live.boot("studio")
    with live.control("studio") as viewer:
        viewer.recv()
        viewer.recv()
        computer.free.clear()
        viewer.send(message(hub.KEY, type="down", usage=0xE1))
        wait_until(lambda: computer.asked == 1)
        viewer.send(message(hub.SCROLL, x=0.5, y=0.5, dx=0, dy=0.3))
        wait_until(lambda: DISPLAYS["studio"].inputs.qsize() == 8)
    wait_until(lambda: "studio" not in DISPLAYS)
    computer.free.set()
    wait_until(lambda: len(computer.events) == 8)
    seen = [(e["data"].get("button") or e["data"].get("axis") or "shift", e["data"].get("down")) for e in computer.events]
    notch = [("wheel-down", True), ("wheel-down", False)]
    assert seen == [("shift", True), ("x", None), ("y", None), *notch, *notch, ("shift", False)]


def test_symbols_typed_fast_reach_windows_together(live: Hub, computer: Computer) -> None:
    """Verify the keys around them share one request, except those QEMU has to press or release itself.

    T3 Code lets go of the Shift key around every symbol it sends as text.

    @agent claude-opus-5-6
    """
    live.boot("studio")
    shift, b = 0xE1, 0x05
    keys = [("up", shift), "!", ("down", shift), ("up", shift), "?", ("down", b), ("up", b), ("down", shift), "ä", ("up", shift)]
    with live.control("studio") as viewer:
        viewer.recv()
        viewer.recv()
        computer.free.clear()
        viewer.send(message(hub.KEY, type="down", usage=shift))
        wait_until(lambda: computer.asked == 1)
        for key in keys:
            text = isinstance(key, str)
            viewer.send(message(hub.PASTE, requestId=1, text=key) if text else message(hub.KEY, type=key[0], usage=key[1]))
        wait_until(lambda: DISPLAYS["studio"].inputs.qsize() == len(keys))
        computer.free.set()
        wait_until(lambda: len(computer.events) == 1 + len(keys))
    assert computer.rows == [["!", "shift", "shift", "?", "b", "b", "shift", "ä", "shift"]]
    typed = [e["data"] if e["type"] == "letter" else (e["data"]["key"]["data"], e["data"]["down"]) for e in computer.events]
    assert typed[:4] == [("shift", True), ("shift", False), "!", ("shift", True)]

    screen = display.GuestDisplay.__new__(display.GuestDisplay)
    screen.held = {"ctrl"}
    down, up = ([{"type": "key", "data": {"key": {"data": "b"}, "down": pressed}}] for pressed in (True, False))
    letter, release = [{"type": "letter", "data": "?"}], [{"type": "key", "data": {"key": {"data": "ctrl"}, "down": False}}]
    assert screen.along([letter, down, up, down]) == 3
    assert screen.along([letter, letter, release, letter]) == 2


def test_every_key_reaches_a_machine_on_another_host() -> None:
    """Verify each key T3 Code can send has a Windows key code.

    @agent claude-opus-5-6
    """
    for code in display.QCODES.values():
        assert virtual_key(code)


def test_a_picture_that_stays_away_ends_the_stream_with_the_reason(
    monkeypatch: pytest.MonkeyPatch, live: Hub, computer: Computer
) -> None:
    """Verify a picture that fails for a moment only stands still, and that a key is released although the picture ended first.

    @agent claude-opus-5-6
    """
    live.boot("studio")
    failed: list[bool] = []
    locked = threading.Event()

    def picture(vm: core.Vm, jpeg: bool = False) -> bytes:
        if locked.is_set():
            failed.append(True)
            core.die("capturing the desktop failed: " + "ungültig " * 12)
        return computer.picture(vm, jpeg)

    monkeypatch.setattr(display, "capture_desktop", picture)
    with live.video("studio") as video, live.control("studio") as viewer:
        assert chunk(video)[0] == hub.SEED
        viewer.recv()
        viewer.recv()
        viewer.send(message(hub.KEY, type="down", usage=0xE1))
        wait_until(lambda: len(computer.events) == 1)
        locked.set()
        wait_until(lambda: failed)
        computer.colour = "red"
        locked.clear()
        while chunk(video)[0] != hub.SEED:
            pass
        monkeypatch.setattr(display, "PATIENCE", 0)
        locked.set()
        while (last := chunk(video))[0] != hub.END:
            pass
        reason = json.loads(last[1])["reason"]
        assert reason.startswith("Sam's Windows gives no picture: capturing the desktop failed: ungültig")
        with pytest.raises(ConnectionClosed) as closed:
            viewer.recv()
        assert closed.value.rcvd.code == 4001 and len(closed.value.rcvd.reason) > 100
        assert reason.startswith(closed.value.rcvd.reason)
    wait_until(lambda: len(computer.events) == 2)
    assert [e["data"]["down"] for e in computer.events] == [True, False]


def test_a_permanent_machine_comes_back_after_a_slow_shutdown(live: Hub, computer: Computer) -> None:
    """Verify it cannot start while it shuts down, and is shown again when somebody starts it elsewhere.

    @agent claude-opus-5-6
    """
    live.boot("studio")
    stopping = threading.Thread(target=live.shut_down, args=("studio",))
    stopping.start()
    wait_until(lambda: listed(live)["version"] == "Permanent, shutting down")
    assert not listed(live)["booted"] and "still shutting down" in live.boot("studio")["error"]
    computer.stop_allowed.set()
    stopping.join()
    assert listed(live)["version"] == "Permanent"
    computer.units["studio.service"] = "active"
    assert listed(live)["booted"] and live.boot("studio") == {"ok": True, "id": "studio"}


def test_a_permanent_machine_is_not_started_twice_or_without_memory(
    monkeypatch: pytest.MonkeyPatch, live: Hub, computer: Computer
) -> None:
    """Verify another service that runs the same disk, and a host without room for it, both refuse the start.

    @agent claude-opus-5-6
    """
    computer.units["studio-gpu.service"] = "active"
    assert listed(live)["version"] == "Permanent, it has the whole GPU"
    assert live.boot("studio") == {"ok": False, "error": "Sam's Windows cannot start: it has the whole GPU"}
    computer.units["studio-gpu.service"] = "inactive"
    monkeypatch.setattr(core, "host_memory", lambda: (4 * GIB, 16 * GIB))
    assert "not enough free memory" in live.boot("studio")["error"]
    assert computer.units["studio.service"] == "inactive"


def test_memory_a_permanent_machine_has_yet_to_take_is_not_given_away(
    monkeypatch: pytest.MonkeyPatch, live: Hub, computer: Computer
) -> None:
    """Verify a VM that starts next to it leaves it what it was promised.

    @agent claude-opus-5-6
    """
    live.boot("studio")
    monkeypatch.setattr(core, "host_memory", lambda: (8 * GIB, 16 * GIB))
    assert live.boot("new-linux")["error"].endswith("only 8.0 GiB is free, 4.0 GiB of it promised to running VMs")


def test_the_hub_never_stops_a_permanent_machine_by_itself(
    monkeypatch: pytest.MonkeyPatch, live: Hub, computer: Computer
) -> None:
    """Verify neither its age nor a host without memory touches somebody's own computer.

    @agent claude-opus-5-6
    """
    live.boot("studio")
    live.age("studio", 24 * 60)
    monkeypatch.setattr(core, "host_memory", lambda: (0, 16 * GIB))
    live.guard.look(everything=True)
    assert live.booted() == ["studio"]


def test_a_machine_that_gives_no_answer_does_not_hold_up_the_list(monkeypatch: pytest.MonkeyPatch, live: Hub) -> None:
    """Verify a computer on another host that is off or hangs counts as off, while the other VMs are shown.

    One that answered a moment ago is only busy, and no list asks it again before it has.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    folder = live.home / "runs" / "far"
    folder.mkdir()
    (folder / "state.json").write_text(json.dumps({"os": "windows", "ssh": "Sam@far", "user": "Sam"}))
    looks: list[str] = []
    answers = threading.Event()
    off = False
    monkeypatch.setattr(core, "guest_ready", lambda vm: looks.append(vm.name) or answers.wait(9) and not off)
    monkeypatch.setattr(hub, "LOOK_SECONDS", 0.3)
    assert live.booted() == ["linux-1"]
    assert live.booted() == ["linux-1"] and looks == ["far"]
    answers.set()
    wait_until(lambda: live.booted() == ["far", "linux-1"])
    answers.clear()
    assert live.booted() == ["far", "linux-1"]
    monkeypatch.setitem(hub.ANSWERED, "far", time.monotonic() - 61)
    assert live.booted() == ["linux-1"]
    answers.set()
    wait_until(lambda: live.booted() == ["far", "linux-1"])
    off = True
    assert live.booted() == ["linux-1"]
    answers.clear()
    assert live.booted() == ["linux-1"]
    answers.set()


@pytest.mark.parametrize(
    ("state", "mistake"),
    [
        ({"os": "win11"}, "KeyError('win11')"),
        ({"occupied": ["gpu.service"]}, "AttributeError"),
        ({"unit": "", "units": "desk.service"}, "it names neither a unit nor an ssh target"),
    ],
)
def test_a_mistake_in_a_state_written_by_hand_hides_no_other_vm(live: Hub, state: dict[str, Any], mistake: str) -> None:
    """Verify the machine is listed as off with what is wrong, next to the VMs that run.

    @agent claude-opus-5-6
    """
    live.boot("new-linux")
    folder = live.home / "runs" / "desk"
    folder.mkdir()
    (folder / "state.json").write_text(json.dumps({"unit": "desk.service", "label": "Desk", **state}))
    shown = {device["id"]: device for device in live.json("/api/devices")["simulators"]}
    assert shown["linux-1"]["booted"]
    assert shown["desk"]["name"] == "Desk" and not shown["desk"]["booted"] and mistake in shown["desk"]["version"]
    assert {"desk", "linux-1"} <= set(core.list_state().split())
