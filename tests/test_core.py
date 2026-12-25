"""Unit tests for agent-vm core helpers, UI matching, input mapping, screen encoding, and CLI."""

from __future__ import annotations

import base64
import fcntl
import json
import os
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from PIL import Image

from agent_vm import cli, core, screen, setup, ui
from agent_vm import input as vm_input
from agent_vm.limits import GIB


def test_home_dir_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify AGENT_VM_HOME and fallback LOCAL_CI_VM_HOME resolution.

    @agent gemini-4-neon
    """
    monkeypatch.setenv("AGENT_VM_HOME", str(tmp_path / "avm"))
    monkeypatch.setenv("LOCAL_CI_VM_HOME", str(tmp_path / "legacy"))
    assert core.home_dir() == tmp_path / "avm"

    monkeypatch.delenv("AGENT_VM_HOME")
    assert core.home_dir() == tmp_path / "legacy"


def test_qcode_and_text_keys() -> None:
    """Verify US-layout key translation and key aliases.

    @agent gemini-4-neon
    """
    assert vm_input.qcode("Enter") == "ret"
    assert vm_input.qcode("cmd") == "meta_l"
    assert vm_input.qcode("esc") == "esc"
    assert list(vm_input.text_keys("Ab1! ")) == [
        ["shift", "a"],
        ["b"],
        ["1"],
        ["shift", "1"],
        ["spc"],
    ]


def test_parse_ui_lines_and_multi_target_matching() -> None:
    """Verify UI line deduplication, bounds filtering, and OR target matching.

    @agent gemini-4-neon
    """
    raw = (
        "100\t200\tButton\tLaunch LiquidBounce\n"
        "100\t200\tButton\tLaunch LiquidBounce\n"
        "-2147483384\t50\ttext\tOffscreen garbage\n"
        "300\t400\tpush button\tContinue\n"
        "350\t420\ttext\tContinue downloading\n"
    )
    els = ui.parse_ui_lines(raw)
    assert len(els) == 3
    hit = ui.match_element(els, "Missing|Continue")
    assert hit is not None
    assert hit["x"] == 300 and hit["y"] == 400 and hit["role"] == "push button" and hit["name"] == "Continue"
    assert ui.match_element(els, "launch", role="button")["x"] == 100  # type: ignore[index]
    assert ui.match_element(els, "nonexistent") is None


def test_snapshot_formatting_interactive_and_staleness() -> None:
    """Verify interactive_only filtering preserves indices and rejects stale snapshot_ids.

    @agent gemini-4-neon
    """
    vm = core.Vm("snap-test")
    vm.state = {"os": "windows"}
    payload = {
        "ok": True,
        "windows": [{"name": "Calculator", "x": 100, "y": 50, "w": 320, "h": 500, "focused": True, "pid": 42}],
        "elements": [
            {"id": 1, "x": 150, "y": 100, "w": 80, "h": 20, "role": "text", "name": "Static label", "window": "Calculator", "actions": [], "editable": False},
            {"id": 2, "x": 160, "y": 200, "w": 60, "h": 40, "role": "button", "name": "Seven", "window": "Calculator", "actions": ["invoke"], "editable": False},
            {"id": 3, "x": 200, "y": 140, "w": 180, "h": 30, "role": "edit", "name": "Search", "window": "Calculator", "value": "hello", "actions": ["set_value"], "editable": True},
        ],
    }
    with mock.patch("agent_vm.ui._windows_rpc", return_value=payload):
        snap = ui.snapshot_ui(vm, window="Calculator")

    compact = ui.format_snapshot(snap, window="Calculator", interactive_only=True)
    assert f"snapshot {snap.snapshot_id}" in compact
    assert "Static label" not in compact
    assert "#2 160,200 button Seven [invoke]" in compact
    assert "#3 200,140 edit Search = 'hello' [set_value]" in compact

    full = ui.format_snapshot(snap, window="Calculator", interactive_only=False)
    assert "#1 150,100 text Static label" in full
    assert "#2 160,200 button Seven [invoke]" in full

    # Cached lookup succeeds with matching snapshot_id and fails on stale snapshot_id
    assert ui.get_cached_element(vm, 2, snapshot_id=snap.snapshot_id)["name"] == "Seven"
    with pytest.raises(ValueError, match="stale snapshot_id"):
        ui.get_cached_element(vm, 2, snapshot_id="s-old")

    ui.clear_snapshot(vm.name)
    with pytest.raises(ValueError, match="no cached UI snapshot"):
        ui.get_cached_element(vm, 2)


def test_semantic_actions_and_set_value() -> None:
    """Verify perform_action and set_element_value route cleanly with readback status.

    @agent gemini-4-neon
    """
    vm = core.Vm("sem-test")
    vm.state = {"os": "linux"}
    tree_payload = {
        "ok": True,
        "windows": [{"name": "Notes", "app": "mousepad", "x": 10, "y": 20, "w": 500, "h": 400, "focused": True, "pid": 9}],
        "elements": [
            {"id": 7, "x": 50, "y": 60, "w": 80, "h": 30, "role": "push button", "name": "Save", "window": "Notes", "actions": ["click"], "editable": False},
            {"id": 8, "x": 120, "y": 140, "w": 300, "h": 200, "role": "text", "name": "Editor", "window": "Notes", "actions": ["set_value"], "editable": True},
        ],
    }
    with mock.patch("agent_vm.ui._linux_rpc", side_effect=[tree_payload, {"ok": True, "action": "click"}]) as rpc_mock:
        res = ui.perform_action(vm, text="Save", window="Notes")
        assert res["ok"] is True and res["action"] == "click"
        assert rpc_mock.call_args_list[1].args[1] == {"op": "invoke", "id": 7, "action": ""}

    with mock.patch("agent_vm.ui._linux_rpc", return_value={"ok": True, "verified": True, "password": False, "value": "Grüß Gott!"}):
        snap = ui.UI_SNAPSHOTS[vm.name]
        res2 = ui.set_element_value(vm, "Grüß Gott!", element_index=8, snapshot_id=snap.snapshot_id)
        assert res2["ok"] is True and res2["verified"] is True and res2["value"] == "Grüß Gott!"
    ui.clear_snapshot(vm.name)


def test_windows_gets_an_index_with_its_snapshot() -> None:
    """Verify the helper can refuse an index of a tree that somebody else's look replaced meanwhile.

    @agent claude-opus-5-6
    """
    vm = core.Vm("desk")
    vm.state = {"os": "windows"}
    save = {"id": 7, "x": 50, "y": 60, "role": "button", "name": "Save", "actions": ["invoke"]}
    with mock.patch("agent_vm.ui._windows_rpc", side_effect=[{"ok": True, "tree": "t1", "elements": [save]}, {"ok": True}, {"ok": True}]) as rpc:
        ui.snapshot_ui(vm)
        ui.perform_action(vm, element_index=7)
        ui.set_element_value(vm, "x", element_index=7)
    assert [call.args[1]["tree"] for call in rpc.call_args_list[1:]] == ["t1", "t1"]
    ui.clear_snapshot(vm.name)


def test_doctor_json_schema() -> None:
    """Verify structured doctor_data and doctor_report(as_json=True) output valid JSON with expected keys.

    @agent gemini-4-neon
    """
    ok, raw = setup.doctor_report(as_json=True)
    data = json.loads(raw)
    assert isinstance(ok, bool)
    assert data["ok"] == ok
    for key in ("kvm", "runtime", "gpu", "storage", "capacity", "ffmpeg", "goldens", "snapshots", "blockers"):
        assert key in data
    assert set(data["goldens"].keys()) == set(core.OS_SPECS.keys())


def test_encode_image_jpeg_png_crop_and_diff() -> None:
    """Verify JPEG/PNG encoding, cropping, and visual diff change detection.

    @agent gemini-4-neon
    """
    img1 = Image.new("RGB", (640, 400), color=(20, 40, 80))
    img2 = Image.new("RGB", (640, 400), color=(200, 180, 60))

    raw_jpg, mime_jpg, size_jpg = screen.encode_image(img1, fmt="jpeg")
    assert mime_jpg == "image/jpeg"
    assert size_jpg == (640, 400)
    assert len(raw_jpg) > 100

    raw_crop, mime_png, size_crop = screen.encode_image(img1, fmt="png", crop=(100, 50, 200, 120))
    assert mime_png == "image/png"
    assert size_crop == (200, 120)
    assert raw_crop.startswith(b"\x89PNG")

    assert screen.visual_diff(img1, img1) == 0.0
    assert screen.visual_diff(img1, img2) > 0.3

    screen.LAST_THUMB.clear()
    changed1, _ = screen.check_changed("t1", img1)
    changed2, _ = screen.check_changed("t1", img1)
    changed3, _ = screen.check_changed("t1", img2)
    assert changed1 is True
    assert changed2 is False
    assert changed3 is True


def test_export_gif_and_annotation(tmp_path: Path) -> None:
    """Verify click-annotated frame rendering and GIF compilation.

    @agent gemini-4-neon
    """
    frames = [
        screen.RecordedFrame(1.0, Image.new("RGB", (640, 400), (24, 30, 48)), caption="open app", cursor=(320, 200), clicked=True),
        screen.RecordedFrame(1.6, Image.new("RGB", (640, 400), (40, 90, 140)), caption="type 'TestUser'"),
    ]
    out = screen.export_gif(frames, tmp_path / "demo.gif", width=480, badge="Linux")
    assert out.exists()
    assert out.read_bytes().startswith(b"GIF8")


def test_guest_command_user_context() -> None:
    """Verify Windows CI_HOME injection and Linux user/cwd handling.

    @agent gemini-4-neon
    """
    win = core.Vm("w1")
    win.state = {"os": "windows"}
    exe, args = core.guest_command(win, "Get-ChildItem", cwd=r"C:\ci")
    assert exe == "powershell.exe"
    assert "$env:CI_HOME = 'C:\\Users\\ci'" in args[-1]
    assert "Set-Location -LiteralPath 'C:\\ci'" in args[-1]

    lin = core.Vm("l1")
    lin.state = {"os": "linux"}
    exe_l, args_l = core.guest_command(lin, "whoami", user="ci", cwd="/home/ci")
    assert exe_l == "/bin/sh"
    assert "sudo -u ci" in args_l[-1]
    assert "/home/ci" in args_l[-1]


def test_setup_mcp_print() -> None:
    """Verify MCP config snippet generation.

    @agent gemini-4-neon
    """
    out = setup.setup_mcp("print", home_override="/tmp/vm-home")
    data = json.loads(out)
    entry = data["mcpServers"]["agent-vm"]
    assert entry["type"] == "stdio"
    assert entry["env"]["AGENT_VM_HOME"] == "/tmp/vm-home"


def test_cli_parser_verbs() -> None:
    """Verify CLI parser recognizes core verbs and flags.

    @agent gemini-4-neon
    """
    parser = cli.build_parser()
    assert parser.parse_args(["doctor"]).verb == "doctor"
    assert parser.parse_args(["doctor", "--json"]).json is True
    assert parser.parse_args(["windows", "w1"]).verb == "windows"
    assert parser.parse_args(["focus", "w1", "Calculator"]).window == "Calculator"
    ns_act = parser.parse_args(["action", "w1", "--index", "5", "--snapshot", "s1", "--verb", "invoke"])
    assert ns_act.index == 5 and ns_act.snapshot == "s1" and ns_act.verb == "invoke"
    ns_sv = parser.parse_args(["set-value", "w1", "Grüß Gott", "--text", "Search", "--window", "App"])
    assert ns_sv.value == "Grüß Gott" and ns_sv.text == "Search" and ns_sv.window == "App"
    ns_ui = parser.parse_args(["ui", "w1", "--window", "Calc", "--all"])
    assert ns_ui.window == "Calc" and ns_ui.all is True
    ns_ss = parser.parse_args(["screenshot", "w1", "out.png", "--window", "Calc", "--focus"])
    assert ns_ss.window == "Calc" and ns_ss.focus is True
    ns = parser.parse_args(["up", "w1", "--os", "windows", "--from", "base-1", "--keep"])
    assert ns.from_snapshot == "base-1"
    assert ns.keep is True
    ns2 = parser.parse_args(["snapshot", "save", "clean", "w1", "--no-restart"])
    assert ns2.action == "save" and ns2.tag == "clean" and ns2.name == "w1" and ns2.no_restart is True


def test_run_batch_stops_on_error() -> None:
    """Verify batch execution records completed steps and aborts cleanly on failure.

    @agent gemini-4-neon
    """
    vm = core.Vm("mock")
    vm.state = {"os": "windows"}
    with mock.patch("agent_vm.input.pointer") as p_mock, mock.patch("agent_vm.input.send_keys") as k_mock:
        log = vm_input.run_batch(
            vm,
            [
                {"action": "click", "x": 100, "y": 200},
                {"action": "type", "text": "hi", "enter": True},
            ],
            delay=0,
        )
        assert len(log) == 2
        p_mock.assert_called_once()
        k_mock.assert_called_once()

        with pytest.raises(RuntimeError, match="batch stopped at step 2"):
            vm_input.run_batch(
                vm,
                [
                    {"action": "click", "x": 10, "y": 10},
                    {"action": "bogus"},
                ],
                delay=0,
            )

    with (
        mock.patch("agent_vm.input.focus_window", return_value={"ok": True, "window": {"name": "Notes"}}) as fw_mock,
        mock.patch(
            "agent_vm.input.set_element_value",
            return_value={"ok": True, "verified": True, "element": {"id": 3, "role": "edit", "name": "Body"}},
        ) as sv_mock,
        mock.patch(
            "agent_vm.input.perform_action",
            return_value={"ok": True, "action": "invoke", "element": {"id": 4, "role": "button", "name": "Save"}},
        ) as pa_mock,
    ):
        log2 = vm_input.run_batch(
            vm,
            [
                {"action": "focus_window", "window": "Notes"},
                {"action": "set_value", "text": "Body", "value": "äöü"},
                {"action": "click", "text": "Save", "semantic": True},
            ],
            delay=0,
        )
        assert len(log2) == 3
        assert "focused window 'Notes'" in log2[0]
        assert "set_value (verified)" in log2[1]
        assert "invoked (invoke)" in log2[2]
        fw_mock.assert_called_once()
        sv_mock.assert_called_once()
        pa_mock.assert_called_once()


def test_unit_vm_is_started_stopped_and_never_deleted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify VMs run by a systemd user unit go through systemctl and keep their files.

    @agent claude-opus-5-6
    """
    monkeypatch.setenv("AGENT_VM_HOME", str(tmp_path))
    run_dir = tmp_path / "runs" / "desk"
    run_dir.mkdir(parents=True)
    (run_dir / "state.json").write_text(json.dumps({"os": "windows", "unit": "desk.service", "user": "Ada", "ram": "4G"}))
    active = False
    calls: list[tuple[str, ...]] = []

    def fake_systemctl(*args: str) -> mock.Mock:
        nonlocal active
        calls.append(args)
        active = {"start": True, "stop": False}.get(args[0], active)
        return mock.Mock(returncode=0 if args[0] != "is-active" or active else 3, stderr="")

    monkeypatch.setattr(core, "systemctl", fake_systemctl)
    monkeypatch.setattr(core, "wait_ready", lambda vm, minutes: None)
    monkeypatch.setattr(core, "ensure_memory", mock.Mock())
    monkeypatch.setattr(core, "run_runtime", mock.Mock(side_effect=AssertionError("no container for unit VMs")))

    core.sweep_stopped()
    vm = core.up_vm("desk")
    assert ("start", "desk.service") in calls
    assert vm.running()
    assert "run by desk.service" in core.format_view(vm)
    assert core.guest_command(vm, "whoami")[1][-1].startswith("$env:CI_HOME = 'C:\\Users\\Ada'; ")

    core.down_vm("desk")
    assert calls[-1] == ("stop", "desk.service")
    assert (run_dir / "state.json").exists()
    for blocked in (
        lambda: core.up_vm("desk", fresh=True),
        lambda: core.up_vm("desk", from_snapshot="clean"),
        lambda: core.snapshot_save("desk", "clean"),
    ):
        with pytest.raises(SystemExit):
            blocked()


def test_a_host_without_systemd_runs_no_unit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify a machine run by a unit is off there, instead of an error for every list.

    @agent claude-opus-5-6
    """
    monkeypatch.setenv("PATH", str(tmp_path))
    vm = core.Vm("desk")
    vm.state = {"os": "windows", "unit": "desk.service", "occupied": {"desk-gpu.service": "it has the whole GPU"}}
    assert not vm.running() and not vm.stopping() and vm.occupied() is None


def test_unit_vm_screen_is_captured_in_the_guest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify unit VMs are captured through the guest helper instead of QMP or VNC, on a 5K monitor too.

    @agent claude-opus-5-6
    """
    png = tmp_path / "screen.png"
    Image.new("RGB", (5120, 2880), "red").save(png)
    vm = mock.Mock(unit="desk.service")
    vm.name = "desk"
    monkeypatch.setattr(screen, "capture_desktop", lambda _: png.read_bytes())
    monkeypatch.setattr(screen, "qmp", mock.Mock(side_effect=AssertionError("QMP cannot read this display")))
    assert screen.capture_image(vm).size == (5120, 2880)
    assert screen.SIZES.pop("desk") == (5120, 2880)


def far_machine(monkeypatch: pytest.MonkeyPatch, home: Path, answers: dict[str, Any]) -> tuple[core.Vm, list[str]]:
    """Return a Windows machine on another host and what it is asked. An answer is a reply or a function that returns one.

    @agent claude-opus-5-6
    """
    asked: list[str] = []

    def fake_connect(target: str) -> socket.socket:
        asked.append(f"connected to {target}")
        ours, theirs = socket.socketpair()

        def serve() -> None:
            with core.contextlib.suppress(BrokenPipeError), theirs, theirs.makefile("rw") as stream:
                stream.write('{"return":{}}\n')
                stream.flush()
                for line in stream:
                    asked.append(name := json.loads(line)["execute"])
                    answer = answers.get(name)
                    answer = answer() if callable(answer) else answer
                    stream.write(json.dumps({"error": {"desc": "nope"}} if answer is None else {"return": answer}) + "\n")
                    stream.flush()

        threading.Thread(target=serve, daemon=True).start()
        return ours

    monkeypatch.setenv("AGENT_VM_HOME", str(home))
    monkeypatch.setattr(core.remote, "connect", fake_connect)
    monkeypatch.setattr(core, "REMOTE_CHANNELS", {})
    vm = core.Vm("far")
    vm.state = {"os": "windows", "ssh": "Ada@far", "user": "Ada"}
    vm.save()
    return vm, asked


def test_ssh_vm_speaks_the_guest_agent_protocol(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify a VM on another host runs commands over one SSH channel until that is lost, and is never started or stopped.

    @agent claude-opus-5-6
    """
    ended = {"exited": True, "exitcode": 3, "out-data": base64.b64encode(b"hi").decode()}
    answers = {"guest-ping": {}, "guest-exec": {"pid": 7}, "guest-exec-status": ended}
    vm, asked = far_machine(monkeypatch, tmp_path, answers)
    assert vm.running()
    assert core.guest_exec(vm, "exit 3", capture=True) == (3, "hi")
    assert core.read_guest(vm, "C:\\missing") is None
    assert core.format_view(vm) == "far (windows): ssh Ada@far"
    assert asked.count("connected to Ada@far") == 1
    core.REMOTE_CHANNELS["far"].sock.shutdown(socket.SHUT_RDWR)
    assert core.guest_exec(vm, "exit 3", capture=True) == (3, "hi")
    assert asked.count("connected to Ada@far") == 2
    for blocked in (lambda: core.up_vm("far"), lambda: core.down_vm("far")):
        with pytest.raises(SystemExit):
            blocked()
    core.sweep_stopped()
    assert vm.dir.exists()


def test_a_machine_is_reached_over_one_connection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify `ssh` opens the connection that `scp` and the relay then share, which Windows' SSH server needs.

    None of them may read this process's stdin, where the requests of an agent come in. The name of their socket leaves room
    for a long home folder: a Unix socket's path has 107 characters at most, 17 of them added by `ssh`.

    @agent claude-opus-5-6
    """
    script = f'#!/bin/sh\necho %s "$@" >> "{tmp_path}/calls"\n[ "$1" = -T ] || cat\necho \'{{"return":{{}}}}\'\n'
    for name in ("scp", "ssh"):
        (tmp_path / name).write_text(script % name)
        (tmp_path / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    requests, agent = os.pipe()
    os.write(agent, b"next request")
    os.close(agent)
    stdin = os.dup(0)
    os.dup2(requests, 0)
    try:
        with core.Channel(core.remote.connect("Ada@far")) as channel:
            assert channel.read() == {"return": {}}
        assert os.read(0, 99) == b"next request"
    finally:
        os.dup2(stdin, 0)
        os.close(stdin)
        os.close(requests)
    calls = (tmp_path / "calls").read_text().splitlines()
    assert [call.split()[0] for call in calls] == ["ssh", "scp", "ssh"]
    [path] = {word for call in calls for word in call.split() if word.startswith("ControlPath=~/.ssh/agent-vm-")}
    assert len(path) - len("ControlPath=~") < 40
    assert all("ControlMaster=auto -o ControlPersist=60" in call for call in calls)


def test_a_long_command_or_copy_leaves_the_machine_to_others(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify its picture, input and state still get through, which share one connection with every command and copy.

    @agent claude-opus-5-6
    """
    seen = threading.Event()

    def status() -> dict[str, Any]:
        return {"exited": seen.is_set(), "exitcode": 0}

    def move() -> dict[str, Any]:
        seen.wait(0.1)
        return {"buf-b64": "", "eof": asked.count("guest-file-read") > 40}

    answers = {"guest-ping": {}, "guest-exec": {"pid": 7}, "guest-exec-status": status}
    files = {"guest-file-open": 1, "guest-file-write": move, "guest-file-read": move, "guest-file-close": {}}
    vm, asked = far_machine(monkeypatch, tmp_path, {**answers, **files})
    installer = tmp_path / "setup.exe"
    installer.write_bytes(b"x" * (24 << 20))
    works = {
        "guest-exec-status": lambda: core.guest_exec(vm, "build", timeout=5),
        "guest-file-write": lambda: core.copy_in(vm, str(installer), "setup.exe"),
        "guest-file-read": lambda: core.copy_out(vm, "setup.exe", str(tmp_path / "copy.exe")),
    }
    for step, work in works.items():
        seen.clear()
        asked.clear()
        working = threading.Thread(target=work)
        working.start()
        while step not in asked:
            time.sleep(0.01)
        assert vm.running()
        assert working.is_alive()
        seen.set()
        working.join()
        assert asked.index("guest-ping") < len(asked) - 1 - asked[::-1].index(step)


def test_a_vm_is_in_use_while_a_command_runs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify a hub never takes it for unused, also between two looks at the command, and that one out of time is killed.

    @agent claude-opus-5-6
    """
    vm, asked = far_machine(monkeypatch, tmp_path, {"guest-exec": {"pid": 7}, "guest-exec-status": {"exited": False}})
    busy: list[bool] = []
    monkeypatch.setattr(core.time, "sleep", lambda _seconds: busy.append(vm.busy()))
    assert core.guest_exec(vm, "build", timeout=0.1) == 124
    assert busy and all(busy)
    assert asked.count("guest-exec") == 2


def test_a_shared_channel_has_one_user_at_a_time(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify the next thread keeps its lock when it gets the channel at the very moment the last one lets go.

    A copy that let others have their turn has the channel alone again afterwards.

    @agent claude-opus-5-6
    """
    channel = core.SshChannel.__new__(core.SshChannel)
    following = mock.Mock()
    channel.lock = mock.Mock(close=lambda: setattr(channel, "lock", following))
    channel.__exit__(None)
    assert channel.lock is following
    following.close.assert_not_called()

    vm, _ = far_machine(monkeypatch, tmp_path, {})
    with core.qga(vm) as copying:
        copying.share()
        with pytest.raises(TimeoutError):
            core.take_lock(vm.dir / "ctl" / "qga.lock", 0)


def test_only_a_lost_answer_closes_the_connection_others_use(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify a local file that cannot be written ends nobody's command, and a late answer goes to nobody else.

    @agent claude-opus-5-6
    """
    late = threading.Event()
    answers = {"guest-ping": {}, "guest-file-open": 1, "guest-file-close": {}, "guest-exec": lambda: late.wait(5) and {"pid": 7}}
    vm, asked = far_machine(monkeypatch, tmp_path, answers)
    with pytest.raises(IsADirectoryError):
        core.copy_out(vm, "C:\\log.txt", str(tmp_path))
    assert vm.running() and asked.count("connected to Ada@far") == 1
    with core.qga(vm) as channel:
        channel.sock.settimeout(0.1)
        with pytest.raises(TimeoutError):
            channel.call("guest-exec")
        with pytest.raises(ConnectionError, match="the connection to far was lost"):
            channel.call("guest-file-close")
    late.set()
    assert vm.running() and asked.count("connected to Ada@far") == 2


def test_why_a_machine_does_not_answer_is_told(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify another host key or a shell with a greeting is not taken for a machine that is off.

    @agent claude-opus-5-6
    """
    far_machine(monkeypatch, tmp_path, {})
    refusal = ConnectionError("Ada@far: Host key verification failed.")
    monkeypatch.setattr(core.remote, "connect", mock.Mock(side_effect=refusal))
    with pytest.raises(SystemExit, match="far does not answer; .* Host key verification failed"):
        core.up_vm("far")

    def greeted(_target: str) -> socket.socket:
        ours, theirs = socket.socketpair()
        theirs.sendall(b"Welcome back, Ada!\n")
        return ours

    monkeypatch.setattr(core.remote, "connect", greeted)
    with pytest.raises(SystemExit, match="Ada@far: its shell prints something of its own"):
        core.up_vm("far")


def test_guest_input_events_for_ssh_vms(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify QMP pointer and key calls become one guest helper request.

    @agent claude-opus-5-6
    """
    sent: list[dict[str, object]] = []
    monkeypatch.setattr(ui, "_windows_rpc", lambda vm, payload: sent.append(payload) or {"ok": True})
    monkeypatch.setitem(screen.SIZES, "far", (201, 101))
    vm = mock.Mock(ssh="Ada@far")
    vm.name = "far"
    vm_input.pointer(vm, 100, 50, ["left"])
    vm_input.send_keys(vm, [["ctrl", "a"]])
    vm_input.pointer(vm, 100, 50, ["wheel-down"])
    with vm_input.controls(vm) as channel:
        channel.call("input-send-event", events=[{"type": "letter", "data": "ä"}])
    assert sent.pop() == {"op": "input", "events": [{"letter": "ä"}]}
    assert sent == [
        {
            "op": "input",
            "events": [{"x": 16384, "y": 16384}, {"button": "left", "down": True}, {"button": "left", "down": False}],
        },
        {
            "op": "input",
            "events": [
                {"key": 0x11, "down": True},
                {"key": ord("A"), "down": True},
                {"key": ord("A"), "down": False},
                {"key": 0x11, "down": False},
            ],
        },
        {"op": "input", "events": [{"x": 16384, "y": 16384}, {"button": "wheel-down", "down": True}]},
    ]


def test_a_control_is_clicked_where_it_is_after_a_new_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify a list of controls brings the size of its screen along, so an older picture's size counts no more.

    @agent claude-opus-5-6
    """
    sent: list[dict[str, int]] = []
    yes = {"id": 1, "x": 1820, "y": 980, "w": 80, "h": 30, "role": "button", "name": "Yes", "actions": ["invoke"]}

    def helper(_vm: object, payload: dict[str, Any]) -> dict[str, Any]:
        sent.extend(payload.get("events", []))
        return {"ok": True, "tree": "t1", "screen": [1920, 1080], "elements": [yes]}

    monkeypatch.setattr(ui, "_windows_rpc", helper)
    monkeypatch.setitem(screen.SIZES, "far", (2560, 1440))
    vm = core.Vm("far")
    vm.state = {"os": "windows", "ssh": "Ada@far"}
    ui.snapshot_ui(vm)
    for target in ({"element_index": 1}, {"text": "Yes"}):
        x, y, _ = vm_input.resolve_target(vm, **target)
        vm_input.pointer(vm, x, y)
        assert sent.pop() == {"x": round(1820 * 32767 / 1919), "y": round(980 * 32767 / 1079)}
    ui.clear_snapshot(vm.name)


def test_slow_windows_helper_gets_a_request_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify a late pickup starts a helper without repeating the request, which would type or click twice.

    @agent claude-opus-5-6
    """
    files: dict[str, bytes] = {}
    written: list[str] = []
    now = [0.0]

    def write(_vm: object, path: str, data: bytes) -> None:
        written.append(path)
        files[path] = data

    def start_helper(*_: object, **__: object) -> None:
        files[written[0].replace("req-", "resp-")] = b'{"ok": true}'
        del files[written[0]]

    monkeypatch.setattr(ui, "write_guest", write)
    monkeypatch.setattr(ui, "read_guest", lambda _vm, path: files.get(path))
    monkeypatch.setattr(ui, "guest_file_exists", lambda _vm, _path: True)
    monkeypatch.setattr(ui, "desktop_exec", start_helper)
    clock = mock.Mock(time=lambda: now[0], time_ns=lambda: 1, sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
    monkeypatch.setattr(ui, "time", clock)
    assert ui._windows_rpc(mock.Mock(), {"op": "input", "events": []}) == {"ok": True}
    assert len(written) == 1
    assert now[0] >= 2


def test_guest_agent_sync_is_repeated_when_the_first_is_lost(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify a sync dropped by the guest is sent again and leaves no stale reply behind.

    @agent claude-opus-5-6
    """
    monkeypatch.setenv("AGENT_VM_HOME", str(tmp_path))
    ctl = tmp_path / "runs" / "win" / "ctl"
    ctl.mkdir(parents=True)
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(ctl / "qga.sock"))
    server.listen()

    def serve() -> None:
        with server, server.accept()[0] as peer, peer.makefile("rb") as stream:
            stream.readline()
            token = json.loads(stream.readline().lstrip(b"\xff"))["arguments"]["id"]
            peer.sendall(b"\xff" + json.dumps({"return": token}).encode() + b"\n")
            assert json.loads(stream.readline()) == {"execute": "guest-ping"}
            peer.sendall(b'{"return": {"pong": 1}}\n')

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    with core.qga(core.Vm("win"), timeout=5) as ch:
        assert ch.call("guest-ping") == {"pong": 1}
    thread.join(5)
    assert not thread.is_alive()


def silent(_now: float) -> bool:
    """Stand in for a container runtime without an answer.

    @agent claude-opus-5-6
    """
    raise RuntimeError("docker does not answer")


GONE = "win-1 stopped or was restarted while the command ran"


@pytest.mark.parametrize(
    ("state", "runs", "answers", "renewed", "lost", "ends"),
    [
        ({}, lambda now: now < 60, lambda now: now < 60, None, True, (75, GONE)),
        ({}, lambda now: True, lambda now: True, 60, True, (75, GONE)),
        ({}, lambda now: True, lambda now: not 60 < now < 100, None, True, (126, GONE)),
        ({}, silent, lambda now: True, None, False, None),
        ({"ssh": "Ada@far"}, None, lambda now: not 60 < now < 100, None, True, (126, GONE)),
        ({"ssh": "Ada@far"}, None, lambda now: not 60 < now < 150, 60, False, None),
        ({"ssh": "Ada@far"}, None, lambda now: now < 60, None, True, (195, r"may still run; log: .*out\.log")),
    ],
    ids=[
        "stopped",
        "restarted",
        "Windows restarted",
        "silent runtime",
        "other host restarted",
        "network gone for a moment",
        "other host turned off",
    ],
)
def test_a_desktop_command_is_lost_with_its_vm(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    state: dict[str, str],
    runs: Callable[[float], bool] | None,
    answers: Callable[[float], bool],
    renewed: int | None,
    lost: bool,
    ends: tuple[int, str] | None,
) -> None:
    """Verify an agent hears soon that its VM stopped or started anew, and that a short silence loses no command.

    @agent claude-opus-5-6
    """
    monkeypatch.setenv("AGENT_VM_HOME", str(tmp_path))
    vm = core.Vm("win-1")
    vm.state = {"os": "windows", **state}
    vm.save()
    now = [0.0]

    def sleep(seconds: float) -> None:
        now[0] += seconds
        if renewed is not None and now[0] == renewed:
            os.utime(vm.dir / "state.json", (1, 1))

    monkeypatch.setattr(core, "time", mock.Mock(time=lambda: now[0], monotonic=lambda: now[0], time_ns=lambda: 1, sleep=sleep))
    if runs:
        monkeypatch.setattr(core.Vm, "running", lambda _: runs(now[0]))
    monkeypatch.setattr(core, "guest_ready", lambda _: answers(now[0]))
    slow = iter([124])
    monkeypatch.setattr(core, "guest_exec", lambda _vm, command, **__: next(slow, 3) if lost and "exit 3" in command else 0)
    monkeypatch.setattr(core, "write_guest", lambda *_: None)
    busy: list[bool] = []

    def read(_vm: core.Vm, path: str) -> bytes | None:
        if len(busy) < 3:
            busy.append(vm.busy())
        return (b"0" if path.endswith("exit") else b"done") if now[0] > 300 else None

    monkeypatch.setattr(core, "read_guest", read)
    if ends is None:
        assert core.desktop_exec(vm, "test", timeout=600, capture=True) == (0, "done")
    else:
        with pytest.raises(SystemExit, match=ends[1]):
            core.desktop_exec(vm, "test", timeout=600, capture=True)
        assert now[0] <= ends[0]
    assert busy == [True] * 3


def test_only_starting_a_local_vm_needs_kvm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify a host without KVM can use machines reached over SSH and is told why it cannot start its own.

    @agent claude-opus-5-6
    """
    monkeypatch.setenv("AGENT_VM_HOME", str(tmp_path))
    for owner in (Path, core.os.path):
        exists = owner.exists
        monkeypatch.setattr(owner, "exists", lambda path, exists=exists: str(path) != "/dev/kvm" and exists(path))
    monkeypatch.setattr(core, "need_vm", lambda name: mock.Mock(external=True, unit=None, ssh="Ada@far", os="windows"))
    with pytest.raises(SystemExit) as done:
        cli.main(["view", "far"])
    assert done.value.code == 0
    with pytest.raises(SystemExit, match="kvm"):
        core.start_vm(core.Vm("local"), "windows", "4G", "4", "64G", None)


def test_every_key_is_up_when_typing_returns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify chords are pressed and released one by one instead of waiting in QEMU's `send-key` queue.

    @agent claude-opus-5-6
    """
    calls: list[tuple[str, list[tuple[str, bool]]]] = []
    channel = mock.MagicMock()
    channel.__enter__.return_value.call = lambda command, events: calls.append(
        (command, [(e["data"]["key"]["data"], e["data"]["down"]) for e in events])
    )
    monkeypatch.setattr(vm_input, "controls", lambda _vm: channel)
    monkeypatch.setattr(vm_input.time, "sleep", lambda _seconds: None)
    vm_input.send_keys(mock.Mock(), list(vm_input.text_keys("A-")))
    assert calls == [
        ("input-send-event", [("shift", True), ("a", True)]),
        ("input-send-event", [("a", False), ("shift", False)]),
        ("input-send-event", [("minus", True)]),
        ("input-send-event", [("minus", False)]),
    ]


def test_unit_vm_needs_memory_like_any_other(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify a unit starts under the start lock, only when its RAM is known and fits, and that VMs after it count it.

    @agent claude-opus-5-6
    """
    monkeypatch.setenv("AGENT_VM_HOME", str(tmp_path))
    run_dir = tmp_path / "runs" / "desk"
    run_dir.mkdir(parents=True)
    state = {"os": "windows", "unit": "desk.service", "user": "Ada"}
    (run_dir / "state.json").write_text(json.dumps(state))
    started = []

    def fake_systemctl(*args: str) -> mock.Mock:
        if args[0] == "start":
            with (tmp_path / "start.lock").open() as lock, pytest.raises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            started.append(args[1])
        return mock.Mock(returncode=0 if args[0] == "start" or started else 3, stdout="", stderr="")

    monkeypatch.setattr(core, "systemctl", fake_systemctl)
    monkeypatch.setattr(core, "wait_ready", lambda vm, minutes: None)
    monkeypatch.setattr(core, "run_runtime", lambda *args, **_: subprocess.CompletedProcess(args, 0, "", ""))
    monkeypatch.setattr(core, "unit_memory", lambda unit: GIB)
    monkeypatch.setattr(core, "host_memory", lambda: (7 * GIB, 32 * GIB))
    with pytest.raises(SystemExit, match='"ram": "16G"'):
        core.up_vm("desk")
    (run_dir / "state.json").write_text(json.dumps({**state, "ram": "4G"}))
    with pytest.raises(SystemExit, match="not enough free memory to start desk: it can use up to 6.0 GiB"):
        core.up_vm("desk")
    assert not started
    monkeypatch.setattr(core, "host_memory", lambda: (8 * GIB, 32 * GIB))
    core.up_vm("desk")
    assert started == ["desk.service"]
    assert core.promised_memory() == 5 * GIB


@pytest.fixture
def guest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[core.Vm, list[str]]:
    """A kept Linux VM that is off as soon as somebody asks its guest, and what it was asked.

    @agent claude-opus-5-6
    """
    monkeypatch.setenv("AGENT_VM_HOME", str(tmp_path))
    vm = core.Vm("mine")
    vm.state = {"os": "linux", "keep": True, "ports": {"ssh": 1}}
    vm.save()
    (vm.dir / "ctl").mkdir()
    asked: list[str] = []
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(vm.dir / "ctl" / "qga.sock"))
    server.listen()

    def serve() -> None:
        with server, server.accept()[0] as peer, peer.makefile("rb") as stream:
            for line in stream:
                request = json.loads(line.lstrip(b"\xff") or b"{}")
                if token := request.get("arguments", {}).get("id"):
                    peer.sendall(b"\xff" + json.dumps({"return": token}).encode() + b"\n")
                elif request:
                    asked.append(request["execute"])

    threading.Thread(target=serve, daemon=True).start()

    def ssh(command: list[str], **_: Any) -> subprocess.CompletedProcess[str]:
        assert command[0] == "ssh"
        asked.append(command[-1])
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(core, "ssh_key", lambda: tmp_path / "key")
    monkeypatch.setattr(core.subprocess, "run", ssh)
    monkeypatch.setattr(core.Vm, "running", lambda _: not {"guest-shutdown", "sudo poweroff"} & set(asked))
    monkeypatch.setattr(core, "run_runtime", lambda *args, **_: asked.append(args[0]))
    return vm, asked


def test_a_kept_vm_is_shut_down_from_inside(guest: tuple[core.Vm, list[str]]) -> None:
    """Verify the guest agent is asked and no power button pressed, which a Linux desktop would answer with a question.

    @agent claude-opus-5-6
    """
    vm, asked = guest
    core.power_off(vm)
    assert asked == ["guest-shutdown"]
    core.power_off(vm)
    assert asked == ["guest-shutdown"]


def test_a_long_command_does_not_hold_up_the_shutdown(guest: tuple[core.Vm, list[str]]) -> None:
    """Verify the guest is asked over SSH, with the power button as the last way, while its agent is occupied.

    @agent claude-opus-5-6
    """
    vm, asked = guest
    with (vm.dir / "ctl" / "qga.lock").open("w") as command:
        fcntl.flock(command, fcntl.LOCK_EX)
        core.power_off(vm)
    assert asked == ["sudo poweroff", "kill"]


def test_a_shutdown_ends_when_there_is_no_time_left(monkeypatch: pytest.MonkeyPatch, guest: tuple[core.Vm, list[str]]) -> None:
    """Verify a guest that takes long loses the rest of its time as soon as the host runs out of memory.

    @agent claude-opus-5-6
    """
    monkeypatch.setattr(core.Vm, "running", lambda _: True)
    looks = [False, False, True]
    started = time.monotonic()
    core.power_off(guest[0], hurry=lambda: looks.pop(0))
    assert not looks and time.monotonic() - started < 5


def test_an_interrupted_or_impossible_copy_leaves_no_disk(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify a disk is complete or absent, the old one survives a failure, and a full file system is refused first.

    A golden image that is only linked is copied too, or the VM would write into it.

    @agent claude-opus-5-6
    """
    source, target = tmp_path / "golden", tmp_path / "storage"
    (tmp_path / "elsewhere").mkdir()
    source.symlink_to(tmp_path / "elsewhere")
    (source / "data.img").write_bytes(b"new" * 5000)
    core.clone_dir(source, target)
    assert not target.is_symlink()
    (target / "data.img").write_bytes(b"old")
    run = subprocess.run

    def full(command: list[str], **how: Any) -> subprocess.CompletedProcess[Any]:
        if command[0] == "cp":
            Path(command[-1]).mkdir()
            return subprocess.CompletedProcess(command, 1, "", "cp: error writing 'data.img': No space left on device")
        return run(command, **how)

    monkeypatch.setattr(core.subprocess, "run", full)
    with pytest.raises(SystemExit, match="copying the disk failed: cp: .* No space left on device"):
        core.clone_dir(source, target)
    assert [path.name for path in tmp_path.iterdir() if "storage" in path.name] == ["storage"]
    assert (target / "data.img").read_bytes() == b"old"
    monkeypatch.setattr(core.shutil, "disk_usage", lambda _: mock.Mock(free=9 * GIB))
    with pytest.raises(SystemExit, match="not enough free disk space"):
        core.clone_dir(source, target)


def test_a_runtime_that_hangs_is_an_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify a call with a timeout ends, so the hub's memory check never waits for one container.

    @agent claude-opus-5-6
    """
    slow = tmp_path / "slow"
    slow.write_text("#!/bin/sh\nexec sleep 30\n")
    slow.chmod(0o755)
    monkeypatch.setenv("AGENT_VM_RUNTIME", str(slow))
    with pytest.raises(RuntimeError, match="slow does not answer"):
        core.run_runtime("inspect", timeout=0.1)


def test_a_guest_cannot_fill_the_memory_of_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify an endless answer of the guest agent is cut off, and an endless file is read up to the limit.

    @agent claude-opus-5-6
    """
    monkeypatch.setattr(core, "GUEST_BYTES", 5000)
    ours, theirs = socket.socketpair()

    def flood() -> None:
        with theirs, core.contextlib.suppress(OSError):
            while True:
                theirs.sendall(b"x" * 1000)

    threading.Thread(target=flood, daemon=True).start()
    with core.Channel(ours) as channel, pytest.raises(ConnectionError, match="the guest sent more than"):
        channel.call("guest-exec-status", pid=1)

    agent = mock.MagicMock()
    agent.__enter__.return_value.call = lambda command, **_: {"buf-b64": base64.b64encode(b"y" * 1000).decode(), "eof": False}
    monkeypatch.setattr(core, "qga", lambda vm, timeout: agent)
    assert core.read_guest(mock.Mock(), "/dev/zero") == b"y" * 5000


def test_a_mac_cannot_fill_the_memory_of_this_process(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    """Verify what a command prints over SSH is returned up to the limit, shown as it comes, or dropped.

    @agent claude-opus-5-6
    """
    monkeypatch.setenv("AGENT_VM_HOME", str(tmp_path))
    monkeypatch.setattr(core, "GUEST_BYTES", 5000)
    monkeypatch.setattr(core, "ssh_cmd", lambda vm: ["sh", "-c"])
    vm = core.Vm("mac")
    vm.state = {"os": "macos"}
    assert core.guest_exec(vm, "echo out; echo err >&2; exit 3", capture=True) == (3, "out\nerr\n")
    assert core.guest_exec(vm, "exec sleep 9", timeout=0.2, capture=True) == (124, "")
    with pytest.raises(ConnectionError, match="the guest sent more than"):
        core.guest_exec(vm, "yes", capture=True)
    assert core.guest_exec(vm, "echo shown") == 0
    assert core.guest_exec(vm, "echo dropped; exit 4", stream=False) == 4
    assert capfd.readouterr().out == "shown\n"
    assert core.guest_ready(vm)


def test_a_folder_is_packed_next_to_the_vm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify copying a folder in does not fill /tmp, which is memory on many desktops.

    @agent claude-opus-5-6
    """
    monkeypatch.setenv("AGENT_VM_HOME", str(tmp_path))
    vm = core.Vm("linux-1")
    vm.state = {"os": "linux"}
    vm.save()
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "run.sh").touch()
    packed = []
    channel = mock.MagicMock()
    monkeypatch.setattr(core, "qga", lambda *_, **__: channel)
    monkeypatch.setattr(core, "guest_exec", lambda *_, **__: packed.extend(vm.dir.glob("*.tar")) or 0)
    core.copy_in(vm, str(tmp_path / "app"), "/opt/app")
    assert packed and not list(vm.dir.glob("*.tar"))


def test_run_never_takes_an_existing_vm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify `agent-vm run --name` leaves a VM of that name alone, which it would delete at its end.

    @agent claude-opus-5-6
    """
    monkeypatch.setenv("AGENT_VM_HOME", str(tmp_path))
    vm = core.Vm("mine")
    vm.state = {"os": "linux", "keep": True}
    vm.save()
    monkeypatch.setattr(core, "down_vm", mock.Mock(side_effect=AssertionError("deleted")))
    with pytest.raises(SystemExit, match="mine exists already"):
        cli.main(["run", "--os", "linux", "--name", "mine", "true"])


def test_down_keep_makes_a_vm_a_kept_one(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify the disk survives the next sweep too.

    @agent claude-opus-5-6
    """
    monkeypatch.setenv("AGENT_VM_HOME", str(tmp_path))
    monkeypatch.setattr(core.Vm, "inspect", lambda _: None)
    for name in ("w1", "w2"):
        vm = core.Vm(name)
        vm.state = {"os": "linux", "keep": False}
        vm.save()
        (vm.dir / "storage").mkdir()
    core.down_vm("w1", keep=True)
    core.sweep_stopped()
    assert [path.name for path in (tmp_path / "runs").iterdir()] == ["w1"]
    assert (tmp_path / "runs" / "w1" / "storage").exists()
    core.down_vm("nobody", keep=True)
    assert [path.name for path in (tmp_path / "runs").iterdir()] == ["w1"]


def test_a_kept_vm_is_deleted_on_request(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify `agent-vm down --delete` takes the disk of a kept VM along, but neither stops nor deletes somebody's own.

    @agent claude-opus-5-6
    """
    monkeypatch.setenv("AGENT_VM_HOME", str(tmp_path))
    monkeypatch.setattr(core.Vm, "inspect", lambda _: None)
    monkeypatch.setattr(core, "systemctl", mock.Mock(side_effect=AssertionError("stopped")))
    for name, state in (("mine", {}), ("desk", {"unit": "desk.service"}), ("far", {"ssh": "Ada@far"})):
        vm = core.Vm(name)
        vm.state = {"os": "windows", "keep": True, **state}
        vm.save()
        (vm.dir / "storage").mkdir()
    for name, refusal in (("desk", "desk is run by desk.service"), ("far", "far runs on another host"), ("typo", "no VM named typo")):
        with pytest.raises(SystemExit, match=refusal):
            cli.main(["down", name, "--delete"])
    with pytest.raises(SystemExit) as done:
        cli.main(["down", "mine", "--delete"])
    assert done.value.code == 0
    assert sorted(path.name for path in (tmp_path / "runs").iterdir()) == ["desk", "far"]


def test_screenshots_go_a_day_after_their_vm(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify `agent-vm run --shots` can still be reviewed, and that no other file and no existing VM's pictures go.

    @agent claude-opus-5-6
    """
    monkeypatch.setenv("AGENT_VM_HOME", str(tmp_path))
    vm = core.Vm("mine")
    vm.state = {"os": "linux", "keep": True}
    vm.save()
    picture = Image.new("RGB", (4, 4))
    for name in ("mine", "gone", "run-linux-7"):
        path, _ = screen.save_shot(core.Vm(name), "click", picture)
        if name != "run-linux-7":
            os.utime(path, (1, 1))
    (tmp_path / "shots" / "gone" / "report.png").touch()
    core.sweep_stopped()
    left = sorted(str(path.relative_to(tmp_path / "shots")).split("/")[0] for path in (tmp_path / "shots").glob("*/*"))
    assert left == ["gone", "mine", "run-linux-7"]
    (tmp_path / "shots" / "gone" / "report.png").unlink()
    core.sweep_stopped()
    assert sorted(path.name for path in (tmp_path / "shots").iterdir()) == ["mine", "run-linux-7"]


def test_a_recording_is_bounded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Verify frames are held compressed, and that a full recording takes no more and lets its VM be.

    @agent claude-opus-5-6
    """
    monkeypatch.setattr(screen, "MAX_FRAMES", 5)
    looks: list[int] = []

    def look(_vm: object) -> Image.Image:
        looks.append(len(looks))
        return Image.new("RGB", (640, 400), (40 * (len(looks) % 6), 90, 140))

    monkeypatch.setattr(screen, "capture_image", look)
    recorder = screen.SessionRecorder(mock.Mock(), interval=0.01)
    recorder._thread.join(5)
    assert not recorder._thread.is_alive() and len(looks) < 10
    recorder.add(Image.new("RGB", (640, 400)), caption="too late")
    assert [frame.caption for frame in recorder.frames] == [""] * 5
    assert all(len(frame.jpeg) < 20_000 for frame in recorder.frames)
    monkeypatch.setattr(screen.shutil, "which", lambda _: None)
    path, count = recorder.stop_and_save(tmp_path / "out.gif")
    assert count == 5 and Image.open(path).n_frames == 5
