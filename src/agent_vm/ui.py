"""Cross-platform accessibility discovery, snapshots, window targeting, and semantic actions."""

from __future__ import annotations

import base64
import json
import shlex
import time
import zlib
from dataclasses import dataclass, field
from typing import Any, Self

from .core import Vm, desktop_exec, die, guest_exec, guest_file_exists, read_guest, write_guest
from .remote import guest_events

INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {
        "button",
        "push button",
        "toggle button",
        "radio button",
        "check box",
        "checkbox",
        "splitbutton",
        "split button",
        "edit",
        "entry",
        "password text",
        "combo box",
        "combobox",
        "spin button",
        "spinner",
        "slider",
        "menu item",
        "menuitem",
        "menu",
        "tab",
        "tab item",
        "page tab",
        "link",
        "hyperlink",
        "list item",
        "listitem",
        "tree item",
        "treeitem",
        "data item",
        "dataitem",
        "window",
        "frame",
        "dialog",
        "alert",
        "heading",
        "status bar",
        "statusbar",
        "document",
    }
)

WINDOWS_UI_HELPER = r"""$mutex = New-Object Threading.Mutex $false, "Global\$(Split-Path -Leaf $dir)"
try { $alone = $mutex.WaitOne(5000) } catch [Threading.AbandonedMutexException] { $alone = $true }
if (-not $alone) { exit }
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes, System.Drawing, System.Windows.Forms
Add-Type -TypeDefinition @"
using System;
using System.Runtime.InteropServices;
public static class Win32Focus {
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);
    [DllImport("user32.dll")] public static extern bool IsIconic(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern bool IsHungAppWindow(IntPtr hWnd);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern int GetSystemMetrics(int index);
    public static long GetForeground() { return GetForegroundWindow().ToInt64(); }
    [DllImport("user32.dll")] static extern void mouse_event(uint flags, int x, int y, int data, UIntPtr extra);
    [DllImport("user32.dll")] static extern void keybd_event(byte key, byte scan, uint flags, UIntPtr extra);
    [DllImport("user32.dll")] static extern uint MapVirtualKey(uint code, uint type);
    [DllImport("user32.dll")] static extern uint MapVirtualKeyEx(uint code, uint type, IntPtr layout);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr hWnd, IntPtr process);
    [DllImport("user32.dll")] static extern IntPtr GetKeyboardLayout(uint thread);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)] static extern short VkKeyScanEx(char letter, IntPtr layout);
    [DllImport("user32.dll")] static extern uint SendInput(uint count, Typed[] inputs, int size);
    [StructLayout(LayoutKind.Explicit, Size = 40)]
    struct Typed { [FieldOffset(0)] public uint type; [FieldOffset(10)] public ushort letter; [FieldOffset(12)] public uint flags; }
    public static void Move(int x, int y) { mouse_event(0x8001, x * 2 + 1, y * 2 + 1, 0, UIntPtr.Zero); }
    public static void Button(string name, bool down) {
        if (name.StartsWith("wheel")) { if (down) mouse_event(0x0800, 0, 0, name == "wheel-up" ? 120 : -120, UIntPtr.Zero); return; }
        uint flag = name == "right" ? 0x08u : name == "middle" ? 0x20u : 0x02u;
        mouse_event(down ? flag : flag << 1, 0, 0, 0, UIntPtr.Zero);
    }
    public static void Key(int key, bool down) {
        bool extended = (key >= 0x21 && key <= 0x28) || key == 0x2D || key == 0x2E || (key >= 0x5B && key <= 0x5D)
            || key == 0x6F || key == 0x90 || key == 0xA3 || key == 0xA5;
        keybd_event((byte)key, (byte)MapVirtualKey((uint)key, 0), (extended ? 1u : 0u) | (down ? 0u : 2u), UIntPtr.Zero);
    }
    public static void Letter(char letter) {
        IntPtr layout = GetKeyboardLayout(GetWindowThreadProcessId(GetForegroundWindow(), IntPtr.Zero));
        int found = VkKeyScanEx(letter, layout);
        int key = found & 0xFF;
        if (found < 0 || found > 0x7FF || MapVirtualKeyEx((uint)key, 2, layout) > 0xFFFF) {
            SendInput(2, new[] { new Typed { type = 1, letter = letter, flags = 4 }, new Typed { type = 1, letter = letter, flags = 6 } }, 40);
            return;
        }
        for (int bit = 0; bit < 3; bit++) if ((found & (0x100 << bit)) != 0) Key(0x10 + bit, true);
        Key(key, true);
        System.Threading.Thread.Sleep(15);
        Key(key, false);
        for (int bit = 0; bit < 3; bit++) if ((found & (0x100 << bit)) != 0) Key(0x10 + bit, false);
    }
    static System.Threading.Timer limit = new System.Threading.Timer(delegate { System.Diagnostics.Process.GetCurrentProcess().Kill(); });
    public static void Limit(int milliseconds) { limit.Change(milliseconds, -1); }
    public static void Focus(long hwndVal) {
        IntPtr h = new IntPtr(hwndVal);
        if (h == IntPtr.Zero) return;
        if (IsIconic(h)) ShowWindow(h, 9);
        SetForegroundWindow(h);
    }
}
"@

$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$script:nodes = @{}
$script:nextId = 0
$script:tree = ""
$script:held = @{}

function Get-NodeActions($node, $role) {
    $actions = New-Object System.Collections.ArrayList
    $editable = $false
    $val = ""
    try {
        if ($node.GetCurrentPropertyValue([System.Windows.Automation.AutomationElement]::IsInvokePatternAvailableProperty)) {
            [void]$actions.Add("invoke")
        }
        if ($node.GetCurrentPropertyValue([System.Windows.Automation.AutomationElement]::IsTogglePatternAvailableProperty)) {
            [void]$actions.Add("toggle")
        }
        if ($node.GetCurrentPropertyValue([System.Windows.Automation.AutomationElement]::IsSelectionItemPatternAvailableProperty)) {
            [void]$actions.Add("select")
        }
        if ($node.GetCurrentPropertyValue([System.Windows.Automation.AutomationElement]::IsExpandCollapsePatternAvailableProperty)) {
            [void]$actions.Add("expand")
        }
        if ($node.GetCurrentPropertyValue([System.Windows.Automation.AutomationElement]::IsValuePatternAvailableProperty)) {
            $vp = $null
            try { $vp = $node.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern) } catch {}
            if ($vp -ne $null) {
                $ro = $false
                try { $ro = [bool]$vp.Current.IsReadOnly } catch {}
                if (-not $ro) {
                    $editable = $true
                    [void]$actions.Add("set_value")
                }
                if (-not $node.Current.IsPassword) {
                    try {
                        $rawVal = [string]$vp.Current.Value
                        if ($rawVal.Length -gt 200) { $rawVal = $rawVal.Substring(0, 200) }
                        $val = ($rawVal -replace '\s+', ' ').Trim()
                    } catch {}
                }
            }
        }
    } catch {}
    return @{ actions = @($actions); editable = $editable; value = $val }
}

function Walk-Node($node, $depth, $winName, $out) {
    if ($depth -gt 55 -or $out.Count -ge 1200) { return }
    $child = $null
    try { $child = $walker.GetFirstChild($node) } catch { return }
    while ($child -ne $null -and $out.Count -lt 1200) {
        try {
            $c = $child.Current
            $r = $c.BoundingRectangle
            if (-not $c.IsOffscreen -and -not $r.IsEmpty -and $r.Width -gt 0 -and $r.Height -gt 0) {
                $cx = [int]($r.X + $r.Width / 2)
                $cy = [int]($r.Y + $r.Height / 2)
                if ($cx -ge 0 -and $cx -lt 16384 -and $cy -ge 0 -and $cy -lt 16384) {
                    $role = $c.ControlType.ProgrammaticName.Replace('ControlType.', '').ToLower()
                    $name = ""
                    if ($c.Name) { $name = ($c.Name -replace '\s+', ' ').Trim() }
                    $meta = Get-NodeActions $child $role
                    if ($name -or $meta.editable -or $meta.actions.Count -gt 0) {
                        $script:nextId++
                        $id = $script:nextId
                        $script:nodes[$id] = $child
                        [void]$out.Add([ordered]@{
                            id = $id
                            x = $cx
                            y = $cy
                            w = [int]$r.Width
                            h = [int]$r.Height
                            role = $role
                            name = $name
                            window = $winName
                            value = $meta.value
                            actions = @($meta.actions)
                            editable = [bool]$meta.editable
                        })
                    }
                }
            }
        } catch {}
        Walk-Node $child ($depth + 1) $winName $out
        try { $child = $walker.GetNextSibling($child) } catch { break }
    }
}

function Get-Windows {
    $win = $walker.GetFirstChild([System.Windows.Automation.AutomationElement]::RootElement)
    while ($win -ne $null) {
        try {
            $hwnd = $win.GetCurrentPropertyValue([System.Windows.Automation.AutomationElement]::NativeWindowHandleProperty)
            if (-not [Win32Focus]::IsHungAppWindow([IntPtr]$hwnd)) { $win }
        } catch {}
        try { $win = $walker.GetNextSibling($win) } catch { return }
    }
}

function Handle-Tree($req) {
    $script:nodes = @{}
    $script:nextId = 0
    $script:tree = [guid]::NewGuid().ToString()
    $filter = ""
    if ($req.window) { $filter = ([string]$req.window).ToLower() }
    $fg = [Win32Focus]::GetForeground()
    $windows = New-Object System.Collections.ArrayList
    $matchedPids = @{}
    $topNodes = New-Object System.Collections.ArrayList

    foreach ($win in Get-Windows) {
        try {
            $c = $win.Current
            $r = $c.BoundingRectangle
            if (-not $c.IsOffscreen -and -not $r.IsEmpty -and $r.Width -gt 10 -and $r.Height -gt 10) {
                $wname = if ($c.Name) { ($c.Name -replace '\s+', ' ').Trim() } else { "" }
                $hwnd = [int64]$c.NativeWindowHandle
                $pidVal = [int]$c.ProcessId
                $focused = ($hwnd -ne 0 -and $hwnd -eq $fg)
                if ($wname) {
                    [void]$windows.Add([ordered]@{
                        name = $wname
                        x = [int]$r.X
                        y = [int]$r.Y
                        w = [int]$r.Width
                        h = [int]$r.Height
                        focused = $focused
                        pid = $pidVal
                    })
                }
                [void]$topNodes.Add(@{ node = $win; name = $wname; procId = $pidVal })
                if ($filter -and $wname.ToLower().Contains($filter)) {
                    $matchedPids[$pidVal] = $true
                }
            }
        } catch {}
    }

    $elements = New-Object System.Collections.ArrayList
    foreach ($entry in $topNodes) {
        $wname = $entry.name
        if ($filter) {
            $match = $wname.ToLower().Contains($filter) -or $matchedPids.ContainsKey($entry.procId)
            if (-not $match) { continue }
        }
        Walk-Node $entry.node 0 $wname $elements
    }
    $screen = @([Win32Focus]::GetSystemMetrics(0), [Win32Focus]::GetSystemMetrics(1))
    return @{ ok = $true; tree = $script:tree; screen = $screen; windows = @($windows); elements = @($elements) }
}

function Handle-Invoke($req) {
    $id = [int]$req.id
    if ($req.tree -ne $script:tree -or -not $script:nodes.ContainsKey($id)) {
        return @{ ok = $false; error = "element #$id not found in current snapshot; call vm_ui again" }
    }
    $el = $script:nodes[$id]
    $wanted = if ($req.action) { ([string]$req.action).ToLower() } else { "" }
    $order = if ($wanted) { @($wanted) } else { @("invoke", "toggle", "select", "expand", "focus") }
    foreach ($act in $order) {
        try {
            if ($act -eq "invoke" -or $act -eq "click" -or $act -eq "press") {
                if ($el.GetCurrentPropertyValue([System.Windows.Automation.AutomationElement]::IsInvokePatternAvailableProperty)) {
                    $p = $el.GetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern)
                    $p.Invoke()
                    return @{ ok = $true; action = "invoke" }
                }
            } elseif ($act -eq "toggle") {
                if ($el.GetCurrentPropertyValue([System.Windows.Automation.AutomationElement]::IsTogglePatternAvailableProperty)) {
                    $p = $el.GetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern)
                    $p.Toggle()
                    return @{ ok = $true; action = "toggle" }
                }
            } elseif ($act -eq "select") {
                if ($el.GetCurrentPropertyValue([System.Windows.Automation.AutomationElement]::IsSelectionItemPatternAvailableProperty)) {
                    $p = $el.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern)
                    $p.Select()
                    return @{ ok = $true; action = "select" }
                }
            } elseif ($act -eq "expand" -or $act -eq "collapse") {
                if ($el.GetCurrentPropertyValue([System.Windows.Automation.AutomationElement]::IsExpandCollapsePatternAvailableProperty)) {
                    $p = $el.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern)
                    if ($act -eq "collapse") { $p.Collapse() } else { $p.Expand() }
                    return @{ ok = $true; action = $act }
                }
            } elseif ($act -eq "focus") {
                $el.SetFocus()
                return @{ ok = $true; action = "focus" }
            }
        } catch {
            return @{ ok = $false; error = $_.Exception.Message }
        }
    }
    return @{ ok = $false; error = "element #$id does not support semantic action '$($wanted)'" }
}

function Handle-SetValue($req) {
    $id = [int]$req.id
    if ($req.tree -ne $script:tree -or -not $script:nodes.ContainsKey($id)) {
        return @{ ok = $false; error = "element #$id not found in current snapshot; call vm_ui again" }
    }
    $el = $script:nodes[$id]
    $val = [string]$req.value
    try {
        if (-not $el.GetCurrentPropertyValue([System.Windows.Automation.AutomationElement]::IsValuePatternAvailableProperty)) {
            return @{ ok = $false; error = "element #$id does not support ValuePattern" }
        }
        $vp = $el.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern)
        if ($vp.Current.IsReadOnly) {
            return @{ ok = $false; error = "element #$id is read-only" }
        }
        try { $el.SetFocus() } catch {}
        $vp.SetValue($val)
        Start-Sleep -Milliseconds 40
        $isPwd = [bool]$el.Current.IsPassword
        if ($isPwd) {
            return @{ ok = $true; verified = $false; password = $true; value = "" }
        }
        $actual = [string]$vp.Current.Value
        return @{ ok = $true; verified = ($actual -eq $val); password = $false; value = $actual }
    } catch {
        return @{ ok = $false; error = $_.Exception.Message }
    }
}

function Handle-FocusWindow($req) {
    $needle = ([string]$req.window).ToLower()
    foreach ($win in Get-Windows) {
        try {
            $c = $win.Current
            $wname = if ($c.Name) { ($c.Name -replace '\s+', ' ').Trim() } else { "" }
            if ($wname -and $wname.ToLower().Contains($needle)) {
                if ($win.GetCurrentPropertyValue([System.Windows.Automation.AutomationElement]::IsWindowPatternAvailableProperty)) {
                    try {
                        $wp = $win.GetCurrentPattern([System.Windows.Automation.WindowPattern]::Pattern)
                        if ($wp.Current.WindowVisualState -eq [System.Windows.Automation.WindowVisualState]::Minimized) {
                            $wp.SetWindowVisualState([System.Windows.Automation.WindowVisualState]::Normal)
                        }
                    } catch {}
                }
                [Win32Focus]::Focus([int64]$c.NativeWindowHandle)
                try { $win.SetFocus() } catch {}
                Start-Sleep -Milliseconds 120
                $r = $win.Current.BoundingRectangle
                return @{
                    ok = $true
                    window = [ordered]@{
                        name = $wname
                        x = [int]$r.X
                        y = [int]$r.Y
                        w = [int]$r.Width
                        h = [int]$r.Height
                        focused = $true
                        pid = [int]$c.ProcessId
                    }
                }
            }
        } catch {}
    }
    return @{ ok = $false; error = "no window matching '$($req.window)'" }
}

function Handle-Input($req) {
    foreach ($event in $req.events) {
        if ($null -ne $event.key) { [Win32Focus]::Key($event.key, $event.down) }
        elseif ($event.letter) { [Win32Focus]::Letter($event.letter) }
        elseif ($event.button) { [Win32Focus]::Button($event.button, $event.down) }
        else { [Win32Focus]::Move($event.x, $event.y) }
        $name = "$($event.key)$($event.button)"
        if ($event.down) { $script:held[$name] = $event } else { $script:held.Remove($name) }
        Start-Sleep -Milliseconds 15
    }
    return @{ ok = $true }
}

function Handle-Paste($req) {
    $data = New-Object System.Windows.Forms.DataObject
    $data.SetText([string]$req.text, "UnicodeText")
    $data.SetData("ExcludeClipboardContentFromMonitorProcessing", $true)
    [System.Windows.Forms.Clipboard]::SetDataObject($data, $true, 10, 50)
    $ctrlV = @{ key = 0x11; down = $true }, @{ key = 0x56; down = $true }, @{ key = 0x56; down = $false }, @{ key = 0x11; down = $false }
    return Handle-Input @{ events = $ctrlV }
}

function Handle-Screenshot($req) {
    $path = "$dir\screen-$([guid]::NewGuid().ToString('N')).$(if ($req.jpeg) { 'jpg' } else { 'png' })"
    $area = [System.Windows.Forms.Screen]::PrimaryScreen.Bounds
    $bitmap = New-Object System.Drawing.Bitmap $area.Width, $area.Height
    $graphics = [System.Drawing.Graphics]::FromImage($bitmap)
    try {
        $graphics.CopyFromScreen($area.Location, [System.Drawing.Point]::Empty, $area.Size)
        $format = if ($req.jpeg) { [System.Drawing.Imaging.ImageFormat]::Jpeg } else { [System.Drawing.Imaging.ImageFormat]::Png }
        $bitmap.Save($path, $format)
    } finally {
        $graphics.Dispose()
        $bitmap.Dispose()
    }
    return @{ ok = $true; path = $path }
}

New-Item -ItemType Directory -Force $dir | Out-Null
$me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
icacls $dir /inheritance:r /grant "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" "*${me}:(OI)(CI)F" | Out-Null
[IO.File]::WriteAllText("$dir\ready", "")
$used = Get-Date
while (((Get-Date) - $used).TotalMinutes -lt 10) {
    $request = Get-ChildItem "$dir\req-*" -ErrorAction SilentlyContinue |
        Where-Object LastWriteTime -gt (Get-Date).AddMinutes(-1) | Select-Object -First 1
    if ($request) {
        $id = $request.Name.Substring(4)
        try { $claimed = [IO.File]::Open($request.FullName, 'Open', 'Read', 'Delete') } catch { Start-Sleep -Milliseconds 25; continue }
        Remove-Item $request.FullName
        $rawReq = (New-Object IO.StreamReader $claimed).ReadToEnd()
        $claimed.Dispose()
        Get-ChildItem "$dir\*-*" | Where-Object LastWriteTime -lt (Get-Date).AddMinutes(-1) | Remove-Item -ErrorAction SilentlyContinue
        try {
            $reqObj = if ($rawReq.Trim().StartsWith("{")) { $rawReq | ConvertFrom-Json } else { @{ op = "tree" } }
            $op = [string]$reqObj.op
            if ($op -notin "screenshot", "input", "paste") { [Win32Focus]::Limit(30000) }
            if ($op -eq "invoke") {
                $res = Handle-Invoke $reqObj
            } elseif ($op -eq "set_value") {
                $res = Handle-SetValue $reqObj
            } elseif ($op -eq "focus_window") {
                $res = Handle-FocusWindow $reqObj
            } elseif ($op -eq "screenshot") {
                $res = Handle-Screenshot $reqObj
            } elseif ($op -eq "input") {
                $res = Handle-Input $reqObj
            } elseif ($op -eq "paste") {
                $res = Handle-Paste $reqObj
            } else {
                $res = Handle-Tree $reqObj
            }
        } catch {
            $res = @{ ok = $false; error = "$($_.Exception.Message) (line $($_.InvocationInfo.ScriptLineNumber))" }
        }
        [Win32Focus]::Limit(-1)
        $json = $res | ConvertTo-Json -Depth 6 -Compress
        [IO.File]::WriteAllText("$dir\tmp-$id", $json, [Text.UTF8Encoding]::new($false))
        Move-Item -Force "$dir\tmp-$id" "$dir\resp-$id"
        $used = Get-Date
    } elseif ($script:held.Count -and ((Get-Date) - $used).TotalSeconds -gt 15) {
        $up = $script:held.Values | ForEach-Object { @{ key = $_.key; button = $_.button; down = $false } }
        [void](Handle-Input @{ events = @($up) })
    }
    Start-Sleep -Milliseconds 25
}
Get-ChildItem $dir | Where-Object Name -notlike "req-*" | Remove-Item
"""

LINUX_UI_HELPER = r'''
import glob
import json
import os
import subprocess
import time
import pyatspi

DIR = "/tmp/vm-ui-linux-v2"
os.makedirs(DIR, exist_ok=True)
os.chmod(DIR, 0o777)
with open(f"{DIR}/ready", "w") as _f:
    _f.write("2")

NODES = {}
NEXT_ID = 0


def _node_meta(node, role):
    actions = []
    editable = False
    value = ""
    try:
        act = node.queryAction()
        for i in range(act.nActions):
            aname = (act.getName(i) or "").strip().lower()
            if aname and aname not in actions:
                actions.append(aname)
    except Exception:
        pass
    try:
        state = node.getState()
        if state.contains(pyatspi.STATE_EDITABLE):
            editable = True
            if "set_value" not in actions:
                actions.append("set_value")
    except Exception:
        pass
    if role != "password text":
        try:
            txt = node.queryText()
            n = txt.characterCount
            if editable and n > 0:
                value = " ".join(txt.getText(0, min(n, 200)).split())
        except Exception:
            pass
        if not value:
            try:
                val_iface = node.queryValue()
                value = str(val_iface.currentValue)
                if "set_value" not in actions:
                    actions.append("set_value")
            except Exception:
                pass
    return actions, editable, value


def _walk(node, depth, win_name, out):
    global NEXT_ID
    if depth > 55 or len(out) >= 1200:
        return
    for child in node:
        if child is None or len(out) >= 1200:
            continue
        try:
            state = child.getState()
            if state.contains(pyatspi.STATE_SHOWING):
                e = child.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
                if e.width > 0 and e.height > 0:
                    cx = e.x + e.width // 2
                    cy = e.y + e.height // 2
                    if 0 <= cx < 16384 and 0 <= cy < 16384:
                        role = (child.getRoleName() or "").strip().lower()
                        name = " ".join((child.name or "").split())
                        actions, editable, value = _node_meta(child, role)
                        if name or editable or actions:
                            NEXT_ID += 1
                            NODES[NEXT_ID] = child
                            out.append(
                                {
                                    "id": NEXT_ID,
                                    "x": cx,
                                    "y": cy,
                                    "w": e.width,
                                    "h": e.height,
                                    "role": role,
                                    "name": name,
                                    "window": win_name,
                                    "value": value,
                                    "actions": actions,
                                    "editable": editable,
                                }
                            )
        except Exception:
            pass
        _walk(child, depth + 1, win_name, out)


def handle_tree(req):
    global NODES, NEXT_ID
    NODES = {}
    NEXT_ID = 0
    filt = str(req.get("window") or "").strip().lower()
    windows = []
    elements = []
    desktop = pyatspi.Registry.getDesktop(0)
    for app in desktop:
        if app is None:
            continue
        app_name = " ".join((app.name or "").split())
        try:
            pid = app.get_process_id()
        except Exception:
            pid = 0
        app_windows = []
        app_matched = bool(filt and filt in app_name.lower())
        for win in app:
            if win is None:
                continue
            try:
                st = win.getState()
                if not st.contains(pyatspi.STATE_SHOWING):
                    continue
                e = win.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
                if e.width <= 10 or e.height <= 10:
                    continue
                wname = " ".join((win.name or app_name).split())
                focused = bool(st.contains(pyatspi.STATE_ACTIVE))
                info = {
                    "name": wname,
                    "app": app_name,
                    "x": e.x,
                    "y": e.y,
                    "w": e.width,
                    "h": e.height,
                    "focused": focused,
                    "pid": pid,
                }
                windows.append(info)
                app_windows.append((win, wname))
                if filt and filt in wname.lower():
                    app_matched = True
            except Exception:
                continue
        for win, wname in app_windows:
            if filt and not (filt in wname.lower() or app_matched):
                continue
            _walk(win, 0, wname, elements)
    return {"ok": True, "windows": windows, "elements": elements}


def handle_invoke(req):
    node = NODES.get(int(req.get("id", 0)))
    if node is None:
        return {"ok": False, "error": f"element #{req.get('id')} not found in current snapshot; call vm_ui again"}
    wanted = str(req.get("action") or "").strip().lower()
    try:
        act = node.queryAction()
        names = [(act.getName(i) or "").strip().lower() for i in range(act.nActions)]
    except Exception:
        names = []
    if not names:
        if wanted == "focus":
            try:
                node.queryComponent().grabFocus()
                return {"ok": True, "action": "focus"}
            except Exception as exc:
                return {"ok": False, "error": str(exc)}
        return {"ok": False, "error": f"element #{req.get('id')} exposes no AT-SPI actions"}
    chosen = None
    if wanted:
        for i, n in enumerate(names):
            if n == wanted:
                chosen = (i, n)
                break
        if chosen is None:
            return {"ok": False, "error": f"action {wanted!r} not in {names}"}
    else:
        for pref in ("click", "press", "activate", "toggle", "jump"):
            if pref in names:
                chosen = (names.index(pref), pref)
                break
        if chosen is None:
            chosen = (0, names[0])
    try:
        ok = bool(act.doAction(chosen[0]))
        return {"ok": ok, "action": chosen[1]}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _list_windows_only():
    windows = []
    desktop = pyatspi.Registry.getDesktop(0)
    for app in desktop:
        if app is None:
            continue
        app_name = " ".join((app.name or "").split())
        try:
            pid = app.get_process_id()
        except Exception:
            pid = 0
        for win in app:
            if win is None:
                continue
            try:
                st = win.getState()
                if not st.contains(pyatspi.STATE_SHOWING):
                    continue
                e = win.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
                if e.width <= 10 or e.height <= 10:
                    continue
                wname = " ".join((win.name or app_name).split())
                windows.append(
                    {
                        "name": wname,
                        "app": app_name,
                        "x": e.x,
                        "y": e.y,
                        "w": e.width,
                        "h": e.height,
                        "focused": bool(st.contains(pyatspi.STATE_ACTIVE)),
                        "pid": pid,
                    }
                )
            except Exception:
                continue
    return windows


def handle_set_value(req):
    node = NODES.get(int(req.get("id", 0)))
    if node is None:
        return {"ok": False, "error": f"element #{req.get('id')} not found in current snapshot; call vm_ui again"}
    val = str(req.get("value", ""))
    role = (node.getRoleName() or "").strip().lower()
    try:
        node.queryComponent().grabFocus()
    except Exception:
        pass
    ed_err = None
    try:
        et = node.queryEditableText()
        et.setTextContents(val)
        time.sleep(0.05)
        is_pwd = role == "password text"
        if is_pwd:
            return {"ok": True, "verified": False, "password": True, "value": ""}
        txt = node.queryText()
        actual = txt.getText(0, txt.characterCount)
        return {"ok": True, "verified": actual == val, "password": False, "value": actual}
    except Exception as exc:
        ed_err = exc
    try:
        qv = node.queryValue()
        target = float(val)
        qv.currentValue = target
        time.sleep(0.05)
        actual = qv.currentValue
        return {"ok": True, "verified": abs(actual - target) < 1e-6, "password": False, "value": str(actual)}
    except Exception as exc:
        return {"ok": False, "error": f"element #{req.get('id')} is not editable/settable ({ed_err or exc})"}


def handle_focus_window(req):
    needle = str(req.get("window") or "").strip().lower()
    for win in _list_windows_only():
        if needle in win["name"].lower() or needle in str(win.get("app", "")).lower():
            try:
                out = subprocess.run(
                    ["xdotool", "search", "--onlyvisible", "--name", win["name"]],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                wids = [line.strip() for line in out.stdout.splitlines() if line.strip()]
                if wids:
                    subprocess.run(["xdotool", "windowactivate", "--sync", wids[-1]], check=False, timeout=5)
            except Exception:
                pass
            time.sleep(0.12)
            for rw in _list_windows_only():
                if rw["name"] == win["name"]:
                    return {"ok": True, "window": rw}
            return {"ok": True, "window": win}
    return {"ok": False, "error": f"no window matching {req.get('window')!r}"}


while True:
    reqs = sorted(glob.glob(f"{DIR}/req-*"))
    if reqs:
        req_path = reqs[0]
        req_id = os.path.basename(req_path)[4:]
        try:
            with open(req_path, "r", encoding="utf-8") as f:
                raw = f.read().strip()
        except OSError:
            raw = ""
        try:
            os.remove(req_path)
        except OSError:
            pass
        for old in glob.glob(f"{DIR}/resp-*"):
            try:
                os.remove(old)
            except OSError:
                pass
        try:
            req_obj = json.loads(raw) if raw.startswith("{") else {"op": "tree"}
            op = req_obj.get("op", "tree")
            if op == "invoke":
                res = handle_invoke(req_obj)
            elif op == "set_value":
                res = handle_set_value(req_obj)
            elif op == "focus_window":
                res = handle_focus_window(req_obj)
            else:
                res = handle_tree(req_obj)
        except Exception as exc:
            res = {"ok": False, "error": str(exc)}
        tmp = f"{DIR}/tmp-{req_id}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(res, f, separators=(",", ":"))
        os.replace(tmp, f"{DIR}/resp-{req_id}")
    time.sleep(0.025)
'''

MACOS_UI_JXA = r"""
ObjC.import('ApplicationServices');
ObjC.import('CoreGraphics');
ObjC.import('Foundation');

function dumpWindows(filter) {
    var windows = [];
    var elements = [];
    var nextId = 0;
    var list = $.CGWindowListCopyWindowInfo(
        $.kCGWindowListOptionOnScreenOnly | $.kCGWindowListExcludeDesktopElements,
        $.kCGNullWindowID
    );
    var count = $.CFArrayGetCount(list);
    for (var i = 0; i < count; i++) {
        var dict = ObjC.castRefToObject($.CFArrayGetValueAtIndex(list, i));
        var layer = ObjC.unwrap(dict.objectForKey('kCGWindowLayer'));
        if (layer !== 0) continue;
        var owner = String(ObjC.unwrap(dict.objectForKey('kCGWindowOwnerName')) || '');
        var name = String(ObjC.unwrap(dict.objectForKey('kCGWindowName')) || '');
        var pid = Number(ObjC.unwrap(dict.objectForKey('kCGWindowOwnerPID')) || 0);
        var bounds = dict.objectForKey('kCGWindowBounds');
        if (!bounds) continue;
        var x = Math.round(Number(ObjC.unwrap(bounds.objectForKey('X')) || 0));
        var y = Math.round(Number(ObjC.unwrap(bounds.objectForKey('Y')) || 0));
        var w = Math.round(Number(ObjC.unwrap(bounds.objectForKey('Width')) || 0));
        var h = Math.round(Number(ObjC.unwrap(bounds.objectForKey('Height')) || 0));
        if (w <= 10 || h <= 10) continue;
        var label = (name ? (owner + ': ' + name) : owner).replace(/\s+/g, ' ').trim();
        if (!label) continue;
        var winInfo = {name: label, app: owner, x: x, y: y, w: w, h: h, focused: windows.length === 0, pid: pid};
        windows.push(winInfo);
        if (!filter || label.toLowerCase().indexOf(filter) !== -1 || owner.toLowerCase().indexOf(filter) !== -1) {
            nextId++;
            elements.push({
                id: nextId,
                x: Math.round(x + w / 2),
                y: Math.round(y + h / 2),
                w: w,
                h: h,
                role: 'window',
                name: label,
                window: label,
                value: '',
                actions: [],
                editable: false
            });
        }
    }
    return {ok: true, windows: windows, elements: elements};
}

function dumpAX(filter) {
    var base = dumpWindows('');
    var se = Application('System Events');
    var elements = [];
    var nextId = 0;
    var procs = se.applicationProcesses.whose({visible: true})();
    function walk(el, depth, winLabel) {
        if (depth > 12 || elements.length >= 400) return;
        try {
            var pos = el.position();
            var sz = el.size();
            var role = String(el.role() || '').replace(/^AX/, '').toLowerCase();
            var title = '';
            try { title = el.title() || ''; } catch (e) {}
            if (!title) { try { title = el.description() || ''; } catch (e) {} }
            if (!title) { try { title = el.name() || ''; } catch (e) {} }
            var val = '';
            try { var v = el.value(); if (typeof v === 'string') val = v.slice(0, 200); } catch (e) {}
            title = String(title || val).replace(/\s+/g, ' ').trim();
            var editable = (role === 'textfield' || role === 'textarea' || role === 'combobox' || role === 'searchfield');
            if (pos && sz && sz[0] > 0 && sz[1] > 0 && (title || editable)) {
                nextId++;
                elements.push({
                    id: nextId,
                    x: Math.round(pos[0] + sz[0] / 2),
                    y: Math.round(pos[1] + sz[1] / 2),
                    w: Math.round(sz[0]),
                    h: Math.round(sz[1]),
                    role: role,
                    name: title,
                    window: winLabel,
                    value: editable ? String(val) : '',
                    actions: editable ? ['set_value'] : [],
                    editable: editable
                });
            }
        } catch (e) {}
        try {
            var kids = el.uiElements();
            for (var k = 0; k < kids.length && elements.length < 400; k++) {
                walk(kids[k], depth + 1, winLabel);
            }
        } catch (e) {}
    }
    for (var i = 0; i < procs.length && elements.length < 400; i++) {
        try {
            var pname = String(procs[i].name() || '');
            var wins = procs[i].windows();
            for (var j = 0; j < wins.length && elements.length < 400; j++) {
                var wtitle = '';
                try { wtitle = String(wins[j].name() || ''); } catch (e) {}
                var wlabel = (wtitle ? (pname + ': ' + wtitle) : pname).replace(/\s+/g, ' ').trim();
                if (filter && wlabel.toLowerCase().indexOf(filter) === -1 && pname.toLowerCase().indexOf(filter) === -1) {
                    continue;
                }
                walk(wins[j], 0, wlabel);
            }
        } catch (e) {}
    }
    return {ok: true, windows: base.windows, elements: elements};
}

function run(argv) {
    var filter = (argv && argv.length > 0 ? String(argv[0]) : '').toLowerCase();
    if ($.AXIsProcessTrusted()) {
        try {
            var ax = dumpAX(filter);
            if (ax.elements.length > 0) return JSON.stringify(ax);
        } catch (e) {}
    }
    return JSON.stringify(dumpWindows(filter));
}
"""


@dataclass
class UiSnapshot:
    """Cached accessibility tree snapshot with stable element indices for a VM.

    @agent gemini-4-neon
    """

    snapshot_id: str
    vm_name: str
    created_at: float
    windows: list[dict[str, Any]] = field(default_factory=list)
    elements: list[dict[str, Any]] = field(default_factory=list)
    by_id: dict[int, dict[str, Any]] = field(default_factory=dict)


SIZES: dict[str, tuple[int, int]] = {}
UI_SNAPSHOTS: dict[str, UiSnapshot] = {}
_SNAPSHOT_SEQ: int = 0


def clear_snapshot(vm_name: str) -> None:
    """Drop the cached UI snapshot for `vm_name` (called on `vm_down`).

    @agent gemini-4-neon
    """
    UI_SNAPSHOTS.pop(vm_name, None)


def is_interactive_element(el: dict[str, Any]) -> bool:
    """Return True if an accessibility element is interactive or a meaningful landmark.

    @agent gemini-4-neon
    """
    if el.get("editable") or el.get("actions"):
        return True
    return str(el.get("role", "")).lower() in INTERACTIVE_ROLES


def _windows_rpc(vm: Vm, payload: dict[str, Any]) -> dict[str, Any]:
    """Send a JSON RPC request to the resident Windows UIA v2 helper, launching it lazily.

    The request is written once, however long the pickup takes: a repeated one would type or click twice. The helper leaves
    one alone after a minute, when nobody waits for that click any more. The folder is named after the helper's code, so
    a helper left running by another version is never asked, and a second one of the same version ends at once: whoever
    waits long starts one, and each knows only its own elements. It leaves out windows that do not respond, ends itself
    when one blocks it for 30 seconds, and lets go of every key when no request came for 15.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    folder = f"C:\\ProgramData\\vm-ui-{zlib.crc32(WINDOWS_UI_HELPER.encode()):08x}"
    request = f"{folder}\\req-{time.time_ns()}"
    raw_req = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    sent = False
    for patience in (2.0, 30.0):
        if not sent:
            try:
                write_guest(vm, request, raw_req)
                sent = True
            except RuntimeError:
                pass
        pickup_deadline = time.time() + patience
        while sent and time.time() < pickup_deadline:
            if read_guest(vm, request) is None:
                deadline = time.time() + 30.0
                while time.time() < deadline:
                    if (data := read_guest(vm, request.replace("req-", "resp-"))) is not None:
                        return dict(json.loads(data.decode("utf-8", "replace").lstrip("\ufeff")))
                    time.sleep(0.06)
                die("the Windows UI helper stopped answering")
            time.sleep(0.04)
        if patience == 2.0:
            desktop_exec(vm, f"$dir = '{folder}'\n{WINDOWS_UI_HELPER}", detach=True)
            ready_deadline = time.time() + 25.0
            while time.time() < ready_deadline:
                if guest_file_exists(vm, f"{folder}\\ready"):
                    break
                time.sleep(0.35)
    die("the Windows UI helper did not start")
    return {"ok": False, "error": "Windows UI helper failed to start"}


def capture_desktop(vm: Vm, jpeg: bool = False) -> bytes:
    """Capture the Windows desktop from inside the guest: PNG, or JPEG on request and when it travels over SSH.

    @agent claude-opus-5-6
    """
    res = _windows_rpc(vm, {"op": "screenshot", "jpeg": jpeg or bool(vm.ssh)})
    data = None
    for _ in range(20 if res.get("ok") else 0):
        if data := read_guest(vm, res["path"]):
            break
        time.sleep(0.1)
    if not data:
        die(f"capturing the desktop failed: {res.get('error', 'no image')}")
    return data


def paste_text(vm: Vm, text: str) -> None:
    """Paste any text into the focused Windows control. It stays in the clipboard, but out of the clipboard's history.

    Injecting it as characters is no choice: Windows' new Notepad shows a fast row of them as copies of the last one.

    @agent claude-opus-5-6
    """
    res = _windows_rpc(vm, {"op": "paste", "text": text.replace("\r\n", "\n").replace("\n", "\r\n")})
    if not res.get("ok"):
        die(f"pasting failed: {res.get('error', 'no answer')}")


class GuestInput:
    """QMP input stand-in that collects events and sends them through the guest helper in one request.

    @agent claude-opus-5-6
    """

    def __init__(self, vm: Vm):
        self.vm = vm
        self.events: list[dict[str, Any]] = []

    def __enter__(self) -> Self:
        return self

    def __exit__(self, kind: type[BaseException] | None, *_: object) -> None:
        if kind is None and self.events:
            _windows_rpc(self.vm, {"op": "input", "events": self.events})

    def call(self, _command: str, events: list[dict[str, Any]]) -> None:
        self.events += guest_events(events)


def _linux_rpc(vm: Vm, payload: dict[str, Any]) -> dict[str, Any]:
    """Send a JSON RPC request to the resident Linux AT-SPI v2 helper, launching it lazily.

    @agent gemini-4-neon
    """
    folder = "/tmp/vm-ui-linux-v2"
    raw_req = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    for attempt in range(2):
        request = f"{folder}/req-{time.time_ns()}"
        try:
            write_guest(vm, request, raw_req)
        except RuntimeError:
            pass
        else:
            pickup_deadline = time.time() + (1.5 if attempt == 0 else 10.0)
            picked_up = False
            while time.time() < pickup_deadline:
                if read_guest(vm, request) is None:
                    picked_up = True
                    break
                time.sleep(0.03)
            if picked_up:
                deadline = time.time() + 30.0
                while time.time() < deadline:
                    if (data := read_guest(vm, request.replace("req-", "resp-"))) is not None:
                        return dict(json.loads(data.decode("utf-8", "replace")))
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
                time.sleep(0.2)
    if payload.get("op", "tree") == "tree":
        result = desktop_exec(vm, "ci-ui", capture=True, timeout=60)
        assert isinstance(result, tuple)
        return {"ok": True, "windows": [], "elements": parse_ui_lines(result[1])}
    return {"ok": False, "error": "Linux AT-SPI helper did not start"}


def _macos_tree_rpc(vm: Vm, window: str | None = None) -> dict[str, Any]:
    """Query visible macOS windows and Accessibility controls as structured JSON.

    @agent gemini-4-neon
    """
    script_b64 = base64.b64encode(MACOS_UI_JXA.encode()).decode()
    arg = shlex.quote(window or "")
    cmd = f"echo {shlex.quote(script_b64)} | base64 -d | osascript -l JavaScript - {arg}"
    result = guest_exec(vm, cmd, capture=True, timeout=30)
    assert isinstance(result, tuple)
    text = result[1].strip()
    if text.startswith("{"):
        return dict(json.loads(text))
    return {"ok": True, "windows": [], "elements": parse_ui_lines(text)}


def _macos_focus_window(vm: Vm, window: str) -> dict[str, Any]:
    """Activate a visible macOS application window by title or owner name.

    @agent gemini-4-neon
    """
    data = _macos_tree_rpc(vm)
    needle = window.lower()
    for win in data.get("windows", []):
        if needle in str(win.get("name", "")).lower() or needle in str(win.get("app", "")).lower():
            app_name = str(win.get("app") or win.get("name", "").split(":", 1)[0]).strip()
            if app_name:
                safe = app_name.replace('"', '\\"')
                guest_exec(vm, f'osascript -e \'tell application "{safe}" to activate\'', capture=True, timeout=15)
                time.sleep(0.15)
            return {"ok": True, "window": win}
    return {"ok": False, "error": f"no window matching {window!r}"}


def parse_ui_lines(output: str) -> list[dict[str, Any]]:
    """Parse legacy tab-separated `x y role name` lines into normalized element dicts.

    @agent gemini-4-neon
    """
    elements: list[dict[str, Any]] = []
    seen: set[tuple[int, int, str, str]] = set()
    next_id = 0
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
                    next_id += 1
                    el: dict[str, Any] = {
                        "id": next_id,
                        "x": x,
                        "y": y,
                        "w": 0,
                        "h": 0,
                        "role": role,
                        "name": name,
                        "window": "",
                        "value": "",
                        "actions": [],
                        "editable": False,
                    }
                    el["interactive"] = is_interactive_element(el)
                    elements.append(el)
    return elements


def _normalize_elements(raw_elements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize, bounds-filter, and annotate raw helper elements while preserving helper IDs.

    @agent gemini-4-neon
    """
    out: list[dict[str, Any]] = []
    seen: set[tuple[int, int, str, str, str]] = set()
    fallback_id = 0
    for item in raw_elements:
        try:
            x = int(item.get("x", -1))
            y = int(item.get("y", -1))
        except (TypeError, ValueError):
            continue
        if not (0 <= x < 16384 and 0 <= y < 16384):
            continue
        role = str(item.get("role", "")).strip().lower()
        name = " ".join(str(item.get("name", "")).split())
        window = " ".join(str(item.get("window", "")).split())
        raw_actions = item.get("actions") or []
        if isinstance(raw_actions, str):
            raw_actions = [raw_actions]
        actions = [str(a).strip().lower() for a in raw_actions if str(a).strip()]
        editable = bool(item.get("editable", False))
        value = str(item.get("value", "") or "")
        if not (name or editable or actions):
            continue
        key = (x, y, role, name, window)
        if key in seen:
            continue
        seen.add(key)
        fallback_id += 1
        el_id = int(item.get("id") or fallback_id)
        el: dict[str, Any] = {
            "id": el_id,
            "x": x,
            "y": y,
            "w": int(item.get("w") or 0),
            "h": int(item.get("h") or 0),
            "role": role,
            "name": name,
            "window": window,
            "value": value,
            "actions": actions,
            "editable": editable,
        }
        el["interactive"] = is_interactive_element(el)
        out.append(el)
    return out


def snapshot_ui(vm: Vm, window: str | None = None) -> UiSnapshot:
    """Capture and cache a fresh accessibility snapshot (windows + indexed elements) for `vm`.

    Windows' helper numbers its elements anew for every snapshot, whoever takes it. Each one carries the name of its tree, so
    the helper can refuse an index that means something else by now. The size of the screen comes along, because it may have
    changed since the last picture.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    global _SNAPSHOT_SEQ
    if vm.os == "windows":
        data = _windows_rpc(vm, {"op": "tree", "window": window or ""})
    elif vm.os == "linux":
        data = _linux_rpc(vm, {"op": "tree", "window": window or ""})
    else:
        data = _macos_tree_rpc(vm, window=window)

    if not data.get("ok", True):
        raise RuntimeError(str(data.get("error") or "UI query failed"))
    if data.get("screen"):
        width, height = data["screen"]
        SIZES[vm.name] = (width, height)

    raw_elements = data.get("elements") or []
    if isinstance(raw_elements, dict):
        raw_elements = [raw_elements]
    raw_windows = data.get("windows") or []
    if isinstance(raw_windows, dict):
        raw_windows = [raw_windows]
    elements = [{**el, "tree": data.get("tree")} for el in _normalize_elements(list(raw_elements))]
    windows = [w for w in raw_windows if isinstance(w, dict) and w.get("w", 0) > 0 and w.get("h", 0) > 0]
    _SNAPSHOT_SEQ += 1
    snap = UiSnapshot(
        snapshot_id=f"s{_SNAPSHOT_SEQ}",
        vm_name=vm.name,
        created_at=time.time(),
        windows=windows,
        elements=elements,
        by_id={el["id"]: el for el in elements},
    )
    UI_SNAPSHOTS[vm.name] = snap
    return snap


def get_cached_element(vm: Vm, element_index: int, snapshot_id: str | None = None) -> dict[str, Any]:
    """Resolve `#element_index` from the latest cached snapshot, rejecting stale `snapshot_id` values.

    @agent gemini-4-neon
    """
    snap = UI_SNAPSHOTS.get(vm.name)
    if snap is None:
        raise ValueError(f"no cached UI snapshot for {vm.name!r}; call vm_ui first")
    if snapshot_id and snap.snapshot_id != snapshot_id:
        raise ValueError(
            f"stale snapshot_id {snapshot_id!r} (latest is {snap.snapshot_id!r}); call vm_ui again before acting by element_index"
        )
    el = snap.by_id.get(int(element_index))
    if el is None:
        raise ValueError(f"element #{element_index} is not in snapshot {snap.snapshot_id!r}; call vm_ui to inspect current controls")
    return el


def list_windows(vm: Vm) -> list[dict[str, Any]]:
    """List visible top-level windows with bounds and focus state.

    @agent gemini-4-neon
    """
    return snapshot_ui(vm).windows


def find_window_bounds(vm: Vm, window: str, focus: bool = False) -> dict[str, Any]:
    """Locate a visible window by case-insensitive substring (optionally focusing/raising it first).

    @agent gemini-4-neon
    """
    if focus:
        res = focus_window(vm, window)
        if res.get("ok") and isinstance(res.get("window"), dict):
            return dict(res["window"])
        raise ValueError(str(res.get("error") or f"no window matching {window!r}"))
    needle = window.lower()
    windows = list_windows(vm)
    for win in windows:
        if needle in str(win.get("name", "")).lower() or needle in str(win.get("app", "")).lower():
            return win
    available = ", ".join(w.get("name", "") for w in windows[:8]) or "none"
    raise ValueError(f"no window matching {window!r} (visible: {available})")


def focus_window(vm: Vm, window: str) -> dict[str, Any]:
    """Raise and focus a visible window matching `window` substring on Windows, Linux, or macOS.

    @agent gemini-4-neon
    """
    if vm.os == "windows":
        return _windows_rpc(vm, {"op": "focus_window", "window": window})
    if vm.os == "linux":
        return _linux_rpc(vm, {"op": "focus_window", "window": window})
    return _macos_focus_window(vm, window)


def perform_action(
    vm: Vm,
    element_index: int | None = None,
    snapshot_id: str | None = None,
    text: str | None = None,
    role: str | None = None,
    window: str | None = None,
    nth: int = 0,
    action: str | None = None,
) -> dict[str, Any]:
    """Invoke a semantic accessibility action (e.g. `invoke`, `toggle`, `select`, `click`) on a control.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    if element_index is not None:
        el = get_cached_element(vm, element_index, snapshot_id=snapshot_id)
    elif text:
        snap = snapshot_ui(vm, window=window)
        el = match_element(snap.elements, text, role=role, nth=nth)
        if el is None:
            raise ValueError(f"no element named {text!r} on screen; call vm_ui to list visible controls")
    else:
        raise ValueError("specify element_index or text")

    if vm.os == "windows":
        res = _windows_rpc(vm, {"op": "invoke", "id": el["id"], "tree": el["tree"], "action": action or ""})
    elif vm.os == "linux":
        res = _linux_rpc(vm, {"op": "invoke", "id": el["id"], "action": action or ""})
    else:
        res = {"ok": False, "error": "semantic perform_action is supported on Windows (UIA) and Linux (AT-SPI); use vm_click on macOS"}

    res["element"] = el
    return res


def set_element_value(
    vm: Vm,
    value: str,
    element_index: int | None = None,
    snapshot_id: str | None = None,
    text: str | None = None,
    role: str | None = None,
    window: str | None = None,
    nth: int = 0,
) -> dict[str, Any]:
    """Write arbitrary Unicode `value` directly to an editable control and verify readback.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    if element_index is not None:
        el = get_cached_element(vm, element_index, snapshot_id=snapshot_id)
    elif text:
        snap = snapshot_ui(vm, window=window)
        el = match_element(snap.elements, text, role=role, nth=nth)
        if el is None:
            raise ValueError(f"no element named {text!r} on screen; call vm_ui to list visible controls")
    else:
        raise ValueError("specify element_index or text")

    if vm.os == "windows":
        res = _windows_rpc(vm, {"op": "set_value", "id": el["id"], "tree": el["tree"], "value": value})
    elif vm.os == "linux":
        res = _linux_rpc(vm, {"op": "set_value", "id": el["id"], "value": value})
    else:
        res = {
            "ok": False,
            "error": "semantic set_value is supported on Windows (UIA) and Linux (AT-SPI); use vm_click + vm_type (or pbcopy + cmd-v) on macOS",
        }

    res["element"] = el
    return res


def format_snapshot(
    snap: UiSnapshot,
    text: str | None = None,
    role: str | None = None,
    window: str | None = None,
    interactive_only: bool = True,
    max_items: int = 200,
) -> str:
    """Format a UiSnapshot into a compact, token-efficient text tree with `#index` handles.

    @agent gemini-4-neon
    """
    items = snap.elements
    if interactive_only:
        items = [e for e in items if e.get("interactive")]
    if text:
        needle = text.lower()
        items = [e for e in items if needle in e["name"].lower() or needle in e.get("value", "").lower()]
    if role:
        rlow = role.lower()
        items = [e for e in items if e["role"] == rlow]

    scope = f", window={window!r}" if window else ""
    header = f"snapshot {snap.snapshot_id} | showing {min(len(items), max_items)}/{len(items)} (total {len(snap.elements)}, interactive_only={str(interactive_only).lower()}{scope})"
    lines = [header]
    if snap.windows and not text and not role:
        win_bits = []
        for w in snap.windows[:10]:
            star = "*" if w.get("focused") else ""
            win_bits.append(f"{star}{w['name']!r} ({w['x']},{w['y']} {w['w']}x{w['h']})")
        lines.append("windows: " + ", ".join(win_bits))

    for el in items[:max_items]:
        label = el["name"] or "(unnamed)"
        suffix = ""
        if el.get("value"):
            val = el["value"] if len(el["value"]) <= 48 else el["value"][:45] + "..."
            suffix += f" = {val!r}"
        if el.get("actions"):
            suffix += f" [{','.join(el['actions'])}]"
        lines.append(f"#{el['id']} {el['x']},{el['y']} {el['role']} {label}{suffix}")

    if len(items) > max_items:
        lines.append(f"... {len(items) - max_items} more elements (narrow with `window`, `text`, or `role`)")
    if len(lines) == 1 or (len(lines) == 2 and lines[1].startswith("windows:")):
        lines.append("no matching elements")
    return "\n".join(lines)


def ui_elements(vm: Vm, window: str | None = None, interactive_only: bool = False) -> list[dict[str, Any]]:
    """Return visible UI elements for `vm`, caching a fresh snapshot for `#index` targeting.

    @agent gemini-4-neon
    """
    snap = snapshot_ui(vm, window=window)
    if interactive_only:
        return [e for e in snap.elements if e.get("interactive")]
    return snap.elements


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
    window: str | None = None,
) -> dict[str, Any] | None:
    """Query the VM and locate the matching on-screen element.

    @agent gemini-4-neon
    """
    return match_element(ui_elements(vm, window=window), text, role=role, nth=nth)


def wait_for_element(
    vm: Vm,
    text: str | list[str],
    role: str | None = None,
    window: str | None = None,
    timeout: float = 60.0,
    poll: float = 1.0,
) -> dict[str, Any] | None:
    """Poll until any target element appears on screen or the timeout elapses.

    @agent gemini-4-neon
    """
    deadline = time.time() + timeout
    while True:
        element = find_element(vm, text, role=role, window=window)
        if element is not None:
            return element
        if time.time() >= deadline:
            return None
        time.sleep(poll)
