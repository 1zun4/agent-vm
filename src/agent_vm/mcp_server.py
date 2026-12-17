"""Fast persistent MCP server (`agent-vm-mcp`) for live Windows, Linux, and macOS VM control."""

from __future__ import annotations

import base64
import contextlib
import io
import time
from pathlib import Path
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent

from . import core, setup
from .input import drag as do_drag
from .input import pointer, qcode, resolve_target, run_batch, send_keys, text_keys
from .input import scroll as do_scroll
from .screen import (
    ACTIVE_RECORDERS,
    SessionRecorder,
    capture_image,
    check_changed,
    encode_image,
    record_action,
    wait_screen_change,
)
from .ui import ui_elements, wait_for_element

mcp = MCPServer("agent-vm")
SETTLE = 0.35


class VmError(ToolError):
    """MCP tool error carrying a clear, actionable VM failure message.

    @agent gemini-4-neon
    """


def _call(fn: Any, *args: Any, **kwargs: Any) -> tuple[Any, str]:
    """Invoke a core helper while capturing stdout/stderr and translating exits into VmError.

    @agent gemini-4-neon
    """
    raw = io.BytesIO()
    out = io.TextIOWrapper(raw, encoding="utf-8", errors="replace", write_through=True)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = fn(*args, **kwargs)
    except SystemExit as exc:
        text = raw.getvalue().decode("utf-8", "replace")
        code_msg = exc.code if isinstance(exc.code, str) else ""
        raise VmError(f"{text}{code_msg}".strip() or "failed") from None
    except (OSError, RuntimeError, ValueError, TimeoutError) as exc:
        raise VmError(str(exc)) from None
    return result, raw.getvalue().decode("utf-8", "replace")


def _running(name: str) -> core.Vm:
    """Resolve a running VM or raise VmError.

    @agent gemini-4-neon
    """
    vm, _ = _call(core.need_vm, name)
    return vm


def _screen(
    vm: core.Vm,
    note: str = "",
    settle: float = SETTLE,
    fmt: str = "jpeg",
    crop: list[int] | None = None,
    record_caption: str | None = None,
    record_cursor: tuple[float, float] | None = None,
    record_clicked: bool = False,
) -> list[TextContent | ImageContent]:
    """Capture and return the VM screen inline (JPEG by default for low latency/token cost).

    @agent gemini-4-neon
    """
    if settle:
        time.sleep(settle)
    img, _ = _call(capture_image, vm)
    if record_caption is not None:
        record_action(vm, img, caption=record_caption, cursor=record_cursor, clicked=record_clicked)
    changed, diff_score = check_changed(vm.name, img)
    crop_tuple = tuple(crop) if crop and len(crop) == 4 else None
    raw, mime, (out_w, out_h) = encode_image(img, fmt=fmt, crop=crop_tuple)  # type: ignore[arg-type]
    status = f"changed ({diff_score:.3f})" if changed else "unchanged"
    dims = f"screen {img.width}x{img.height}"
    if crop_tuple:
        dims += f" crop {crop_tuple[0]},{crop_tuple[1]} {out_w}x{out_h}"
    text = f"{note}\n{dims} | {status}".strip()
    return [
        TextContent(type="text", text=text),
        ImageContent(type="image", data=base64.b64encode(raw).decode(), mime_type=mime),
    ]


@mcp.tool()
def vm_doctor() -> str:
    """Check host KVM, container runtime, GPU/DRI, CoW reflink storage, RAM budget, and built golden images.

    @agent gemini-4-neon
    """
    _, report = setup.doctor_report()
    return report


@mcp.tool()
def vm_list() -> str:
    """List golden images, saved snapshots, and active or kept VMs.

    @agent gemini-4-neon
    """
    core.sweep_stopped()
    return core.list_state()


@mcp.tool()
def vm_up(
    name: str,
    os: str | None = None,
    keep: bool = False,
    ram: str | None = None,
    cpus: str | None = None,
    from_snapshot: str | None = None,
    gpu: bool | None = None,
) -> str:
    """Start VM `name` as a fast copy of golden `os` (`windows`, `linux`, `macos`) or `from_snapshot`; boots in ~20s. `keep=True` persists its disk across `vm_down`.

    @agent gemini-4-neon
    """
    core.sweep_stopped()
    vm, _ = _call(
        core.up_vm,
        name=name,
        os_name=os,
        keep=keep,
        ram=ram,
        cpus=cpus,
        from_snapshot=from_snapshot,
        gpu=gpu,
    )
    return core.format_view(vm)


@mcp.tool()
def vm_down(name: str) -> str:
    """Stop VM `name` and delete its disk unless it was started with `keep=True`.

    @agent gemini-4-neon
    """
    ACTIVE_RECORDERS.pop(name, None)
    _call(core.down_vm, name)
    return f"{name} is down"


@mcp.tool()
def vm_view(name: str) -> str:
    """Return web viewer, VNC, RDP, SSH, and shared host directory paths for VM `name`.

    @agent gemini-4-neon
    """
    return core.format_view(_running(name))


@mcp.tool()
def vm_screenshot(
    name: str,
    format: str = "jpeg",
    crop: list[int] | None = None,
    save_to: str | None = None,
) -> list[TextContent | ImageContent]:
    """Capture the current screen of VM `name`. Use `crop=[x, y, w, h]` to zoom into a small region at 1:1 resolution, or `format="png"` for lossless output.

    @agent gemini-4-neon
    """
    vm = _running(name)
    img, _ = _call(capture_image, vm)
    if save_to:
        Path(save_to).parent.mkdir(parents=True, exist_ok=True)
        img.save(save_to)
    changed, diff_score = check_changed(vm.name, img)
    crop_tuple = tuple(crop) if crop and len(crop) == 4 else None
    raw, mime, (out_w, out_h) = encode_image(img, fmt=format, crop=crop_tuple)  # type: ignore[arg-type]
    status = f"changed ({diff_score:.3f})" if changed else "unchanged"
    dims = f"screen {img.width}x{img.height}"
    if crop_tuple:
        dims += f" crop {crop_tuple[0]},{crop_tuple[1]} {out_w}x{out_h}"
    if save_to:
        dims += f" saved {save_to}"
    return [
        TextContent(type="text", text=f"{dims} | {status}"),
        ImageContent(type="image", data=base64.b64encode(raw).decode(), mime_type=mime),
    ]


@mcp.tool()
def vm_click(
    name: str,
    x: float | None = None,
    y: float | None = None,
    text: str | None = None,
    role: str | None = None,
    nth: int = 0,
    button: str = "left",
    double: bool = False,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Click at native pixels `x, y` or on the element matching `text` (supports `a|b` OR targets). Returns the updated screen inline.

    @agent gemini-4-neon
    """
    vm = _running(name)
    (px, py, note), _ = _call(resolve_target, vm, x, y, text, role, nth)
    if vm.name in ACTIVE_RECORDERS:
        pre, _ = _call(capture_image, vm)
        record_action(vm, pre, caption=f"click {text or f'{int(px)},{int(py)}'}", cursor=(px, py), clicked=True)
    _call(pointer, vm, px, py, [button] * (2 if double else 1))
    return _screen(
        vm,
        f"clicked {note}",
        fmt=format,
        record_caption=f"clicked {text or f'{int(px)},{int(py)}'}",
        record_cursor=(px, py),
        record_clicked=False,
    )


@mcp.tool()
def vm_move(
    name: str,
    x: float | None = None,
    y: float | None = None,
    text: str | None = None,
) -> list[TextContent | ImageContent]:
    """Move the pointer to `x, y` or onto the element named `text` (hover). Returns the updated screen inline.

    @agent gemini-4-neon
    """
    vm = _running(name)
    (px, py, note), _ = _call(resolve_target, vm, x, y, text, None, 0)
    _call(pointer, vm, px, py)
    return _screen(vm, f"moved to {note}", record_caption=f"hover {text or f'{int(px)},{int(py)}'}", record_cursor=(px, py))


@mcp.tool()
def vm_type(name: str, text: str, enter: bool = False) -> list[TextContent | ImageContent]:
    """Type ASCII `text` (US layout) into the focused input, optionally pressing Enter. Returns the updated screen inline.

    @agent gemini-4-neon
    """
    vm = _running(name)
    keys, _ = _call(lambda: list(text_keys(text)))
    _call(send_keys, vm, keys + ([["ret"]] if enter else []))
    preview = text if len(text) <= 28 else text[:25] + "..."
    return _screen(vm, f"typed {len(text)} characters", record_caption=f"type {preview!r}")


@mcp.tool()
def vm_key(name: str, combos: list[str]) -> list[TextContent | ImageContent]:
    """Press key combos in order, e.g. `["ctrl-a", "delete"]`, `["alt-f4"]`, `["win-r"]`, `["esc"]`. Returns the updated screen inline.

    @agent gemini-4-neon
    """
    vm = _running(name)
    _call(send_keys, vm, [[qcode(k) for k in combo.split("-")] for combo in combos])
    return _screen(vm, f"pressed {' '.join(combos)}", record_caption=f"key {' '.join(combos)}")


@mcp.tool()
def vm_scroll(name: str, x: float, y: float, amount: int) -> list[TextContent | ImageContent]:
    """Scroll the wheel at `x, y` by `amount` steps (positive scrolls up, negative scrolls down). Returns the updated screen inline.

    @agent gemini-4-neon
    """
    vm = _running(name)
    _call(do_scroll, vm, x, y, amount)
    return _screen(vm, f"scrolled {amount} at {int(x)},{int(y)}", record_caption=f"scroll {amount}", record_cursor=(x, y))


@mcp.tool()
def vm_drag(name: str, x1: float, y1: float, x2: float, y2: float) -> list[TextContent | ImageContent]:
    """Drag with the left button from `x1, y1` to `x2, y2`. Returns the updated screen inline.

    @agent gemini-4-neon
    """
    vm = _running(name)
    _call(do_drag, vm, x1, y1, x2, y2)
    return _screen(vm, f"dragged {int(x1)},{int(y1)} to {int(x2)},{int(y2)}", record_caption="drag", record_cursor=(x2, y2))


@mcp.tool()
def vm_batch(
    name: str,
    steps: list[dict[str, Any]],
    delay: float = 0.25,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Execute multiple UI steps in one round trip and return one final screenshot.

    Each step is an object with `action` in `click`, `move`, `type`, `key`, `scroll`, `drag`, `sleep`, `wait_for`, `wait_change`.
    Example: `[{"action":"click","text":"Username"},{"action":"type","text":"TestUser"},{"action":"click","text":"Sign in"}]`.

    @agent gemini-4-neon
    """
    vm = _running(name)
    try:
        log, _ = _call(run_batch, vm, steps, delay=delay)
    except VmError as exc:
        return _screen(vm, f"ERROR: {exc}", settle=0, fmt=format)
    return _screen(vm, "\n".join(log) or "batch complete", fmt=format)


@mcp.tool()
def vm_ui(name: str, text: str | None = None, role: str | None = None) -> str:
    """List visible on-screen elements as `x y role name` (Windows UIA, Linux AT-SPI, macOS AX/windows), including WebView2/WebKit content.

    @agent gemini-4-neon
    """
    vm = _running(name)
    elements, _ = _call(ui_elements, vm)
    lines = [
        f"{e['x']} {e['y']} {e['role']} {e['name']}"
        for e in elements
        if (not text or text.lower() in e["name"].lower()) and (not role or e["role"] == role.lower())
    ]
    return "\n".join(lines) or "no matching elements"


@mcp.tool()
def vm_wait_for(
    name: str,
    text: str,
    role: str | None = None,
    timeout: int = 60,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Wait up to `timeout` seconds until any element matching `text` (supports `a|b|c` OR matching) appears. Returns the screen inline.

    @agent gemini-4-neon
    """
    vm = _running(name)
    element, _ = _call(wait_for_element, vm, text, role=role, timeout=float(timeout))
    if element:
        note = f"found {element['role']} {element['name']!r} at {element['x']},{element['y']}"
        return _screen(vm, note, settle=0, fmt=format, record_caption=f"appeared: {element['name']}")
    return _screen(vm, f"{text!r} did not appear within {timeout} s", settle=0, fmt=format)


@mcp.tool()
def vm_wait_change(
    name: str,
    mode: str = "change",
    timeout: int = 30,
    stable_for: float = 1.5,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Wait until the screen visibly changes (`mode="change"`) or settles without changing for `stable_for` seconds (`mode="stable"`).

    @agent gemini-4-neon
    """
    vm = _running(name)
    (ok, img), _ = _call(wait_screen_change, vm, mode=mode, timeout=float(timeout), stable_for=stable_for)
    record_action(vm, img, caption=f"screen {mode}" if ok else f"wait {mode} timeout")
    check_changed(vm.name, img)
    raw, mime, _ = encode_image(img, fmt=format)
    status = f"screen reached {mode}" if ok else f"timed out waiting for {mode} ({timeout}s)"
    return [
        TextContent(type="text", text=f"{status}\nscreen {img.width}x{img.height}"),
        ImageContent(type="image", data=base64.b64encode(raw).decode(), mime_type=mime),
    ]


@mcp.tool()
def vm_exec(
    name: str,
    command: str,
    desktop: bool = False,
    detach: bool = False,
    user: str | None = None,
    cwd: str | None = None,
    timeout: int = 600,
) -> str:
    """Run a command in the guest (PowerShell on Windows, sh on Linux/macOS).

    Windows note: when `desktop=False`, commands run as SYSTEM (`$env:CI_HOME` is set to `C:\\Users\\ci`; use `C:\\Users\\ci\\AppData\\...` or `desktop=True` for user `ci`'s profile and GUI).
    Pass `desktop=True` to run in user `ci`'s visible desktop session and wait; `detach=True` launches a GUI app there and returns immediately.
    On Linux, pass `user="ci"` to run fast non-GUI commands as `ci` instead of root.

    @agent gemini-4-neon
    """
    vm = _running(name)
    if desktop or detach:
        if detach:
            _call(core.desktop_exec, vm, command, detach=True, cwd=cwd)
            return "started"
        (code, text), _ = _call(core.desktop_exec, vm, command, timeout=timeout, capture=True, cwd=cwd)
    else:
        (code, text), _ = _call(core.guest_exec, vm, command, timeout=timeout, capture=True, user=user, cwd=cwd)
    return f"exit {code}\n{text}"


@mcp.tool()
def vm_copy(name: str, source: str, destination: str) -> str:
    """Copy a file or directory between host and guest; prefix the guest path with `:` (e.g. `destination=":C:\\ci\\app.exe"`).

    @agent gemini-4-neon
    """
    vm = _running(name)
    if source.startswith(":") == destination.startswith(":"):
        raise VmError("mark exactly one side as the guest with a leading ':'")
    if source.startswith(":"):
        _call(core.copy_out, vm, source[1:], destination)
    else:
        _call(core.copy_in, vm, source, destination[1:])
    return f"copied {source} to {destination}"


@mcp.tool()
def vm_snapshot(name: str, tag: str, restart: bool = True) -> str:
    """Save a CoW disk checkpoint `tag` of VM `name` (stops cleanly, snapshots disk, and restarts if `restart=True`). Boot clones via `vm_up(from_snapshot=tag)`.

    @agent gemini-4-neon
    """
    path, _ = _call(core.snapshot_save, name, tag, restart=restart)
    return f"snapshot {tag!r} saved in {path}"


@mcp.tool()
def vm_restore(name: str, tag: str) -> str:
    """Reset VM `name` back to saved checkpoint `tag` and boot it (~20s).

    @agent gemini-4-neon
    """
    vm, _ = _call(core.snapshot_restore, name, tag)
    return core.format_view(vm)


@mcp.tool()
def vm_record_start(name: str, interval: float = 0.0, badge: str = "") -> str:
    """Start recording actions (plus optional periodic frames every `interval` s) on VM `name` for GIF export via `vm_record_stop`.

    @agent gemini-4-neon
    """
    vm = _running(name)
    rec = SessionRecorder(vm, interval=interval, badge=badge)
    rec.add(capture_image(vm), caption="start")
    ACTIVE_RECORDERS[name] = rec
    return f"recording started on {name}"


@mcp.tool()
def vm_record_stop(name: str, output: str, width: int = 960) -> str:
    """Stop recording on VM `name` and compile an optimized GIF at `output`.

    @agent gemini-4-neon
    """
    rec = ACTIVE_RECORDERS.pop(name, None)
    if rec is None:
        raise VmError(f"no active recording on {name}; call vm_record_start first")
    (path, count), _ = _call(rec.stop_and_save, output, width=width)
    size_kb = path.stat().st_size / 1024
    return f"saved {path} ({count} frames, {size_kb:.0f} KB)"


def main() -> None:
    """Run the `agent-vm-mcp` stdio server.

    @agent gemini-4-neon
    """
    mcp.run()


if __name__ == "__main__":
    main()
