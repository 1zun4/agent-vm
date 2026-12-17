"""Unit tests for agent-vm core helpers, UI matching, input mapping, screen encoding, and CLI."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest
from PIL import Image

from agent_vm import cli, core, screen, setup, ui
from agent_vm import input as vm_input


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
    assert ui.match_element(els, "Missing|Continue") == {
        "x": 300,
        "y": 400,
        "role": "push button",
        "name": "Continue",
    }
    assert ui.match_element(els, "launch", role="button")["x"] == 100  # type: ignore[index]
    assert ui.match_element(els, "nonexistent") is None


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
