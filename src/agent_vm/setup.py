"""Host diagnostics (`doctor`), MCP client auto-setup, and upstream Windows payload downloads."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

from .core import (
    OS_SPECS,
    cache_dir,
    die,
    download,
    golden_dir,
    has_dri_gpu,
    home_dir,
    run_runtime,
    runtime_bin,
    snapshots_dir,
)

QEMU_GA_URL = "https://fedorapeople.org/groups/virt/virtio-win/direct-downloads/latest-qemu-ga/qemu-ga-x86_64.msi"
VC_REDIST_URL = "https://aka.ms/vs/17/release/vc_redist.x64.exe"
TEMURIN25_URL = "https://api.adoptium.net/v3/installer/latest/25/ga/windows/x64/jdk/hotspot/normal/eclipse"


def _github_latest_asset(repo: str, prefix: str, suffix: str) -> str:
    """Resolve the download URL of a matching asset from a GitHub repository's latest release.

    @agent gemini-4-neon
    """
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "agent-vm"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode())
    for asset in data.get("assets", []):
        name = str(asset.get("name", ""))
        if name.startswith(prefix) and name.endswith(suffix):
            return str(asset["browser_download_url"])
    die(f"could not find release asset {prefix}*{suffix} in {repo}")
    return ""


def _extract_7z(archive: Path, dest: Path) -> None:
    """Extract a .7z archive using local 7z/bsdtar or a temporary container fallback.

    @agent gemini-4-neon
    """
    dest.mkdir(parents=True, exist_ok=True)
    for tool in ("7z", "7zz", "7za"):
        if shutil.which(tool):
            subprocess.run([tool, "x", "-y", f"-o{dest}", str(archive)], check=True, stdout=subprocess.DEVNULL)
            return
    if shutil.which("bsdtar"):
        subprocess.run(["bsdtar", "-xf", str(archive), "-C", str(dest)], check=True)
        return
    # Container fallback so users don't even need p7zip installed on the host
    extracted = run_runtime(
        "run",
        "--rm",
        "-v",
        f"{dest}:/work",
        "--entrypoint",
        "sh",
        "docker.io/library/alpine:latest",
        "-c",
        f"apk add --no-cache p7zip >/dev/null && 7z x -y -o/work /work/{archive.name} >/dev/null",
    )
    if extracted.returncode != 0:
        die("could not extract Mesa .7z archive; install `7z` or `bsdtar`")


def ensure_windows_payloads(profile: str = "dev") -> None:
    """Ensure required Windows unattended OEM installers exist in the local cache, downloading any missing files.

    @agent gemini-4-neon
    """
    win_cache = cache_dir() / "windows"
    win_cache.mkdir(parents=True, exist_ok=True)

    if not (win_cache / "qemu-ga-x86_64.msi").exists():
        print("agent-vm: downloading QEMU Guest Agent MSI...", flush=True)
        download(QEMU_GA_URL, win_cache / "qemu-ga-x86_64.msi")

    if not (win_cache / "openssh-win64.msi").exists():
        print("agent-vm: downloading Win32-OpenSSH MSI...", flush=True)
        url = _github_latest_asset("PowerShell/Win32-OpenSSH", "OpenSSH-Win64", ".msi")
        download(url, win_cache / "openssh-win64.msi")

    if profile != "dev":
        return

    if not (win_cache / "vc_redist.x64.exe").exists():
        print("agent-vm: downloading Visual C++ Redistributable...", flush=True)
        download(VC_REDIST_URL, win_cache / "vc_redist.x64.exe")

    if not (win_cache / "git-64-bit.exe").exists():
        print("agent-vm: downloading Git for Windows...", flush=True)
        url = _github_latest_asset("git-for-windows/git", "Git-", "-64-bit.exe")
        download(url, win_cache / "git-64-bit.exe")

    if not (win_cache / "temurin25.msi").exists():
        print("agent-vm: downloading Eclipse Temurin 25 JDK MSI...", flush=True)
        download(TEMURIN25_URL, win_cache / "temurin25.msi")

    mesa_dir = cache_dir() / "mesa"
    if not (mesa_dir / "systemwidedeploy.cmd").exists():
        print("agent-vm: downloading Mesa3D llvmpipe (OpenGL software rasterizer)...", flush=True)
        url = _github_latest_asset("pal1000/mesa-dist-win", "mesa3d-", "-release-msvc.7z")
        archive = mesa_dir / "mesa.7z"
        download(url, archive)
        _extract_7z(archive, mesa_dir)


def _supports_reflink(path: Path) -> bool:
    """Probe whether `path`'s filesystem supports instant copy-on-write reflinks.

    @agent gemini-4-neon
    """
    path.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path) as tmp:
        src = Path(tmp) / "a"
        dst = Path(tmp) / "b"
        src.write_bytes(b"agent-vm")
        res = subprocess.run(["cp", "--reflink=always", str(src), str(dst)], check=False, capture_output=True)
        return res.returncode == 0


def _mem_total_gb() -> float:
    """Read host total memory in GiB from /proc/meminfo.

    @agent gemini-4-neon
    """
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                kb = int(line.split()[1])
                return kb / (1024 * 1024)
    except OSError:
        pass
    return 0.0


def doctor_report() -> tuple[bool, str]:
    """Inspect host readiness for running Windows, Linux, and macOS VMs and return `(ok, report)`.

    @agent gemini-4-neon
    """
    lines: list[str] = []
    ok = True

    kvm = Path("/dev/kvm")
    kvm_ok = kvm.exists() and os.access(kvm, os.R_OK | os.W_OK)
    if not kvm_ok:
        ok = False
    lines.append(f"[{'ok' if kvm_ok else 'FAIL'}] /dev/kvm: {'accessible' if kvm_ok else 'missing or no rw permission (enable SVM/VT-x and join kvm group)'}")

    rt = runtime_bin()
    rt_path = shutil.which(rt)
    rt_ok = bool(rt_path)
    rt_ver = ""
    if rt_ok:
        v = subprocess.run([rt, "--version"], check=False, capture_output=True, text=True)
        rt_ver = v.stdout.strip().splitlines()[0] if v.stdout.strip() else ""
        rt_ok = v.returncode == 0
    if not rt_ok:
        ok = False
    lines.append(f"[{'ok' if rt_ok else 'FAIL'}] runtime: {rt_ver or 'install podman (recommended) or docker'}")

    gpu_ok = has_dri_gpu()
    lines.append(f"[{'ok' if gpu_ok else 'info'}] /dev/dri GPU: {'render node accessible (Linux VMs use virgl/Venus)' if gpu_ok else 'not available (Linux VMs will use software rendering)'}")

    data_home = home_dir()
    reflink = _supports_reflink(data_home)
    usage = shutil.disk_usage(data_home)
    free_gb = usage.free / (1024**3)
    disk_ok = free_gb >= 20
    lines.append(f"[{'ok' if disk_ok else 'warn'}] storage: {data_home} ({free_gb:.0f} GiB free, {'reflink CoW' if reflink else 'no reflink CoW — clones copy full disk'})")

    ram_gb = _mem_total_gb()
    cpus = os.cpu_count() or 1
    max_parallel = max(1, int((ram_gb - 6) // 8)) if ram_gb else 1
    lines.append(f"[ok] host capacity: {ram_gb:.0f} GiB RAM, {cpus} CPUs (recommended parallel 8G VMs: up to {min(3, max_parallel)})")

    ff = shutil.which("ffmpeg")
    lines.append(f"[{'ok' if ff else 'info'}] ffmpeg: {'installed (high-quality GIF recording)' if ff else 'not found (Pillow GIF fallback)'}")

    goldens = {p.parent.name for p in golden_dir().glob("*/golden.json")}
    for os_name in OS_SPECS:
        if os_name in goldens:
            lines.append(f"[ok] golden {os_name}: ready")
        else:
            lines.append(f"[info] golden {os_name}: not built yet -> run `agent-vm build {os_name}`")

    snaps = list(snapshots_dir().glob("*/snapshot.json"))
    if snaps:
        lines.append(f"[ok] snapshots: {len(snaps)} saved")

    return ok, "\n".join(lines)


def mcp_server_entry(home_override: str | None = None) -> dict[str, Any]:
    """Build the standard stdio MCP server configuration object for `agent-vm-mcp`.

    @agent gemini-4-neon
    """
    exe = shutil.which("agent-vm-mcp")
    if exe:
        entry: dict[str, Any] = {"type": "stdio", "command": exe, "args": [], "timeout": 900000}
    else:
        entry = {
            "type": "stdio",
            "command": "uvx",
            "args": ["--from", "git+https://github.com/1zun4/agent-vm", "agent-vm-mcp"],
            "timeout": 900000,
        }
    if home_override:
        entry["env"] = {"AGENT_VM_HOME": home_override}
    return entry


def setup_mcp(client: str, home_override: str | None = None) -> str:
    """Print or install the `agent-vm` MCP server configuration for common AI coding clients.

    @agent gemini-4-neon
    """
    entry = mcp_server_entry(home_override=home_override)
    snippet = json.dumps({"mcpServers": {"agent-vm": entry}}, indent=2)

    if client == "print":
        return snippet

    if client == "claude":
        if not shutil.which("claude"):
            return f"`claude` CLI not found; add this to your MCP config:\n{snippet}"
        cmd = ["claude", "mcp", "add", "agent-vm", "--scope", "user"]
        if home_override:
            cmd += ["-e", f"AGENT_VM_HOME={home_override}"]
        cmd += ["--", entry["command"], *entry["args"]]
        subprocess.run(cmd, check=True)
        return "registered `agent-vm` MCP server in Claude Code (user scope)"

    if client == "codex":
        if not shutil.which("codex"):
            return f"`codex` CLI not found; add this to ~/.codex/config.toml or MCP config:\n{snippet}"
        cmd = ["codex", "mcp", "add", "agent-vm"]
        if home_override:
            cmd += ["--env", f"AGENT_VM_HOME={home_override}"]
        cmd += ["--", entry["command"], *entry["args"]]
        subprocess.run(cmd, check=True)
        return "registered `agent-vm` MCP server in Codex"

    targets = {
        "cursor": Path.home() / ".cursor" / "mcp.json",
        "windsurf": Path.home() / ".codeium" / "windsurf" / "mcp_config.json",
    }
    if client in targets:
        cfg_path = targets[client]
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        data = json.loads(cfg_path.read_text()) if cfg_path.exists() else {}
        data.setdefault("mcpServers", {})["agent-vm"] = entry
        cfg_path.write_text(json.dumps(data, indent=2) + "\n")
        return f"wrote `agent-vm` MCP server into {cfg_path}"

    return snippet
