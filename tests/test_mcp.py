"""Tests for agent-vm MCP server tool registration and error wrapping."""

from __future__ import annotations

import json
from unittest import mock

import pytest
from PIL import Image

from agent_vm import core, mcp_server, ui


def test_mcp_tools_registered() -> None:
    """Ensure all expected live VM tools are registered on the MCP server.

    @agent gemini-4-neon
    """
    names = set(mcp_server.mcp._tool_manager._tools.keys())
    expected = {
        "vm_doctor",
        "vm_list",
        "vm_up",
        "vm_down",
        "vm_view",
        "vm_windows",
        "vm_focus_window",
        "vm_screenshot",
        "vm_click",
        "vm_perform_action",
        "vm_set_value",
        "vm_move",
        "vm_type",
        "vm_key",
        "vm_scroll",
        "vm_drag",
        "vm_batch",
        "vm_ui",
        "vm_wait_for",
        "vm_wait_change",
        "vm_exec",
        "vm_copy",
        "vm_snapshot",
        "vm_restore",
        "vm_record_start",
        "vm_record_stop",
    }
    assert expected.issubset(names)


def test_mcp_error_translation() -> None:
    """Verify SystemExit and RuntimeError translate into VmError with clean messages.

    @agent gemini-4-neon
    """
    with pytest.raises(mcp_server.VmError, match="boom"):
        mcp_server._call(lambda: (_ for _ in ()).throw(SystemExit("boom")))

    with pytest.raises(mcp_server.VmError, match="bad value"):
        mcp_server._call(lambda: (_ for _ in ()).throw(ValueError("bad value")))


def test_vm_doctor_tool() -> None:
    """Verify vm_doctor runs cleanly in both text and JSON modes.

    @agent gemini-4-neon
    """
    out = mcp_server.vm_doctor()
    assert "/dev/kvm" in out
    assert "runtime:" in out

    out_json = mcp_server.vm_doctor(as_json=True)
    parsed = json.loads(out_json)
    assert "kvm" in parsed and "goldens" in parsed


def test_observe_controls_and_window_crop() -> None:
    """Verify _observe supports screenshot=False, include_ui=True, and window-scoped cropping.

    @agent gemini-4-neon
    """
    vm = core.Vm("obs-test")
    vm.state = {"os": "windows"}
    fake_snap = ui.UiSnapshot(
        snapshot_id="s99",
        vm_name="obs-test",
        created_at=0.0,
        windows=[{"name": "Calculator", "x": 50, "y": 40, "w": 200, "h": 300, "focused": True, "pid": 1}],
        elements=[
            {"id": 1, "x": 100, "y": 100, "w": 40, "h": 30, "role": "button", "name": "One", "window": "Calculator", "value": "", "actions": ["invoke"], "editable": False, "interactive": True},
        ],
        by_id={1: {"id": 1, "x": 100, "y": 100, "w": 40, "h": 30, "role": "button", "name": "One", "window": "Calculator", "value": "", "actions": ["invoke"], "editable": False, "interactive": True}},
    )
    img = Image.new("RGB", (640, 480), color=(30, 50, 90))

    # Text-only + UI tree (no screenshot captured, zero vision tokens)
    with mock.patch("agent_vm.mcp_server.snapshot_ui", return_value=fake_snap), mock.patch("agent_vm.mcp_server.capture_image") as cap_mock:
        res = mcp_server._observe(vm, "clicked #1", settle=0, screenshot=False, include_ui=True, window="Calculator")
        assert len(res) == 1
        assert "clicked #1" in res[0].text  # type: ignore[union-attr]
        assert "snapshot s99" in res[0].text  # type: ignore[union-attr]
        cap_mock.assert_not_called()

    # Window-scoped screenshot + UI tree in one pass
    with mock.patch("agent_vm.mcp_server.snapshot_ui", return_value=fake_snap), mock.patch("agent_vm.mcp_server.capture_image", return_value=img):
        res2 = mcp_server._observe(vm, "focused", settle=0, screenshot=True, include_ui=True, window="Calculator")
        assert len(res2) == 2
        assert "window 'Calculator' crop 50,40 200x300" in res2[0].text  # type: ignore[union-attr]
        assert "snapshot s99" in res2[0].text  # type: ignore[union-attr]
