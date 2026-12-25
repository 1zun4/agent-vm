"""Command-line interface for `agent-vm`."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

from . import core, setup
from .input import drag as do_drag
from .input import pointer, qcode, resolve_target, run_batch, send_keys, text_keys
from .input import scroll as do_scroll
from .screen import (
    MAX_FRAMES,
    PeriodicShotRecorder,
    RecordedFrame,
    capture_image,
    encode_image,
    export_gif,
    save_shot,
    screendump,
    wait_screen_change,
)
from .ui import (
    find_window_bounds,
    focus_window,
    format_snapshot,
    list_windows,
    perform_action,
    set_element_value,
    snapshot_ui,
    wait_for_element,
)


def _after(vm: core.Vm, args: argparse.Namespace, label: str) -> None:
    """Save a post-action screenshot unless `--no-shot` was passed.

    @agent gemini-4-neon
    """
    if not args.no_shot:
        time.sleep(args.settle)
        path, (w, h) = save_shot(vm, label)
        print(f"screenshot {path} {w}x{h}", flush=True)


def _cmd_doctor(args: argparse.Namespace) -> int:
    """Run host readiness checks (text or structured JSON).

    @agent gemini-4-neon
    """
    ok, report = setup.doctor_report(as_json=args.json)
    print(report)
    return 0 if ok else 1


def _cmd_setup(args: argparse.Namespace) -> int:
    """Configure MCP client integration or pre-fetch Windows build payloads.

    @agent gemini-4-neon
    """
    if args.what == "mcp":
        print(setup.setup_mcp(args.client, home_override=args.home))
        return 0
    if args.what == "payloads":
        setup.ensure_windows_payloads(profile=args.profile)
        print(f"Windows ({args.profile}) payloads ready in {core.cache_dir() / 'windows'}")
        return 0
    return 1


def _cmd_build(args: argparse.Namespace) -> int:
    """Build a golden VM image.

    @agent gemini-4-neon
    """
    target = core.build_vm(
        args.os,
        force=args.force,
        ram=args.ram,
        cpus=args.cpus,
        disk=args.disk,
        timeout=args.timeout,
        profile=args.profile,
    )
    if target is not None:
        print(f"agent-vm: golden {args.os} ready in {target}")
    return 0


def _cmd_finish(args: argparse.Namespace) -> int:
    """Finalize a manually completed golden build (macOS).

    @agent gemini-4-neon
    """
    vm = core.Vm(f"build-{args.os}")
    if not vm.state:
        core.die(f"no build of {args.os} is running")
    target = core.finish_golden(vm, args.os)
    print(f"agent-vm: golden {args.os} ready in {target}")
    return 0


def _cmd_up(args: argparse.Namespace) -> int:
    """Boot a VM from a golden image or snapshot.

    @agent gemini-4-neon
    """
    gpu = False if args.no_gpu else None
    vm = core.up_vm(
        name=args.name,
        os_name=args.os,
        keep=args.keep,
        fresh=args.fresh,
        ram=args.ram,
        cpus=args.cpus,
        ttl=args.ttl,
        wait=args.wait,
        from_snapshot=args.from_snapshot,
        gpu=gpu,
    )
    print(core.format_view(vm))
    return 0


def _cmd_down(args: argparse.Namespace) -> int:
    """Stop a VM and remove throwaway state.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    core.down_vm(args.name, keep=args.keep, delete=args.delete)
    return 0


def _cmd_list(_: argparse.Namespace) -> int:
    """Print golden images, snapshots, and VMs.

    @agent gemini-4-neon
    """
    print(core.list_state())
    return 0


def _cmd_view(args: argparse.Namespace) -> int:
    """Print connection details for a running VM.

    @agent gemini-4-neon
    """
    print(core.format_view(core.need_vm(args.name)))
    return 0


def _cmd_exec(args: argparse.Namespace) -> int:
    """Run a command inside a VM.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    command = args.command[0] if len(args.command) == 1 else shlex.join(args.command)
    if args.desktop or args.detach:
        recorder = PeriodicShotRecorder(vm, None if args.detach else args.shots)
        try:
            res = core.desktop_exec(vm, command, detach=args.detach, timeout=args.timeout, cwd=args.cwd)
            return int(res) if isinstance(res, int) else int(res[0])
        finally:
            recorder.close()
    res = core.guest_exec(vm, command, timeout=args.timeout, user=args.user, cwd=args.cwd)
    return int(res) if isinstance(res, int) else int(res[0])


def _cmd_cp(args: argparse.Namespace) -> int:
    """Copy a file or directory between host and guest.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    if args.src.startswith(":") == args.dest.startswith(":"):
        core.die("mark exactly one side as the guest with a leading ':'")
    if args.src.startswith(":"):
        core.copy_out(vm, args.src[1:], args.dest)
    else:
        core.copy_in(vm, args.src, args.dest[1:])
    return 0


def _cmd_screenshot(args: argparse.Namespace) -> int:
    """Save a screenshot of a VM (or a single window) to disk.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    if args.window:
        win = find_window_bounds(vm, args.window, focus=args.focus)
        crop = (int(win["x"]), int(win["y"]), int(win["w"]), int(win["h"]))
        img = capture_image(vm)
        fmt = Path(args.file).suffix.lstrip(".") or "png"
        raw, _, (width, height) = encode_image(img, fmt=fmt, crop=crop)
        out = Path(args.file)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(raw)
        print(f"{args.file} {width}x{height} window={win['name']!r} origin={crop[0]},{crop[1]}")
        return 0
    width, height = screendump(vm, args.file)
    print(f"{args.file} {width}x{height}")
    return 0


def _cmd_windows(args: argparse.Namespace) -> int:
    """List visible top-level windows in the guest.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    for w in list_windows(vm):
        star = "*" if w.get("focused") else " "
        print(f"{star} {w['x']:4},{w['y']:4} {w['w']:4}x{w['h']:<4}  {w['name']}")
    return 0


def _cmd_focus(args: argparse.Namespace) -> int:
    """Raise and focus a visible window matching a title substring.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    res = focus_window(vm, args.window)
    if not res.get("ok"):
        core.die(str(res.get("error") or f"could not focus window {args.window!r}"))
    w = res.get("window") or {}
    print(f"focused {w.get('name', args.window)!r} ({w.get('x', 0)},{w.get('y', 0)} {w.get('w', 0)}x{w.get('h', 0)})")
    _after(vm, args, "focus")
    return 0


def _cmd_click(args: argparse.Namespace) -> int:
    """Click a screen coordinate, `#index`, or named UI element (or invoke semantically).

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    if args.semantic and args.button == "left" and not args.double and (args.index is not None or args.text):
        res = perform_action(
            vm,
            element_index=args.index,
            snapshot_id=args.snapshot,
            text=args.text,
            role=args.role,
            window=args.window,
            nth=args.nth,
        )
        if not res.get("ok"):
            core.die(str(res.get("error") or "semantic click failed"))
        el = res["element"]
        print(f"invoked ({res.get('action')}) #{el['id']} {el['role']} {el['name']!r}")
        _after(vm, args, "click")
        return 0
    px, py, note = resolve_target(
        vm,
        args.x,
        args.y,
        args.text,
        args.role,
        args.nth,
        element_index=args.index,
        snapshot_id=args.snapshot,
        window=args.window,
    )
    print(note)
    pointer(vm, px, py, [args.button] * (2 if args.double else 1))
    _after(vm, args, "click")
    return 0


def _cmd_move(args: argparse.Namespace) -> int:
    """Move the mouse pointer to a coordinate, `#index`, or UI element.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    px, py, note = resolve_target(
        vm,
        args.x,
        args.y,
        args.text,
        args.role,
        args.nth,
        element_index=args.index,
        snapshot_id=args.snapshot,
        window=args.window,
    )
    print(note)
    pointer(vm, px, py)
    _after(vm, args, "move")
    return 0


def _cmd_action(args: argparse.Namespace) -> int:
    """Invoke a semantic accessibility action on a control.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    res = perform_action(
        vm,
        element_index=args.index,
        snapshot_id=args.snapshot,
        text=args.text,
        role=args.role,
        window=args.window,
        nth=args.nth,
        action=args.verb,
    )
    if not res.get("ok"):
        core.die(str(res.get("error") or "action failed"))
    el = res["element"]
    print(f"action {res.get('action')!r} on #{el['id']} {el['role']} {el['name']!r}")
    _after(vm, args, "action")
    return 0


def _cmd_set_value(args: argparse.Namespace) -> int:
    """Write arbitrary Unicode text or value directly to an editable control.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    res = set_element_value(
        vm,
        value=args.value,
        element_index=args.index,
        snapshot_id=args.snapshot,
        text=args.text,
        role=args.role,
        window=args.window,
        nth=args.nth,
    )
    if not res.get("ok"):
        core.die(str(res.get("error") or "set-value failed"))
    el = res["element"]
    print(f"set_value on #{el['id']} {el['role']} {el['name'] or '(unnamed)'!r} verified={str(bool(res.get('verified'))).lower()}")
    _after(vm, args, "set-value")
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    """List visible accessibility elements with `#index` handles in the guest.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    snap = snapshot_ui(vm, window=args.window)
    print(format_snapshot(snap, text=args.text, role=args.role, window=args.window, interactive_only=not args.all))
    return 0


def _cmd_wait(args: argparse.Namespace) -> int:
    """Wait until a named element (or visual change/stability) occurs.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    if args.mode in ("change", "stable"):
        ok, img = wait_screen_change(vm, mode=args.mode, timeout=args.timeout, stable_for=args.stable_for)
        path, (w, h) = save_shot(vm, f"wait-{args.mode}", img=img)
        print(f"screenshot {path} {w}x{h}")
        if not ok:
            core.die(f"screen did not reach {args.mode!r} within {args.timeout}s")
        return 0
    if not args.text:
        core.die("pass TEXT to wait for, or `--mode change|stable`")
    el = wait_for_element(vm, args.text, role=args.role, window=args.window, timeout=args.timeout)
    if el:
        print(f"#{el['id']} {el['role']} {el['name']!r} at {el['x']},{el['y']}")
        _after(vm, args, "wait")
        return 0
    save_shot(vm, "wait-timeout")
    core.die(f"{args.text!r} did not appear within {args.timeout} s")
    return 1


def _cmd_watch(args: argparse.Namespace) -> int:
    """Capture screenshots at a fixed interval, optionally exporting a GIF.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    frames: list[RecordedFrame] = []
    count = max(1, int(args.seconds / args.every))
    if args.gif and count > MAX_FRAMES:
        core.die(f"a recording holds {MAX_FRAMES} frames and not {count}; raise --every or lower --seconds")
    for _ in range(count):
        img = capture_image(vm)
        if args.gif:
            frames.append(RecordedFrame(time.time(), img, caption=args.caption or ""))
        else:
            path, (w, h) = save_shot(vm, "watch", img=img)
            print(f"screenshot {path} {w}x{h}", flush=True)
        time.sleep(args.every)
    if args.gif:
        out = export_gif(frames, args.gif, width=args.width, badge=args.badge or "")
        print(f"saved {out} ({len(frames)} frames)")
    return 0


def _cmd_drag(args: argparse.Namespace) -> int:
    """Drag the pointer from x1,y1 to x2,y2.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    do_drag(vm, args.x1, args.y1, args.x2, args.y2)
    _after(vm, args, "drag")
    return 0


def _cmd_scroll(args: argparse.Namespace) -> int:
    """Scroll the mouse wheel at x,y.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    do_scroll(vm, args.x, args.y, args.amount)
    _after(vm, args, "scroll")
    return 0


def _cmd_type(args: argparse.Namespace) -> int:
    """Type text into the focused field.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    keys = list(text_keys(args.text)) + ([["ret"]] if args.enter else [])
    send_keys(vm, keys)
    _after(vm, args, "type")
    return 0


def _cmd_key(args: argparse.Namespace) -> int:
    """Send one or more key combos.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    send_keys(vm, [[qcode(k) for k in combo.split("-")] for combo in args.combos])
    _after(vm, args, "key")
    return 0


def _cmd_batch(args: argparse.Namespace) -> int:
    """Execute a JSON array of UI actions in one command.

    @agent gemini-4-neon
    """
    vm = core.need_vm(args.name)
    raw = Path(args.file).read_text() if args.file else sys.stdin.read()
    steps = json.loads(raw)
    for line in run_batch(vm, steps, delay=args.delay):
        print(line)
    _after(vm, args, "batch")
    return 0


def _cmd_snapshot(args: argparse.Namespace) -> int:
    """Save, restore, or delete a VM disk checkpoint.

    @agent gemini-4-neon
    """
    if args.action == "save":
        path = core.snapshot_save(args.name, args.tag, restart=not args.no_restart)
        print(f"snapshot {args.tag!r} saved in {path}")
        return 0
    if args.action == "restore":
        vm = core.snapshot_restore(args.name, args.tag)
        print(core.format_view(vm))
        return 0
    if args.action == "delete":
        core.snapshot_delete(args.tag)
        print(f"snapshot {args.tag!r} deleted")
        return 0
    return 1


def _cmd_run(args: argparse.Namespace) -> int:
    """One-shot CI runner: boot fresh VM (or snapshot), copy in, run command, fetch outputs, tear down.

    @agent gemini-4-neon
    """
    name = args.name or f"run-{args.os or 'snap'}-{os.getpid()}"
    if core.Vm(name).state:
        core.die(f"{name} exists already, and `run` would delete it; pass another --name")
    try:
        vm = core.up_vm(
            name=name,
            os_name=args.os,
            keep=False,
            fresh=True,
            ram=args.ram,
            cpus=args.cpus,
            ttl=args.timeout / 60 + 0.5,
            wait=15,
            from_snapshot=args.from_snapshot,
        )
        for item in args.copy:
            src, dest = item.split("=", 1)
            core.copy_in(vm, src, dest)
        command = args.command[0] if len(args.command) == 1 else shlex.join(args.command)
        if args.desktop:
            recorder = PeriodicShotRecorder(vm, args.shots)
            try:
                res = core.desktop_exec(vm, command, timeout=args.timeout * 60)
                code = int(res) if isinstance(res, int) else int(res[0])
            finally:
                recorder.close()
        else:
            res = core.guest_exec(vm, command, timeout=args.timeout * 60)
            code = int(res) if isinstance(res, int) else int(res[0])
        for item in args.fetch:
            src, dest = item.split("=", 1)
            core.copy_out(vm, src, dest)
        return code
    finally:
        core.down_vm(name, keep=False)


def _cmd_mcp(_: argparse.Namespace) -> int:
    """Start the persistent MCP server over stdio.

    @agent gemini-4-neon
    """
    from .mcp_server import main as run_mcp

    run_mcp()
    return 0


def _cmd_hub(args: argparse.Namespace) -> int:
    """Serve the VMs to T3 Code's Device panel, and the MCP tools, over HTTP.

    @agent claude-opus-5-6
    """
    from .hub import serve

    serve(args.host, args.port, args.socket)
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level `agent-vm` CLI argument parser.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    parser = argparse.ArgumentParser(
        prog="agent-vm",
        description="Fast, disposable Windows, Linux, and macOS VMs for AI coding agents.",
    )
    sub = parser.add_subparsers(dest="verb", required=True)

    p = sub.add_parser("doctor", help="check KVM, runtime, GPU, CoW storage, and golden images")
    p.add_argument("--json", action="store_true", help="emit machine-readable JSON diagnostics")
    p.set_defaults(handler=_cmd_doctor)
    sub.add_parser("mcp", help="run the persistent stdio MCP server").set_defaults(handler=_cmd_mcp)
    p = sub.add_parser("hub", help="serve VMs to T3 Code's Device panel; needs AGENT_VM_HUB_TOKEN")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=4717)
    p.add_argument("--socket", metavar="PATH", help="listen on a Unix socket instead of a port")
    p.set_defaults(handler=_cmd_hub)
    sub.add_parser("list", help="list golden images, snapshots, and VMs").set_defaults(handler=_cmd_list)

    p = sub.add_parser("setup", help="wire up MCP client config or download Windows payloads")
    p.add_argument("what", choices=["mcp", "payloads"])
    p.add_argument("--client", default="print", choices=["print", "claude", "codex", "cursor", "windsurf"])
    p.add_argument("--home", help="optional AGENT_VM_HOME override to embed in MCP env")
    p.add_argument("--profile", default="dev", choices=["dev", "minimal"])
    p.set_defaults(handler=_cmd_setup)

    p = sub.add_parser("build", help="build a golden VM image (once per OS)")
    p.add_argument("os", choices=list(core.OS_SPECS))
    p.add_argument("--force", action="store_true")
    p.add_argument("--profile", default="dev", choices=["dev", "minimal"], help="Windows build profile (default: dev)")
    p.add_argument("--ram")
    p.add_argument("--cpus")
    p.add_argument("--disk")
    p.add_argument("--timeout", type=int, default=120, help="minutes to wait for install")
    p.set_defaults(handler=_cmd_build)

    p = sub.add_parser("finish", help="promote a hand-finished build (macOS) into the golden image")
    p.add_argument("os", choices=list(core.OS_SPECS))
    p.set_defaults(handler=_cmd_finish)

    p = sub.add_parser("up", help="start a VM from a golden image or saved snapshot")
    p.add_argument("name")
    p.add_argument("--os", choices=list(core.OS_SPECS))
    p.add_argument("--from", dest="from_snapshot", metavar="SNAPSHOT", help="clone from a saved snapshot")
    p.add_argument("--keep", action="store_true", help="keep disk across down/up (sticky)")
    p.add_argument("--fresh", action="store_true", help="reset a kept disk back to the golden image")
    p.add_argument("--no-gpu", action="store_true", help="disable /dev/dri GPU passthrough on Linux")
    p.add_argument("--ram")
    p.add_argument("--cpus")
    p.add_argument("--ttl", type=float, default=8.0, help="hours before throwaway VM auto-stops (podman)")
    p.add_argument("--wait", type=float, default=15.0, help="minutes to wait for guest readiness")
    p.set_defaults(handler=_cmd_up)

    p = sub.add_parser("down", help="stop a VM and remove its disk unless kept")
    p.add_argument("name")
    fate = p.add_mutually_exclusive_group()
    fate.add_argument("--keep", action="store_true")
    fate.add_argument("--delete", action="store_true", help="remove the disk of a kept VM too")
    p.set_defaults(handler=_cmd_down)

    p = sub.add_parser("view", help="show web viewer, VNC, RDP, SSH, and shared folder")
    p.add_argument("name")
    p.set_defaults(handler=_cmd_view)

    p = sub.add_parser("exec", help="run a command inside a VM")
    p.add_argument("name")
    p.add_argument("--desktop", action="store_true", help="run as user ci in the graphical session and wait")
    p.add_argument("--detach", action="store_true", help="launch in the graphical session and return at once")
    p.add_argument("--user", help="Linux non-GUI user (e.g. ci)")
    p.add_argument("--cwd", help="working directory inside guest")
    p.add_argument("--shots", type=float, help="with --desktop: save a screenshot every N seconds")
    p.add_argument("--timeout", type=int, help="seconds before killing command")
    p.add_argument("command", nargs="+")
    p.set_defaults(handler=_cmd_exec)

    p = sub.add_parser("cp", help="copy a file or directory; prefix guest path with ':'")
    p.add_argument("name")
    p.add_argument("src")
    p.add_argument("dest")
    p.set_defaults(handler=_cmd_cp)

    p = sub.add_parser("screenshot", help="capture VM display (or a single window) to PNG or JPEG")
    p.add_argument("name")
    p.add_argument("file")
    p.add_argument("--window", help="crop screenshot to the window matching this substring")
    p.add_argument("--focus", action="store_true", help="with --window: raise and focus the window before capturing")
    p.set_defaults(handler=_cmd_screenshot)

    p = sub.add_parser("windows", help="list visible top-level windows with bounds and focus state")
    p.add_argument("name")
    p.set_defaults(handler=_cmd_windows)

    acting = argparse.ArgumentParser(add_help=False)
    acting.add_argument("--no-shot", action="store_true", help="skip post-action screenshot")
    acting.add_argument("--settle", type=float, default=0.5, help="seconds to wait before post-action screenshot")
    finding = argparse.ArgumentParser(add_help=False)
    finding.add_argument("--text", help="match UI element by name (supports `a|b` OR targets)")
    finding.add_argument("--role", help="filter by role, e.g. button")
    finding.add_argument("--window", help="scope element lookup to windows matching this substring")
    finding.add_argument("--nth", type=int, default=0, help="match index from 0")
    finding.add_argument("--index", type=int, help="target `#index` from the latest `ui` snapshot")
    finding.add_argument("--snapshot", help="require matching snapshot_id when using --index")

    p = sub.add_parser("focus", parents=[acting], help="raise and focus a visible window by title substring")
    p.add_argument("name")
    p.add_argument("window")
    p.set_defaults(handler=_cmd_focus)

    for verb, handler in (("click", _cmd_click), ("move", _cmd_move)):
        p = sub.add_parser(verb, parents=[acting, finding], help=f"{verb} at screen pixels, #index, or named UI element")
        p.add_argument("name")
        p.add_argument("x", type=float, nargs="?")
        p.add_argument("y", type=float, nargs="?")
        if verb == "click":
            p.add_argument("--button", default="left", choices=["left", "right", "middle"])
            p.add_argument("--double", action="store_true")
            p.add_argument("--semantic", action="store_true", help="invoke accessibility action directly instead of pointer click")
        p.set_defaults(handler=handler)

    p = sub.add_parser("action", parents=[acting, finding], help="invoke a semantic accessibility action (Windows UIA / Linux AT-SPI)")
    p.add_argument("name")
    p.add_argument("--verb", help="specific action name (invoke, toggle, select, expand, click, press, activate, focus)")
    p.set_defaults(handler=_cmd_action)

    p = sub.add_parser("set-value", parents=[acting, finding], help="write Unicode text or numeric value directly into an editable control")
    p.add_argument("name")
    p.add_argument("value")
    p.set_defaults(handler=_cmd_set_value)

    p = sub.add_parser("ui", help="list visible accessibility elements with #index handles")
    p.add_argument("name")
    p.add_argument("--text")
    p.add_argument("--role")
    p.add_argument("--window", help="scope tree to windows matching this substring")
    p.add_argument("--all", action="store_true", help="include non-interactive static labels as well")
    p.set_defaults(handler=_cmd_ui)

    p = sub.add_parser("wait", parents=[acting], help="wait for a UI element or visual screen change/stability")
    p.add_argument("name")
    p.add_argument("text", nargs="?")
    p.add_argument("--role")
    p.add_argument("--window", help="scope wait to windows matching this substring")
    p.add_argument("--mode", choices=["element", "change", "stable"], default="element")
    p.add_argument("--stable-for", type=float, default=1.5)
    p.add_argument("--timeout", type=float, default=60.0)
    p.set_defaults(handler=_cmd_wait)

    p = sub.add_parser("watch", help="capture frames on an interval (optionally export a GIF)")
    p.add_argument("name")
    p.add_argument("--every", type=float, default=2.0)
    p.add_argument("--seconds", type=float, default=20.0)
    p.add_argument("--gif", help="save frames as an optimized GIF at this path")
    p.add_argument("--width", type=int, default=960)
    p.add_argument("--badge", help="optional OS/title badge on the GIF")
    p.add_argument("--caption", help="optional caption on the GIF")
    p.set_defaults(handler=_cmd_watch)

    p = sub.add_parser("drag", parents=[acting], help="drag with the left button")
    p.add_argument("name")
    for axis in ("x1", "y1", "x2", "y2"):
        p.add_argument(axis, type=float)
    p.set_defaults(handler=_cmd_drag)

    p = sub.add_parser("scroll", parents=[acting], help="scroll wheel at x,y (positive = up)")
    p.add_argument("name")
    p.add_argument("x", type=float)
    p.add_argument("y", type=float)
    p.add_argument("amount", type=int)
    p.set_defaults(handler=_cmd_scroll)

    p = sub.add_parser("type", parents=[acting], help="type ASCII text (US layout)")
    p.add_argument("name")
    p.add_argument("text")
    p.add_argument("--enter", action="store_true")
    p.set_defaults(handler=_cmd_type)

    p = sub.add_parser("key", parents=[acting], help="send key combos, e.g. ctrl-a delete")
    p.add_argument("name")
    p.add_argument("combos", nargs="+")
    p.set_defaults(handler=_cmd_key)

    p = sub.add_parser("batch", parents=[acting], help="run a JSON array of UI steps from a file or stdin")
    p.add_argument("name")
    p.add_argument("-f", "--file", help="JSON steps file (default: stdin)")
    p.add_argument("--delay", type=float, default=0.25)
    p.set_defaults(handler=_cmd_batch)

    p = sub.add_parser("snapshot", help="save, restore, or delete CoW VM disk checkpoints")
    p.add_argument("action", choices=["save", "restore", "delete"])
    p.add_argument("tag")
    p.add_argument("name", nargs="?", help="VM name (required for save and restore)")
    p.add_argument("--no-restart", action="store_true", help="with save: keep VM stopped after snapshotting")
    p.set_defaults(handler=_cmd_snapshot)

    p = sub.add_parser("run", help="one-shot CI: fresh VM, copy in, execute, fetch outputs, tear down")
    p.add_argument("--os", choices=list(core.OS_SPECS))
    p.add_argument("--from", dest="from_snapshot", metavar="SNAPSHOT")
    p.add_argument("--name")
    p.add_argument("--ram")
    p.add_argument("--cpus")
    p.add_argument("--timeout", type=int, default=60, help="minutes")
    p.add_argument("--copy", action="append", default=[], metavar="HOST=GUEST")
    p.add_argument("--fetch", action="append", default=[], metavar="GUEST=HOST")
    p.add_argument("--desktop", action="store_true")
    p.add_argument("--shots", type=float)
    p.add_argument("command", nargs="+")
    p.set_defaults(handler=_cmd_run)

    return parser


def main(argv: list[str] | None = None) -> None:
    """CLI entrypoint for `agent-vm`.

    @agent gemini-4-neon
    """
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.verb == "snapshot" and args.action in ("save", "restore") and not args.name:
        core.die(f"`agent-vm snapshot {args.action}` requires TAG and VM_NAME")
    if args.verb == "run" and not (args.os or args.from_snapshot):
        core.die("`agent-vm run` requires --os or --from")
    try:
        if args.verb in ("up", "run", "list"):
            core.sweep_stopped()
        code = int(args.handler(args) or 0)
    except (OSError, RuntimeError, ValueError, TimeoutError, subprocess.SubprocessError) as exc:
        core.die(str(exc))
    if not 0 <= code < 256:
        print(f"agent-vm: guest exit code {code}", file=sys.stderr)
        code = 1
    sys.exit(code)


if __name__ == "__main__":
    main()
