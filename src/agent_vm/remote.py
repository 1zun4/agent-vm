"""Windows machines reached over SSH: the QEMU Guest Agent protocol and input without a local QEMU."""

from __future__ import annotations

import hashlib
import socket
import subprocess
import tempfile
from typing import Any

RELAY = r"""
$procs = @{}; $files = @{}; $script:next = 0
$utf8 = New-Object Text.UTF8Encoding $false
Add-Type -Namespace AgentVm -Name Kernel32 -MemberDefinition '[DllImport("kernel32.dll")] public static extern IntPtr GetStdHandle(int id);'
$handle = New-Object Microsoft.Win32.SafeHandles.SafeFileHandle ([AgentVm.Kernel32]::GetStdHandle(-10)), $false
$in = New-Object IO.StreamReader (New-Object IO.FileStream $handle, 'Read'), $utf8
$out = New-Object IO.StreamWriter ([Console]::OpenStandardOutput()), $utf8
$out.AutoFlush = $true
function Quote($s) { '"' + ($s -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"' }
function Reply($r) { $out.WriteLine(($r | ConvertTo-Json -Compress -Depth 5)) }
function Invoke-Agent($name, $a) {
    switch ($name) {
        'guest-ping' { return @{} }
        'guest-exec' {
            $i = New-Object Diagnostics.ProcessStartInfo $a.path, (($a.arg | ForEach-Object { Quote $_ }) -join ' ')
            $i.UseShellExecute = $false; $i.CreateNoWindow = $true
            $i.RedirectStandardInput = $true; $i.RedirectStandardOutput = $true; $i.RedirectStandardError = $true
            $p = [Diagnostics.Process]::Start($i); $p.StandardInput.Close()
            $o = New-Object IO.MemoryStream; $e = New-Object IO.MemoryStream
            $procs[$p.Id] = @{ p = $p; o = $o; e = $e
                ot = $p.StandardOutput.BaseStream.CopyToAsync($o); et = $p.StandardError.BaseStream.CopyToAsync($e) }
            return @{ pid = $p.Id }
        }
        'guest-exec-status' {
            $j = $procs[[int]$a.pid]
            if (-not $j) { throw "no command $($a.pid): the connection to it was lost" }
            if (-not $j.p.HasExited) { return @{ exited = $false } }
            [void]$j.ot.Wait(2000); [void]$j.et.Wait(2000); $procs.Remove([int]$a.pid)
            return @{ exited = $true; exitcode = $j.p.ExitCode
                'out-data' = [Convert]::ToBase64String($j.o.ToArray()); 'err-data' = [Convert]::ToBase64String($j.e.ToArray()) }
        }
        'guest-file-open' {
            $f = if ($a.mode[0] -eq 'w') { [IO.File]::Create($a.path) } else { [IO.File]::Open($a.path, 'Open', 'Read', 'ReadWrite, Delete') }
            $script:next++; $files[$script:next] = $f
            return $script:next
        }
        'guest-file-read' {
            $b = New-Object byte[] $a.count; $n = $files[[int]$a.handle].Read($b, 0, $b.Length)
            return @{ count = $n; 'buf-b64' = [Convert]::ToBase64String($b, 0, $n); eof = ($n -lt $b.Length) }
        }
        'guest-file-write' {
            $b = [Convert]::FromBase64String($a.'buf-b64'); $files[[int]$a.handle].Write($b, 0, $b.Length)
            return @{ count = $b.Length }
        }
        'guest-file-close' { $files[[int]$a.handle].Dispose(); $files.Remove([int]$a.handle); return @{} }
    }
    throw "unsupported command $name"
}
Reply @{ return = @{} }
while ($null -ne ($line = $in.ReadLine())) {
    try { $r = $line | ConvertFrom-Json; Reply @{ return = (Invoke-Agent $r.execute $r.arguments) } }
    catch { Reply @{ error = @{ desc = $_.Exception.Message } } }
}
"""

RELAY_PATH = "agent-vm-relay.ps1"
SSH_OPTIONS = (
    *("-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=accept-new"),
    *("-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=15"),
    *("-o", "ControlMaster=auto", "-o", "ControlPersist=60"),
)

VIRTUAL_KEYS: dict[str, int] = {
    "backspace": 0x08, "tab": 0x09, "ret": 0x0D, "shift": 0x10, "ctrl": 0x11, "alt": 0x12, "pause": 0x13,
    "caps_lock": 0x14, "esc": 0x1B, "spc": 0x20, "pgup": 0x21, "pgdn": 0x22, "end": 0x23, "home": 0x24,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28, "print": 0x2C, "insert": 0x2D, "delete": 0x2E,
    "meta_l": 0x5B, "semicolon": 0xBA, "equal": 0xBB, "comma": 0xBC, "minus": 0xBD, "dot": 0xBE, "slash": 0xBF,
    "grave_accent": 0xC0, "bracket_left": 0xDB, "backslash": 0xDC, "bracket_right": 0xDD, "apostrophe": 0xDE,
    "meta_r": 0x5C, "menu": 0x5D, "num_lock": 0x90, "scroll_lock": 0x91, "shift_r": 0xA1, "ctrl_r": 0xA3, "alt_r": 0xA5,
    "kp_multiply": 0x6A, "kp_add": 0x6B, "kp_subtract": 0x6D, "kp_decimal": 0x6E, "kp_divide": 0x6F, "kp_enter": 0x0D,
    **{f"kp_{n}": 0x60 + n for n in range(10)},
    **{f"f{n}": 0x6F + n for n in range(1, 13)},
}


def connect(target: str) -> socket.socket:
    """Copy the relay to `target`, start it over SSH and return a socket that speaks JSON lines with it.

    It runs from a file in the login user's home, which other users cannot write to, because Defender blocks scripts
    passed on the command line. It reads the raw stdin handle because `[Console]`'s input stream stops delivering over
    Windows OpenSSH.

    All processes of a user share one connection, because Windows OpenSSH 10 takes no new ones any more when a session
    ends just while another starts (PowerShell/Win32-OpenSSH#2501). An empty command opens it, `scp` never does. It gets no
    stdin, which is where an MCP server's requests come in. Its socket has a short name of our own, because `%C` leaves only
    35 characters for the path of the home folder.

    @agent claude-opus-5-6
    """
    shared = hashlib.sha256(f"{socket.gethostname()} {target}".encode()).hexdigest()[:16]
    options = (*SSH_OPTIONS, "-o", f"ControlPath=~/.ssh/agent-vm-{shared}")
    with tempfile.NamedTemporaryFile("w", suffix=".ps1") as script:
        script.write(RELAY)
        script.flush()
        for step in (
            ["ssh", *options, target, "cd ."],
            ["scp", "-q", *options, script.name, f"{target}:{RELAY_PATH}"],
        ):
            done = subprocess.run(step, check=False, stdin=subprocess.DEVNULL, capture_output=True, text=True)
            if done.returncode != 0:
                raise ConnectionError(f"{target}: {done.stderr.strip() or f'{step[0]} failed'}")
    ours, theirs = socket.socketpair()
    subprocess.Popen(
        [
            *("ssh", "-T", *options, target),
            f"powershell -NoProfile -NonInteractive -InputFormat None -ExecutionPolicy Bypass -File {RELAY_PATH}",
        ],
        stdin=theirs,
        stdout=theirs,
        stderr=subprocess.DEVNULL,
    )
    theirs.close()
    return ours


def virtual_key(qcode: str) -> int:
    """Map a QEMU key code to the Windows virtual key on a US layout.

    @agent claude-opus-5-6
    """
    if len(qcode) == 1 and qcode.isalnum():
        return ord(qcode.upper())
    if qcode not in VIRTUAL_KEYS:
        raise ValueError(f"no Windows key for {qcode!r}")
    return VIRTUAL_KEYS[qcode]


def guest_events(qmp_events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Translate the events of QMP's `input-send-event` for the guest helper. Windows has none for the end of a wheel notch.

    @agent claude-opus-5-6
    """
    events: list[dict[str, Any]] = []
    axes = {e["data"]["axis"]: e["data"]["value"] for e in qmp_events if e["type"] == "abs"}
    if axes:
        events.append({"x": axes["x"], "y": axes["y"]})
    for kind, data in ((e["type"], e["data"]) for e in qmp_events):
        if kind == "btn" and (data["down"] or not data["button"].startswith("wheel")):
            events.append({"button": data["button"], "down": data["down"]})
        elif kind == "key":
            events.append({"key": virtual_key(data["key"]["data"]), "down": data["down"]})
        elif kind == "letter":
            events.append({"letter": data})
    return events
