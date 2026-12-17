"""Cross-platform accessibility element discovery (Windows UIA, Linux AT-SPI, macOS AX/Windows)."""

from __future__ import annotations

import base64
import shlex
import time
from typing import Any

from .core import Vm, desktop_exec, die, guest_exec, guest_file_exists, read_guest, write_guest

WINDOWS_UI_HELPER = r"""Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
function Walk($node, $depth) {
    if ($depth -gt 60) { return }
    $child = $walker.GetFirstChild($node)
    while ($child -ne $null) {
        try {
            $c = $child.Current
            $r = $c.BoundingRectangle
            if (-not $c.IsOffscreen -and $c.Name -and -not $r.IsEmpty -and $r.Width -gt 0 -and $r.Height -gt 0) {
                "{0}`t{1}`t{2}`t{3}" -f [int]($r.X + $r.Width / 2), [int]($r.Y + $r.Height / 2), $c.ControlType.ProgrammaticName.Replace('ControlType.', '').ToLower(), ($c.Name -replace '\s+', ' ')
            }
        } catch {}
        Walk $child ($depth + 1)
        $child = $walker.GetNextSibling($child)
    }
}
$dir = 'C:\ProgramData\vm-ui'
New-Item -ItemType Directory -Force $dir | Out-Null
[IO.File]::WriteAllText("$dir\ready", "1")
while ($true) {
    $request = Get-ChildItem "$dir\req-*" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($request) {
        $id = $request.Name.Substring(4)
        Remove-Item $request.FullName
        Remove-Item "$dir\resp-*" -ErrorAction SilentlyContinue
        $out = (Walk ([System.Windows.Automation.AutomationElement]::RootElement) 0) -join "`n"
        [IO.File]::WriteAllText("$dir\tmp-$id", $out)
        Move-Item -Force "$dir\tmp-$id" "$dir\resp-$id"
    }
    Start-Sleep -Milliseconds 25
}
"""

LINUX_UI_HELPER = """\
import os, glob, time, pyatspi

DIR = "/tmp/vm-ui-linux"
os.makedirs(DIR, exist_ok=True)
os.chmod(DIR, 0o777)
with open(f"{DIR}/ready", "w") as _f:
    _f.write("1")

def walk(node, depth, out):
    if depth > 60:
        return
    for child in node:
        if child is None:
            continue
        try:
            if child.getState().contains(pyatspi.STATE_SHOWING) and child.name:
                e = child.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
                if e.width > 0 and e.height > 0:
                    name = " ".join(child.name.split())
                    out.append(f"{e.x + e.width // 2}\\t{e.y + e.height // 2}\\t{child.getRoleName()}\\t{name}")
        except Exception:
            pass
        walk(child, depth + 1, out)

while True:
    reqs = sorted(glob.glob(f"{DIR}/req-*"))
    if reqs:
        req = reqs[0]
        req_id = os.path.basename(req)[4:]
        try:
            os.remove(req)
        except OSError:
            pass
        for old in glob.glob(f"{DIR}/resp-*"):
            try:
                os.remove(old)
            except OSError:
                pass
        lines = []
        try:
            walk(pyatspi.Registry.getDesktop(0), 0, lines)
        except Exception:
            pass
        tmp = f"{DIR}/tmp-{req_id}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("\\n".join(lines))
        os.replace(tmp, f"{DIR}/resp-{req_id}")
    time.sleep(0.025)
"""

MACOS_UI_JXA = r"""
ObjC.import('ApplicationServices');
ObjC.import('CoreGraphics');
ObjC.import('Foundation');

function dumpWindows() {
    var out = [];
    var list = $.CGWindowListCopyWindowInfo(
        $.kCGWindowListOptionOnScreenOnly | $.kCGWindowListExcludeDesktopElements,
        $.kCGNullWindowID
    );
    var count = $.CFArrayGetCount(list);
    for (var i = 0; i < count; i++) {
        var dict = ObjC.castRefToObject($.CFArrayGetValueAtIndex(list, i));
        var layer = ObjC.unwrap(dict.objectForKey('kCGWindowLayer'));
        if (layer !== 0) continue;
        var owner = ObjC.unwrap(dict.objectForKey('kCGWindowOwnerName')) || '';
        var name = ObjC.unwrap(dict.objectForKey('kCGWindowName')) || '';
        var bounds = dict.objectForKey('kCGWindowBounds');
        if (!bounds) continue;
        var x = Number(ObjC.unwrap(bounds.objectForKey('X')) || 0);
        var y = Number(ObjC.unwrap(bounds.objectForKey('Y')) || 0);
        var w = Number(ObjC.unwrap(bounds.objectForKey('Width')) || 0);
        var h = Number(ObjC.unwrap(bounds.objectForKey('Height')) || 0);
        if (w <= 10 || h <= 10) continue;
        var label = (name ? (owner + ': ' + name) : owner).replace(/\s+/g, ' ').trim();
        if (label) {
            out.push(Math.round(x + w / 2) + '\t' + Math.round(y + h / 2) + '\twindow\t' + label);
        }
    }
    return out;
}

function dumpAX() {
    var se = Application('System Events');
    var out = [];
    var procs = se.applicationProcesses.whose({visible: true})();
    function walk(el, depth) {
        if (depth > 12) return;
        try {
            var pos = el.position();
            var sz = el.size();
            var role = String(el.role() || '').replace(/^AX/, '').toLowerCase();
            var title = '';
            try { title = el.title() || ''; } catch (e) {}
            if (!title) { try { title = el.description() || ''; } catch (e) {} }
            if (!title) { try { var v = el.value(); if (typeof v === 'string') title = v; } catch (e) {} }
            if (!title) { try { title = el.name() || ''; } catch (e) {} }
            title = String(title).replace(/\s+/g, ' ').trim();
            if (pos && sz && sz[0] > 0 && sz[1] > 0 && title) {
                out.push(Math.round(pos[0] + sz[0] / 2) + '\t' + Math.round(pos[1] + sz[1] / 2) + '\t' + role + '\t' + title);
            }
        } catch (e) {}
        try {
            var kids = el.uiElements();
            for (var k = 0; k < kids.length && out.length < 400; k++) {
                walk(kids[k], depth + 1);
            }
        } catch (e) {}
    }
    for (var i = 0; i < procs.length && out.length < 400; i++) {
        try {
            var wins = procs[i].windows();
            for (var j = 0; j < wins.length && out.length < 400; j++) {
                walk(wins[j], 0);
            }
        } catch (e) {}
    }
    return out;
}

function run() {
    if ($.AXIsProcessTrusted()) {
        try {
            var ax = dumpAX();
            if (ax.length > 0) return ax.join('\n');
        } catch (e) {}
    }
    return dumpWindows().join('\n');
}
"""


def _windows_ui(vm: Vm) -> str:
    """Query the resident Windows UI Automation helper, starting it lazily on first use.

    @agent gemini-4-neon
    """
    folder = "C:\\ProgramData\\vm-ui"
    for attempt in range(2):
        request = f"{folder}\\req-{time.time_ns()}"
        try:
            write_guest(vm, request, b"x")
        except RuntimeError:
            pass
        else:
            # Wait for the resident helper to pick up and answer the request
            pickup_deadline = time.time() + (2.0 if attempt == 0 else 15.0)
            picked_up = False
            while time.time() < pickup_deadline:
                if read_guest(vm, request) is None:
                    picked_up = True
                    break
                time.sleep(0.05)
            if picked_up:
                deadline = time.time() + 30
                while time.time() < deadline:
                    if (data := read_guest(vm, request.replace("req-", "resp-"))) is not None:
                        return data.decode("utf-8", "replace")
                    time.sleep(0.08)
                if attempt == 1:
                    die("the Windows UI helper stopped answering")
        if attempt == 0:
            desktop_exec(vm, WINDOWS_UI_HELPER, detach=True)
            ready_deadline = time.time() + 25.0
            while time.time() < ready_deadline:
                if guest_file_exists(vm, f"{folder}\\ready"):
                    break
                time.sleep(0.4)
    die("the Windows UI helper did not start")
    return ""


def _linux_ui(vm: Vm) -> str:
    """Query the resident Linux AT-SPI helper, falling back to one-shot `ci-ui`.

    @agent gemini-4-neon
    """
    folder = "/tmp/vm-ui-linux"
    for attempt in range(2):
        request = f"{folder}/req-{time.time_ns()}"
        try:
            write_guest(vm, request, b"x")
        except RuntimeError:
            pass
        else:
            time.sleep(0.05)
            if read_guest(vm, request) is None:
                deadline = time.time() + 30
                while time.time() < deadline:
                    if (data := read_guest(vm, request.replace("req-", "resp-"))) is not None:
                        return data.decode("utf-8", "replace")
                    time.sleep(0.04)
                break
        if attempt == 0:
            script_b64 = base64.b64encode(LINUX_UI_HELPER.encode()).decode()
            launch = (
                f"mkdir -p {folder} && chmod 777 {folder} && "
                f"echo {shlex.quote(script_b64)} | base64 -d > {folder}/daemon.py && "
                f"python3 {folder}/daemon.py"
            )
            desktop_exec(vm, launch, detach=True)
            ready_deadline = time.time() + 10.0
            while time.time() < ready_deadline:
                if guest_file_exists(vm, f"{folder}/ready"):
                    break
                time.sleep(0.25)
    result = desktop_exec(vm, "ci-ui", capture=True, timeout=60)
    assert isinstance(result, tuple)
    return result[1]


def _macos_ui(vm: Vm) -> str:
    """Query visible macOS accessibility controls (or window bounds if Accessibility is off).

    @agent gemini-4-neon
    """
    script_b64 = base64.b64encode(MACOS_UI_JXA.encode()).decode()
    cmd = f"echo {shlex.quote(script_b64)} | base64 -d | osascript -l JavaScript -"
    result = guest_exec(vm, cmd, capture=True, timeout=30)
    assert isinstance(result, tuple)
    return result[1]


def parse_ui_lines(output: str) -> list[dict[str, Any]]:
    """Parse tab-separated `x y role name` lines into filtered element dicts.

    @agent gemini-4-neon
    """
    elements: list[dict[str, Any]] = []
    seen: set[tuple[int, int, str, str]] = set()
    for line in output.splitlines():
        parts = line.split("\t", 3)
        if len(parts) == 4 and parts[0].lstrip("-").isdigit() and parts[1].lstrip("-").isdigit():
            x, y = int(parts[0]), int(parts[1])
            role = parts[2].strip().lower()
            name = parts[3].strip()
            if 0 <= x < 16384 and 0 <= y < 16384 and name:
                key = (x, y, role, name)
                if key not in seen:
                    seen.add(key)
                    elements.append({"x": x, "y": y, "role": role, "name": name})
    return elements


def ui_elements(vm: Vm) -> list[dict[str, Any]]:
    """Return all visible UI elements for the VM across Windows, Linux, and macOS.

    @agent gemini-4-neon
    """
    if vm.os == "windows":
        output = _windows_ui(vm)
    elif vm.os == "linux":
        output = _linux_ui(vm)
    else:
        output = _macos_ui(vm)
    return parse_ui_lines(output)


def split_targets(text: str | list[str]) -> list[str]:
    """Split a target string (supporting `a|b|c` OR matching) or list into query strings.

    @agent gemini-4-neon
    """
    if isinstance(text, list):
        return [t.strip() for t in text if t and t.strip()]
    if "|" in text:
        return [part.strip() for part in text.split("|") if part.strip()]
    return [text.strip()] if text.strip() else []


def match_element(
    elements: list[dict[str, Any]],
    text: str | list[str],
    role: str | None = None,
    nth: int = 0,
) -> dict[str, Any] | None:
    """Match an element from a pre-fetched list by exact or substring name (supports `a|b` OR targets).

    @agent gemini-4-neon
    """
    pool = [e for e in elements if not role or e["role"] == role.lower()]
    targets = split_targets(text)
    for target in targets:
        needle = target.lower()
        exact = [e for e in pool if e["name"].lower() == needle]
        loose = [e for e in pool if needle in e["name"].lower()]
        matches = exact or loose
        if len(matches) > nth:
            return matches[nth]
    return None


def find_element(
    vm: Vm,
    text: str | list[str],
    role: str | None = None,
    nth: int = 0,
) -> dict[str, Any] | None:
    """Query the VM and locate the matching on-screen element.

    @agent gemini-4-neon
    """
    return match_element(ui_elements(vm), text, role=role, nth=nth)


def wait_for_element(
    vm: Vm,
    text: str | list[str],
    role: str | None = None,
    timeout: float = 60.0,
    poll: float = 1.0,
) -> dict[str, Any] | None:
    """Poll until any target element appears on screen or the timeout elapses.

    @agent gemini-4-neon
    """
    deadline = time.time() + timeout
    while True:
        element = find_element(vm, text, role=role)
        if element is not None:
            return element
        if time.time() >= deadline:
            return None
        time.sleep(poll)
