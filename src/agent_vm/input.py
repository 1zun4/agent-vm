"""Mouse, keyboard, drag, scroll, and multi-step batch input over QEMU QMP."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

from .core import Channel, Vm, die, qmp
from .screen import ACTIVE_RECORDERS, capture_image, record_action, screen_size, wait_screen_change
from .ui import (
    GuestInput,
    find_element,
    focus_window,
    get_cached_element,
    perform_action,
    set_element_value,
    wait_for_element,
)

SHIFTED = dict(zip('~!@#$%^&*()_+{}|:"<>?', "`1234567890-=[]\\;',./"))
QCODES = {
    "`": "grave_accent",
    "-": "minus",
    "=": "equal",
    "[": "bracket_left",
    "]": "bracket_right",
    "\\": "backslash",
    ";": "semicolon",
    "'": "apostrophe",
    ",": "comma",
    ".": "dot",
    "/": "slash",
    " ": "spc",
    "\n": "ret",
    "\t": "tab",
}
ALIASES = {
    "enter": "ret",
    "return": "ret",
    "escape": "esc",
    "del": "delete",
    "win": "meta_l",
    "super": "meta_l",
    "cmd": "meta_l",
    "meta": "meta_l",
    "space": "spc",
    "backspace": "backspace",
    "pgup": "pgup",
    "pgdn": "pgdn",
}


def qcode(name: str) -> str:
    """Normalize a key name or alias to a QEMU QKeyCode.

    @agent gemini-4-neon
    """
    low = ALIASES.get(name.lower(), name.lower())
    return QCODES.get(low, low)


def text_keys(text: str) -> Iterator[list[str]]:
    """Yield QEMU key-chord sequences to type ASCII text on a US layout.

    @agent gemini-4-neon
    """
    for char in text:
        if char.isalpha() and char.isascii():
            yield ["shift", char.lower()] if char.isupper() else [char]
        elif char.isdigit():
            yield [char]
        elif char in SHIFTED:
            yield ["shift", qcode(SHIFTED[char])]
        elif char in QCODES:
            yield [QCODES[char]]
        else:
            die(f"cannot type {char!r}; copy a file in instead")


def controls(vm: Vm) -> Channel | GuestInput:
    """Open the input channel of a VM: QMP, or the guest helper when no local QEMU runs it.

    @agent claude-opus-5-6
    """
    return GuestInput(vm) if vm.ssh else qmp(vm)


def pointer(vm: Vm, x: float, y: float, buttons: list[str] | tuple[str, ...] = (), down_up: bool = True) -> None:
    """Move the VM pointer to native screen pixel `(x, y)` and optionally click buttons.

    @agent gemini-4-neon
    """
    width, height = screen_size(vm)
    move = [
        {"type": "abs", "data": {"axis": "x", "value": round(x * 32767 / max(width - 1, 1))}},
        {"type": "abs", "data": {"axis": "y", "value": round(y * 32767 / max(height - 1, 1))}},
    ]
    with controls(vm) as ch:
        ch.call("input-send-event", events=move)
        if buttons:
            time.sleep(0.08)
        for idx, button in enumerate(buttons):
            if idx > 0:
                time.sleep(0.06)
            ch.call("input-send-event", events=[{"type": "btn", "data": {"button": button, "down": True}}])
            if down_up:
                time.sleep(0.15)
                ch.call("input-send-event", events=[{"type": "btn", "data": {"button": button, "down": False}}])


def drag(vm: Vm, x1: float, y1: float, x2: float, y2: float) -> None:
    """Drag with the left mouse button from `(x1, y1)` to `(x2, y2)`.

    @agent gemini-4-neon
    """
    width, height = screen_size(vm)

    def scale(val: float, size: int) -> int:
        return round(val * 32767 / max(size - 1, 1))

    with controls(vm) as ch:
        ch.call(
            "input-send-event",
            events=[
                {"type": "abs", "data": {"axis": "x", "value": scale(x1, width)}},
                {"type": "abs", "data": {"axis": "y", "value": scale(y1, height)}},
            ],
        )
        time.sleep(0.1)
        ch.call("input-send-event", events=[{"type": "btn", "data": {"button": "left", "down": True}}])
        time.sleep(0.1)
        steps = max(1, int(max(abs(x2 - x1), abs(y2 - y1)) / 4))
        for step in range(1, steps + 1):
            x = x1 + (x2 - x1) * step / steps
            y = y1 + (y2 - y1) * step / steps
            ch.call(
                "input-send-event",
                events=[
                    {"type": "abs", "data": {"axis": "x", "value": scale(x, width)}},
                    {"type": "abs", "data": {"axis": "y", "value": scale(y, height)}},
                ],
            )
            time.sleep(0.016)
        time.sleep(0.1)
        ch.call("input-send-event", events=[{"type": "btn", "data": {"button": "left", "down": False}}])


def scroll(vm: Vm, x: float, y: float, amount: int) -> None:
    """Scroll the mouse wheel at `(x, y)` by `amount` steps (positive scrolls up).

    @agent gemini-4-neon
    """
    pointer(vm, x, y)
    button = "wheel-up" if amount > 0 else "wheel-down"
    with controls(vm) as ch:
        for _ in range(abs(amount)):
            ch.call("input-send-event", events=[{"type": "btn", "data": {"button": button, "down": True}}])
            ch.call("input-send-event", events=[{"type": "btn", "data": {"button": button, "down": False}}])


def send_keys(vm: Vm, combos: list[list[str]]) -> None:
    """Press and release key chords one after another; every key is up again when this returns.

    QMP's `send-key` queues its delays inside QEMU, which would let the next action overtake longer texts.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    with controls(vm) as ch:
        for keys in combos:
            for chord, down, pause in ((keys, True, 0.04), (keys[::-1], False, 0.03)):
                keyboard = [{"type": "key", "data": {"key": {"type": "qcode", "data": k}, "down": down}} for k in chord]
                ch.call("input-send-event", events=keyboard)
                time.sleep(pause)


def resolve_target(
    vm: Vm,
    x: float | None = None,
    y: float | None = None,
    text: str | None = None,
    role: str | None = None,
    nth: int = 0,
    element_index: int | None = None,
    snapshot_id: str | None = None,
    window: str | None = None,
) -> tuple[float, float, str]:
    """Resolve pixel coordinates, `#element_index`, or a named accessibility element into `(x, y, description)`.

    @agent gemini-4-neon
    """
    if element_index is not None:
        element = get_cached_element(vm, element_index, snapshot_id=snapshot_id)
        label = element["name"] or "(unnamed)"
        return (
            float(element["x"]),
            float(element["y"]),
            f"#{element['id']} {element['role']} {label!r} at {element['x']},{element['y']}",
        )
    if text:
        element = find_element(vm, text, role=role, nth=nth, window=window)
        if not element:
            scope = f" in window {window!r}" if window else ""
            raise ValueError(f"no element named {text!r}{scope} on screen; call vm_ui to list visible controls")
        return (
            float(element["x"]),
            float(element["y"]),
            f"#{element['id']} {element['role']} {element['name']!r} at {element['x']},{element['y']}",
        )
    if x is None or y is None:
        raise ValueError("specify x and y, element_index, or text")
    return float(x), float(y), f"at {int(x)},{int(y)}"


def run_batch(
    vm: Vm,
    steps: list[dict[str, Any]],
    delay: float = 0.25,
) -> list[str]:
    """Execute a sequence of UI input steps in a single round trip, returning a log of completed steps.

    Supported actions: `click`, `move`, `type`, `key`, `scroll`, `drag`, `sleep`,
    `wait_for`, `wait_change`, `set_value`, `perform_action`, `focus_window`.

    @agent gemini-4-neon
    """
    log: list[str] = []
    recording = vm.name in ACTIVE_RECORDERS
    for idx, step in enumerate(steps):
        action = str(step.get("action", "")).lower().strip()
        try:
            if action == "click":
                semantic = bool(step.get("semantic", False))
                button = str(step.get("button", "left"))
                double = bool(step.get("double", False))
                if semantic and button == "left" and not double and (step.get("element_index") is not None or step.get("text")):
                    res = perform_action(
                        vm,
                        element_index=step.get("element_index"),
                        snapshot_id=step.get("snapshot_id"),
                        text=step.get("text"),
                        role=step.get("role"),
                        window=step.get("window"),
                        nth=int(step.get("nth", 0)),
                    )
                    if not res.get("ok"):
                        raise RuntimeError(str(res.get("error") or "semantic click failed"))
                    el = res["element"]
                    log.append(f"{idx + 1}. invoked ({res.get('action')}) #{el['id']} {el['role']} {el['name']!r}")
                else:
                    px, py, note = resolve_target(
                        vm,
                        x=step.get("x"),
                        y=step.get("y"),
                        text=step.get("text"),
                        role=step.get("role"),
                        nth=int(step.get("nth", 0)),
                        element_index=step.get("element_index"),
                        snapshot_id=step.get("snapshot_id"),
                        window=step.get("window"),
                    )
                    if recording:
                        caption_target = step.get("text") or (
                            f"#{step['element_index']}" if step.get("element_index") is not None else f"{int(px)},{int(py)}"
                        )
                        record_action(vm, capture_image(vm), caption=f"click {caption_target}", cursor=(px, py), clicked=True)
                    pointer(vm, px, py, [button] * (2 if double else 1))
                    log.append(f"{idx + 1}. clicked {note}")
            elif action == "perform_action":
                res = perform_action(
                    vm,
                    element_index=step.get("element_index"),
                    snapshot_id=step.get("snapshot_id"),
                    text=step.get("text"),
                    role=step.get("role"),
                    window=step.get("window"),
                    nth=int(step.get("nth", 0)),
                    action=step.get("verb") or step.get("op"),
                )
                if not res.get("ok"):
                    raise RuntimeError(str(res.get("error") or "perform_action failed"))
                el = res["element"]
                log.append(f"{idx + 1}. action {res.get('action')} on #{el['id']} {el['role']} {el['name']!r}")
            elif action == "set_value":
                if "value" not in step:
                    raise ValueError("set_value requires `value`")
                res = set_element_value(
                    vm,
                    value=str(step["value"]),
                    element_index=step.get("element_index"),
                    snapshot_id=step.get("snapshot_id"),
                    text=step.get("text"),
                    role=step.get("role"),
                    window=step.get("window"),
                    nth=int(step.get("nth", 0)),
                )
                if not res.get("ok"):
                    raise RuntimeError(str(res.get("error") or "set_value failed"))
                el = res["element"]
                ver = "verified" if res.get("verified") else ("password" if res.get("password") else "unverified")
                log.append(f"{idx + 1}. set_value ({ver}) on #{el['id']} {el['role']} {el['name']!r}")
            elif action == "focus_window":
                win_name = str(step.get("window") or "")
                if not win_name:
                    raise ValueError("focus_window requires `window`")
                res = focus_window(vm, win_name)
                if not res.get("ok"):
                    raise RuntimeError(str(res.get("error") or f"could not focus window {win_name!r}"))
                w = res.get("window") or {}
                log.append(f"{idx + 1}. focused window {w.get('name', win_name)!r}")
            elif action == "move":
                px, py, note = resolve_target(
                    vm,
                    x=step.get("x"),
                    y=step.get("y"),
                    text=step.get("text"),
                    role=step.get("role"),
                    nth=int(step.get("nth", 0)),
                    element_index=step.get("element_index"),
                    snapshot_id=step.get("snapshot_id"),
                    window=step.get("window"),
                )
                pointer(vm, px, py)
                if recording:
                    record_action(vm, capture_image(vm), caption=f"hover {step.get('text') or f'{int(px)},{int(py)}'}", cursor=(px, py), clicked=False)
                log.append(f"{idx + 1}. moved {note}")
            elif action == "type":
                text = str(step.get("text", ""))
                enter = bool(step.get("enter", False))
                keys = list(text_keys(text)) + ([["ret"]] if enter else [])
                send_keys(vm, keys)
                if recording:
                    time.sleep(0.15)
                    preview = text if len(text) <= 28 else text[:25] + "..."
                    record_action(vm, capture_image(vm), caption=f"type {preview!r}")
                log.append(f"{idx + 1}. typed {len(text)} chars" + (" + enter" if enter else ""))
            elif action == "key":
                raw = step.get("combos") or step.get("keys") or []
                combos = [raw] if isinstance(raw, str) else list(raw)
                send_keys(vm, [[qcode(k) for k in combo.split("-")] for combo in combos])
                if recording:
                    time.sleep(0.15)
                    record_action(vm, capture_image(vm), caption=f"key {' '.join(combos)}")
                log.append(f"{idx + 1}. key {' '.join(combos)}")
            elif action == "scroll":
                x, y, amount = float(step["x"]), float(step["y"]), int(step["amount"])
                scroll(vm, x, y, amount)
                if recording:
                    time.sleep(0.15)
                    record_action(vm, capture_image(vm), caption=f"scroll {amount}", cursor=(x, y))
                log.append(f"{idx + 1}. scrolled {amount} at {int(x)},{int(y)}")
            elif action == "drag":
                drag(vm, float(step["x1"]), float(step["y1"]), float(step["x2"]), float(step["y2"]))
                if recording:
                    time.sleep(0.15)
                    record_action(vm, capture_image(vm), caption="drag", cursor=(float(step["x2"]), float(step["y2"])))
                log.append(f"{idx + 1}. dragged")
            elif action == "sleep":
                secs = float(step.get("seconds", 1.0))
                time.sleep(secs)
                log.append(f"{idx + 1}. slept {secs:g}s")
            elif action == "wait_for":
                target = step.get("text") or step.get("texts")
                if not target:
                    raise ValueError("wait_for requires `text` or `texts`")
                el = wait_for_element(
                    vm,
                    target,
                    role=step.get("role"),
                    window=step.get("window"),
                    timeout=float(step.get("timeout", 30)),
                )
                if not el:
                    raise TimeoutError(f"{target!r} did not appear within {step.get('timeout', 30)}s")
                log.append(f"{idx + 1}. found #{el['id']} {el['role']} {el['name']!r} at {el['x']},{el['y']}")
            elif action == "wait_change":
                mode = str(step.get("mode", "change"))
                ok, _ = wait_screen_change(
                    vm,
                    mode=mode,
                    timeout=float(step.get("timeout", 20)),
                    stable_for=float(step.get("stable_for", 1.5)),
                )
                if not ok:
                    raise TimeoutError(f"screen did not reach {mode!r} within {step.get('timeout', 20)}s")
                log.append(f"{idx + 1}. screen {mode}")
            else:
                raise ValueError(f"unknown batch action: {action!r}")
        except Exception as exc:
            raise RuntimeError(f"batch stopped at step {idx + 1} ({action}): {exc}\ncompleted:\n" + "\n".join(log)) from exc
        if idx + 1 < len(steps) and delay > 0 and action != "sleep":
            time.sleep(delay)
    return log
