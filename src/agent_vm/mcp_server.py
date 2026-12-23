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
    MAX_FRAMES,
    SessionRecorder,
    capture_image,
    check_changed,
    encode_image,
    record_action,
    wait_screen_change,
)
from .ui import (
    UI_SNAPSHOTS,
    clear_snapshot,
    find_window_bounds,
    focus_window,
    format_snapshot,
    list_windows,
    perform_action,
    set_element_value,
    snapshot_ui,
    wait_for_element,
)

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


def _window_crop_from_list(windows: list[dict[str, Any]], window: str) -> tuple[tuple[int, int, int, int], str] | None:
    """Find crop tuple `(x, y, w, h)` and matched window name from a window list.

    @agent gemini-4-neon
    """
    needle = window.lower()
    for win in windows:
        if needle in str(win.get("name", "")).lower() or needle in str(win.get("app", "")).lower():
            return (int(win["x"]), int(win["y"]), int(win["w"]), int(win["h"])), str(win.get("name", window))
    return None


def _observe(
    vm: core.Vm,
    note: str = "",
    settle: float = SETTLE,
    fmt: str = "jpeg",
    crop: list[int] | None = None,
    window: str | None = None,
    screenshot: bool = True,
    include_ui: bool = False,
    interactive_only: bool = True,
    record_caption: str | None = None,
    record_cursor: tuple[float, float] | None = None,
    record_clicked: bool = False,
) -> list[TextContent | ImageContent]:
    """Build post-action observation: optional inline screenshot (cropped to window) and/or compact UI tree.

    @agent gemini-4-neon
    """
    if settle and (screenshot or include_ui or vm.name in ACTIVE_RECORDERS):
        time.sleep(settle)

    snap = None
    ui_block = ""
    if include_ui:
        snap, _ = _call(snapshot_ui, vm, window=window)
        ui_block = format_snapshot(snap, window=window, interactive_only=interactive_only)

    need_capture = screenshot or (record_caption is not None and vm.name in ACTIVE_RECORDERS)
    text_parts = [note] if note else []
    content: list[TextContent | ImageContent] = []

    if need_capture:
        img, _ = _call(capture_image, vm)
        if record_caption is not None:
            record_action(vm, img, caption=record_caption, cursor=record_cursor, clicked=record_clicked)
        if screenshot:
            changed, diff_score = check_changed(vm.name, img)
            crop_tuple: tuple[int, int, int, int] | None = (
                (int(crop[0]), int(crop[1]), int(crop[2]), int(crop[3])) if crop and len(crop) == 4 else None
            )
            matched_win = ""
            if crop_tuple is None and window:
                if snap is not None:
                    hit = _window_crop_from_list(snap.windows, window)
                    if hit is not None:
                        crop_tuple, matched_win = hit
                if crop_tuple is None and vm.name in UI_SNAPSHOTS:
                    hit = _window_crop_from_list(UI_SNAPSHOTS[vm.name].windows, window)
                    if hit is not None:
                        crop_tuple, matched_win = hit
                if crop_tuple is None:
                    win_info, _ = _call(find_window_bounds, vm, window)
                    crop_tuple = (int(win_info["x"]), int(win_info["y"]), int(win_info["w"]), int(win_info["h"]))
                    matched_win = str(win_info.get("name", window))
            raw, mime, (out_w, out_h) = encode_image(img, fmt=fmt, crop=crop_tuple)
            status = f"changed ({diff_score:.3f})" if changed else "unchanged"
            dims = f"screen {img.width}x{img.height}"
            if crop_tuple:
                win_note = f" window {matched_win!r}" if matched_win else ""
                dims += f"{win_note} crop {crop_tuple[0]},{crop_tuple[1]} {out_w}x{out_h}"
            text_parts.append(f"{dims} | {status}")
            if ui_block:
                text_parts.append(ui_block)
            content.append(TextContent(type="text", text="\n".join(text_parts).strip()))
            content.append(ImageContent(type="image", data=base64.b64encode(raw).decode(), mime_type=mime))
            return content

    if ui_block:
        text_parts.append(ui_block)
    content.append(TextContent(type="text", text="\n".join(text_parts).strip() or "ok"))
    return content


@mcp.tool()
def vm_doctor(as_json: bool = False) -> str:
    """Check host KVM, container runtime, GPU/DRI, CoW reflink storage, RAM budget, and built golden images. Pass `as_json=True` for structured JSON.

    @agent gemini-4-neon
    """
    _, report = setup.doctor_report(as_json=as_json)
    return report


@mcp.tool()
def vm_list() -> str:
    """List golden images, saved snapshots, and active or kept VMs.

    @agent gemini-4-neon
    """
    _call(core.sweep_stopped)
    return _call(core.list_state)[0]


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
    """Start VM `name` as a fast copy of golden `os` (`windows`, `linux`, `macos`) or `from_snapshot`; boots in ~10-20s. `keep=True` persists its disk across `vm_down`.

    @agent gemini-4-neon
    """
    _call(core.sweep_stopped)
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
    clear_snapshot(name)
    _call(core.down_vm, name)
    return f"{name} is down"


@mcp.tool()
def vm_view(name: str) -> str:
    """Return web viewer, VNC, RDP, SSH, and shared host directory paths for VM `name`.

    @agent gemini-4-neon
    """
    return core.format_view(_running(name))


@mcp.tool()
def vm_windows(name: str) -> str:
    """List visible top-level windows in VM `name` with title, focus state (`*`), and bounds `x,y wxh`.

    @agent gemini-4-neon
    """
    vm = _running(name)
    windows, _ = _call(list_windows, vm)
    if not windows:
        return "no visible windows"
    lines = []
    for w in windows:
        star = "*" if w.get("focused") else " "
        app = f" [{w['app']}]" if w.get("app") and w["app"] != w["name"] else ""
        lines.append(f"{star} {w['x']},{w['y']} {w['w']}x{w['h']}  {w['name']}{app}")
    return "\n".join(lines)


@mcp.tool()
def vm_focus_window(
    name: str,
    window: str,
    screenshot: bool = True,
    include_ui: bool = False,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Raise and focus a visible window matching `window` substring on Windows, Linux, or macOS.

    @agent gemini-4-neon
    """
    vm = _running(name)
    res, _ = _call(focus_window, vm, window)
    if not res.get("ok"):
        raise VmError(str(res.get("error") or f"could not focus window {window!r}"))
    win = res.get("window") or {}
    note = f"focused window {win.get('name', window)!r} ({win.get('x', 0)},{win.get('y', 0)} {win.get('w', 0)}x{win.get('h', 0)})"
    win_crop = (
        [int(win["x"]), int(win["y"]), int(win["w"]), int(win["h"])]
        if win.get("w", 0) > 0 and win.get("h", 0) > 0
        else None
    )
    return _observe(
        vm,
        note,
        settle=0.15,
        fmt=format,
        crop=win_crop,
        window=window,
        screenshot=screenshot,
        include_ui=include_ui,
        record_caption=f"focus {win.get('name', window)}",
    )


@mcp.tool()
def vm_screenshot(
    name: str,
    format: str = "jpeg",
    crop: list[int] | None = None,
    window: str | None = None,
    focus: bool = False,
    save_to: str | None = None,
) -> list[TextContent | ImageContent]:
    """Capture the current screen of VM `name`. Pass `window="App"` to crop to one window (and `focus=True` to raise it first), `crop=[x, y, w, h]` for 1:1 region zoom, or `format="png"` for lossless output.

    @agent gemini-4-neon
    """
    vm = _running(name)
    crop_tuple: tuple[int, int, int, int] | None = (
        (int(crop[0]), int(crop[1]), int(crop[2]), int(crop[3])) if crop and len(crop) == 4 else None
    )
    matched_win = ""
    if crop_tuple is None and window:
        win_info, _ = _call(find_window_bounds, vm, window, focus=focus)
        crop_tuple = (int(win_info["x"]), int(win_info["y"]), int(win_info["w"]), int(win_info["h"]))
        matched_win = str(win_info.get("name", window))

    img, _ = _call(capture_image, vm)
    changed, diff_score = check_changed(vm.name, img)
    raw, mime, (out_w, out_h) = encode_image(img, fmt=format, crop=crop_tuple)
    if save_to:
        out_path = Path(save_to)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(raw)
    status = f"changed ({diff_score:.3f})" if changed else "unchanged"
    dims = f"screen {img.width}x{img.height}"
    if crop_tuple:
        win_note = f" window {matched_win!r}" if matched_win else ""
        dims += f"{win_note} crop {crop_tuple[0]},{crop_tuple[1]} {out_w}x{out_h}"
    if save_to:
        dims += f" saved {save_to}"
    return [
        TextContent(type="text", text=f"{dims} | {status}"),
        ImageContent(type="image", data=base64.b64encode(raw).decode(), mime_type=mime),
    ]


@mcp.tool()
def vm_ui(
    name: str,
    text: str | None = None,
    role: str | None = None,
    window: str | None = None,
    interactive_only: bool = True,
) -> str:
    """List visible on-screen elements with `snapshot_id` and `#index` handles (Windows UIA, Linux AT-SPI, macOS AX/windows).

    Defaults to `interactive_only=True` to cut static-text noise; pass `interactive_only=False` to include static labels with the exact same `#index` values, or `window="App"` to scope to one window.

    @agent gemini-4-neon
    """
    vm = _running(name)
    snap, _ = _call(snapshot_ui, vm, window=window)
    return format_snapshot(snap, text=text, role=role, window=window, interactive_only=interactive_only)


@mcp.tool()
def vm_click(
    name: str,
    x: float | None = None,
    y: float | None = None,
    text: str | None = None,
    role: str | None = None,
    nth: int = 0,
    element_index: int | None = None,
    snapshot_id: str | None = None,
    window: str | None = None,
    button: str = "left",
    double: bool = False,
    semantic: bool = False,
    screenshot: bool = True,
    include_ui: bool = False,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Click at native pixels `x, y`, by `#element_index` (with optional `snapshot_id` staleness check), or on the element matching `text` (supports `a|b` OR targets).

    Pass `semantic=True` to invoke the control's accessibility action directly (Windows UIA / Linux AT-SPI) without moving the pointer.
    Pass `screenshot=False` to skip vision tokens, `include_ui=True` to get the fresh UI tree in the same turn, and `window="App"` to scope both lookup and observation.

    @agent gemini-4-neon
    """
    vm = _running(name)
    if semantic and button == "left" and not double and (element_index is not None or text):
        res, _ = _call(
            perform_action,
            vm,
            element_index=element_index,
            snapshot_id=snapshot_id,
            text=text,
            role=role,
            window=window,
            nth=nth,
        )
        if not res.get("ok"):
            raise VmError(str(res.get("error") or "semantic click failed"))
        el = res["element"]
        el_label = el["name"] or f"#{el['id']}"
        return _observe(
            vm,
            f"invoked ({res.get('action')}) #{el['id']} {el['role']} {el['name']!r}",
            fmt=format,
            window=window,
            screenshot=screenshot,
            include_ui=include_ui,
            record_caption=f"invoke {el_label}",
            record_cursor=(float(el["x"]), float(el["y"])),
            record_clicked=True,
        )

    (px, py, note), _ = _call(
        resolve_target,
        vm,
        x,
        y,
        text,
        role,
        nth,
        element_index=element_index,
        snapshot_id=snapshot_id,
        window=window,
    )
    label = text or (f"#{element_index}" if element_index is not None else f"{int(px)},{int(py)}")
    if vm.name in ACTIVE_RECORDERS:
        pre, _ = _call(capture_image, vm)
        record_action(vm, pre, caption=f"click {label}", cursor=(px, py), clicked=True)
    _call(pointer, vm, px, py, [button] * (2 if double else 1))
    return _observe(
        vm,
        f"clicked {note}",
        fmt=format,
        window=window,
        screenshot=screenshot,
        include_ui=include_ui,
        record_caption=f"clicked {label}",
        record_cursor=(px, py),
        record_clicked=False,
    )


@mcp.tool()
def vm_perform_action(
    name: str,
    element_index: int | None = None,
    snapshot_id: str | None = None,
    text: str | None = None,
    role: str | None = None,
    window: str | None = None,
    nth: int = 0,
    action: str | None = None,
    screenshot: bool = True,
    include_ui: bool = False,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Invoke a semantic accessibility action (`invoke`, `toggle`, `select`, `expand`, `click`, `press`, `activate`, `focus`) on an element by `#element_index` or `text` (Windows UIA / Linux AT-SPI).

    @agent gemini-4-neon
    """
    vm = _running(name)
    res, _ = _call(
        perform_action,
        vm,
        element_index=element_index,
        snapshot_id=snapshot_id,
        text=text,
        role=role,
        window=window,
        nth=nth,
        action=action,
    )
    if not res.get("ok"):
        raise VmError(str(res.get("error") or "perform_action failed"))
    el = res["element"]
    el_label = el["name"] or f"#{el['id']}"
    note = f"action {res.get('action')!r} on #{el['id']} {el['role']} {el['name']!r}"
    return _observe(
        vm,
        note,
        fmt=format,
        window=window,
        screenshot=screenshot,
        include_ui=include_ui,
        record_caption=f"{res.get('action')} {el_label}",
        record_cursor=(float(el["x"]), float(el["y"])),
        record_clicked=True,
    )


@mcp.tool()
def vm_set_value(
    name: str,
    value: str,
    element_index: int | None = None,
    snapshot_id: str | None = None,
    text: str | None = None,
    role: str | None = None,
    window: str | None = None,
    nth: int = 0,
    screenshot: bool = True,
    include_ui: bool = False,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Write arbitrary Unicode text or numeric values directly to an editable accessibility control (Windows UIA ValuePattern / Linux AT-SPI EditableText) and verify readback (`verified: true/false`).

    @agent gemini-4-neon
    """
    vm = _running(name)
    res, _ = _call(
        set_element_value,
        vm,
        value=value,
        element_index=element_index,
        snapshot_id=snapshot_id,
        text=text,
        role=role,
        window=window,
        nth=nth,
    )
    if not res.get("ok"):
        raise VmError(str(res.get("error") or "set_value failed"))
    el = res["element"]
    verified = bool(res.get("verified", False))
    is_pwd = bool(res.get("password", False))
    actual = str(res.get("value", ""))
    status = f"verified={str(verified).lower()}"
    if is_pwd:
        status += " (password field)"
    elif not verified:
        preview = actual if len(actual) <= 60 else actual[:57] + "..."
        status += f" (readback={preview!r})"
    note = f"set_value on #{el['id']} {el['role']} {el['name'] or '(unnamed)'!r} | {status}"
    preview_val = value if len(value) <= 28 else value[:25] + "..."
    return _observe(
        vm,
        note,
        fmt=format,
        window=window,
        screenshot=screenshot,
        include_ui=include_ui,
        record_caption=f"set_value {preview_val!r}",
        record_cursor=(float(el["x"]), float(el["y"])),
    )


@mcp.tool()
def vm_move(
    name: str,
    x: float | None = None,
    y: float | None = None,
    text: str | None = None,
    element_index: int | None = None,
    snapshot_id: str | None = None,
    window: str | None = None,
    screenshot: bool = True,
    include_ui: bool = False,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Move the pointer to `x, y`, `#element_index`, or onto the element named `text` (hover).

    @agent gemini-4-neon
    """
    vm = _running(name)
    (px, py, note), _ = _call(
        resolve_target,
        vm,
        x,
        y,
        text,
        None,
        0,
        element_index=element_index,
        snapshot_id=snapshot_id,
        window=window,
    )
    _call(pointer, vm, px, py)
    return _observe(
        vm,
        f"moved to {note}",
        fmt=format,
        window=window,
        screenshot=screenshot,
        include_ui=include_ui,
        record_caption=f"hover {text or f'{int(px)},{int(py)}'}",
        record_cursor=(px, py),
    )


@mcp.tool()
def vm_type(
    name: str,
    text: str,
    enter: bool = False,
    screenshot: bool = True,
    include_ui: bool = False,
    window: str | None = None,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Type ASCII `text` (US layout) into the focused input, optionally pressing Enter. For Unicode text, prefer `vm_set_value`.

    @agent gemini-4-neon
    """
    vm = _running(name)
    keys, _ = _call(lambda: list(text_keys(text)))
    _call(send_keys, vm, keys + ([["ret"]] if enter else []))
    preview = text if len(text) <= 28 else text[:25] + "..."
    return _observe(
        vm,
        f"typed {len(text)} characters",
        fmt=format,
        window=window,
        screenshot=screenshot,
        include_ui=include_ui,
        record_caption=f"type {preview!r}",
    )


@mcp.tool()
def vm_key(
    name: str,
    combos: list[str],
    screenshot: bool = True,
    include_ui: bool = False,
    window: str | None = None,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Press key combos in order, e.g. `["ctrl-a", "delete"]`, `["alt-f4"]`, `["win-r"]`, `["esc"]`.

    @agent gemini-4-neon
    """
    vm = _running(name)
    _call(send_keys, vm, [[qcode(k) for k in combo.split("-")] for combo in combos])
    return _observe(
        vm,
        f"pressed {' '.join(combos)}",
        fmt=format,
        window=window,
        screenshot=screenshot,
        include_ui=include_ui,
        record_caption=f"key {' '.join(combos)}",
    )


@mcp.tool()
def vm_scroll(
    name: str,
    x: float,
    y: float,
    amount: int,
    screenshot: bool = True,
    include_ui: bool = False,
    window: str | None = None,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Scroll the wheel at `x, y` by `amount` steps (positive scrolls up, negative scrolls down).

    @agent gemini-4-neon
    """
    vm = _running(name)
    _call(do_scroll, vm, x, y, amount)
    return _observe(
        vm,
        f"scrolled {amount} at {int(x)},{int(y)}",
        fmt=format,
        window=window,
        screenshot=screenshot,
        include_ui=include_ui,
        record_caption=f"scroll {amount}",
        record_cursor=(x, y),
    )


@mcp.tool()
def vm_drag(
    name: str,
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    screenshot: bool = True,
    include_ui: bool = False,
    window: str | None = None,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Drag with the left button from `x1, y1` to `x2, y2`.

    @agent gemini-4-neon
    """
    vm = _running(name)
    _call(do_drag, vm, x1, y1, x2, y2)
    return _observe(
        vm,
        f"dragged {int(x1)},{int(y1)} to {int(x2)},{int(y2)}",
        fmt=format,
        window=window,
        screenshot=screenshot,
        include_ui=include_ui,
        record_caption="drag",
        record_cursor=(x2, y2),
    )


@mcp.tool()
def vm_batch(
    name: str,
    steps: list[dict[str, Any]],
    delay: float = 0.25,
    screenshot: bool = True,
    include_ui: bool = False,
    window: str | None = None,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Execute multiple UI steps in one round trip and return one final observation (screenshot and/or compact UI tree).

    Each step is an object with `action` in `click`, `perform_action`, `set_value`, `focus_window`, `move`, `type`, `key`, `scroll`, `drag`, `sleep`, `wait_for`, `wait_change`.
    Example: `[{"action":"focus_window","window":"Notepad"},{"action":"set_value","text":"Text Editor","value":"Grüß Gott!"},{"action":"click","text":"Save","semantic":true}]`.

    @agent gemini-4-neon
    """
    vm = _running(name)
    try:
        log, _ = _call(run_batch, vm, steps, delay=delay)
    except VmError as exc:
        return _observe(
            vm,
            f"ERROR: {exc}",
            settle=0,
            fmt=format,
            window=window,
            screenshot=True,
            include_ui=include_ui,
        )
    return _observe(
        vm,
        "\n".join(log) or "batch complete",
        fmt=format,
        window=window,
        screenshot=screenshot,
        include_ui=include_ui,
    )


@mcp.tool()
def vm_wait_for(
    name: str,
    text: str,
    role: str | None = None,
    window: str | None = None,
    timeout: int = 60,
    screenshot: bool = True,
    include_ui: bool = False,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Wait up to `timeout` seconds until any element matching `text` (supports `a|b|c` OR matching) appears.

    @agent gemini-4-neon
    """
    vm = _running(name)
    element, _ = _call(wait_for_element, vm, text, role=role, window=window, timeout=float(timeout))
    if element:
        note = f"found #{element['id']} {element['role']} {element['name']!r} at {element['x']},{element['y']}"
        return _observe(
            vm,
            note,
            settle=0,
            fmt=format,
            window=window,
            screenshot=screenshot,
            include_ui=include_ui,
            record_caption=f"appeared: {element['name']}",
        )
    return _observe(
        vm,
        f"{text!r} did not appear within {timeout} s",
        settle=0,
        fmt=format,
        window=window,
        screenshot=screenshot,
        include_ui=include_ui,
    )


@mcp.tool()
def vm_wait_change(
    name: str,
    mode: str = "change",
    timeout: int = 30,
    stable_for: float = 1.5,
    screenshot: bool = True,
    include_ui: bool = False,
    window: str | None = None,
    format: str = "jpeg",
) -> list[TextContent | ImageContent]:
    """Wait until the screen visibly changes (`mode="change"`) or settles without changing for `stable_for` seconds (`mode="stable"`).

    @agent gemini-4-neon
    """
    vm = _running(name)
    (ok, img), _ = _call(wait_screen_change, vm, mode=mode, timeout=float(timeout), stable_for=stable_for)
    record_action(vm, img, caption=f"screen {mode}" if ok else f"wait {mode} timeout")
    status = f"screen reached {mode}" if ok else f"timed out waiting for {mode} ({timeout}s)"
    if not screenshot:
        return _observe(vm, status, settle=0, fmt=format, window=window, screenshot=False, include_ui=include_ui)

    check_changed(vm.name, img)
    ui_block = ""
    crop_tuple: tuple[int, int, int, int] | None = None
    matched_win = ""
    if include_ui:
        snap, _ = _call(snapshot_ui, vm, window=window)
        ui_block = format_snapshot(snap, window=window, interactive_only=True)
        if window:
            hit = _window_crop_from_list(snap.windows, window)
            if hit is not None:
                crop_tuple, matched_win = hit
    elif window:
        win_info, _ = _call(find_window_bounds, vm, window)
        crop_tuple = (int(win_info["x"]), int(win_info["y"]), int(win_info["w"]), int(win_info["h"]))
        matched_win = str(win_info.get("name", window))
    raw, mime, (out_w, out_h) = encode_image(img, fmt=format, crop=crop_tuple)
    dims = f"screen {img.width}x{img.height}"
    if crop_tuple:
        dims += f" window {matched_win!r} crop {crop_tuple[0]},{crop_tuple[1]} {out_w}x{out_h}"
    parts = [status, dims]
    if ui_block:
        parts.append(ui_block)
    return [
        TextContent(type="text", text="\n".join(parts)),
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
    A detached job does not count as use: with a hub, a VM without a call or viewer stops after 30 minutes (2 hours with `keep=True`), so look in on it.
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
    """Reset VM `name` back to saved checkpoint `tag` and boot it (~10-20s).

    @agent gemini-4-neon
    """
    clear_snapshot(name)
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
    full = "; it was full, what came after that is missing" if count == MAX_FRAMES else ""
    return f"saved {path} ({count} frames, {size_kb:.0f} KB){full}"


def main() -> None:
    """Run the `agent-vm-mcp` stdio server.

    @agent gemini-4-neon
    """
    mcp.run()


if __name__ == "__main__":
    main()
