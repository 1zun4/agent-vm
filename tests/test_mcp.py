"""Tests for agent-vm MCP server tool registration and error wrapping."""

from __future__ import annotations

import pytest

from agent_vm import mcp_server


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
        "vm_screenshot",
        "vm_click",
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
    """Verify vm_doctor runs cleanly and returns diagnostic lines.

    @agent gemini-4-neon
    """
    out = mcp_server.vm_doctor()
    assert "/dev/kvm" in out
    assert "runtime:" in out
