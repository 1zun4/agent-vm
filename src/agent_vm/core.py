"""VM lifecycle, QMP/QGA/SSH channels, snapshots, file transfer, and image building."""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import math
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO, Any, Self

from . import limits, remote

OS_SPECS: dict[str, dict[str, Any]] = {
    "windows": {
        "image": "docker.io/dockurr/windows",
        "ports": {"web": 8006, "vnc": 5900, "rdp": 3389, "ssh": 22},
        "env": {
            "VERSION": "11",
            "USERNAME": "ci",
            "PASSWORD": "ci",
            "LANGUAGE": "en-US",
            "USER_PORTS": "3389,22",
        },
        "ram": "8G",
        "cpus": "4",
        "disk": "64G",
        "off": "shutdown /s /f /t 0",
    },
    "linux": {
        "image": "docker.io/qemux/qemu",
        "ports": {"web": 8006, "vnc": 5900, "ssh": 22},
        "env": {"DISK_FMT": "qcow2", "USER_PORTS": "22"},
        "ram": "8G",
        "cpus": "4",
        "disk": "40G",
        "off": "sudo poweroff",
    },
    "macos": {
        "image": "docker.io/dockurr/macos",
        "ports": {"web": 8006, "vnc": 5900, "ssh": 22},
        "env": {"VERSION": "14"},
        "ram": "8G",
        "cpus": "4",
        "disk": "64G",
        "off": "echo cici | sudo -S shutdown -h now",
    },
}

UBUNTU_IMAGE = "https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img"

LINUX_SESSION = (
    "sudo -u ci env DISPLAY=:0 XAUTHORITY=/home/ci/.Xauthority HOME=/home/ci "
    "XDG_RUNTIME_DIR=/run/user/1000 DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/1000/bus"
)

LINUX_USER_DATA = """\
#cloud-config
hostname: ci-linux
users:
  - name: ci
    groups: [sudo, video, render, audio]
    sudo: "ALL=(ALL) NOPASSWD:ALL"
    shell: /bin/bash
    lock_passwd: false
    plain_text_passwd: ci
    ssh_authorized_keys: [{key}]
package_update: true
packages: [xubuntu-core, lightdm, qemu-guest-agent, openssh-server, mesa-utils, vulkan-tools, xdotool, python3-pyatspi, at-spi2-core]
write_files:
  - path: /usr/local/bin/ci-ui
    permissions: "0755"
    content: |
      #!/usr/bin/python3
      import pyatspi
      def walk(node, depth):
          if depth > 60:
              return
          for child in node:
              if child is None:
                  continue
              try:
                  if child.getState().contains(pyatspi.STATE_SHOWING) and child.name:
                      e = child.queryComponent().getExtents(pyatspi.DESKTOP_COORDS)
                      if e.width > 0 and e.height > 0:
                          print(f"{e.x + e.width // 2}\\t{e.y + e.height // 2}\\t{child.getRoleName()}\\t{child.name}")
              except Exception:
                  pass
              walk(child, depth + 1)
      walk(pyatspi.Registry.getDesktop(0), 0)
  - path: /etc/environment.d/90-ci-a11y.conf
    content: |
      GTK_A11Y=atspi
      NO_AT_BRIDGE=0
      WEBKIT_A11Y_ENABLE=1
  - path: /etc/systemd/system.conf.d/90-ci.conf
    content: |
      [Manager]
      DefaultTimeoutStopSec=15s
  - path: /etc/lightdm/lightdm.conf.d/50-ci.conf
    content: |
      [Seat:*]
      autologin-user=ci
      autologin-session=xubuntu
  - path: /etc/xdg/autostart/ci-no-blank.desktop
    content: |
      [Desktop Entry]
      Type=Application
      Name=No blanking
      Exec=sh -c "xset s off -dpms; xfconf-query -c xfce4-screensaver -p /saver/enabled -n -t bool -s false"
mounts:
  - [shared, /mnt/shared, 9p, "trans=virtio,version=9p2000.L,nofail,x-systemd.automount", "0", "0"]
runcmd:
  - [systemctl, enable, qemu-guest-agent]
  - [systemctl, set-default, graphical.target]
  - [mkdir, -p, /mnt/shared]
  - [touch, /etc/cloud/cloud-init.disabled]
  - [touch, /var/lib/ci-ready]
power_state: {mode: reboot}
"""

WINDOWS_INSTALL_BASE = r"""@echo off
msiexec /i C:\OEM\qemu-ga-x86_64.msi /qn /norestart
msiexec /i C:\OEM\openssh-win64.msi /qn /norestart
powershell -NoProfile -Command "Set-NetFirewallProfile -All -NotifyOnListen False"
reg add HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\AppModelUnlock /v AllowDevelopmentWithoutDevLicense /t REG_DWORD /d 1 /f
copy /y C:\OEM\authorized_keys C:\ProgramData\ssh\administrators_authorized_keys
icacls C:\ProgramData\ssh\administrators_authorized_keys /inheritance:r /grant "Administrators:F" /grant "SYSTEM:F"
netsh advfirewall firewall add rule name=sshd dir=in action=allow protocol=TCP localport=22
sc config sshd start= auto
net start sshd
powercfg /change monitor-timeout-ac 0
powercfg /change standby-timeout-ac 0
"""

WINDOWS_INSTALL_DEV_EXTRAS = r"""msiexec /i C:\OEM\temurin25.msi /qn ADDLOCAL=FeatureMain,FeatureEnvironment,FeatureJavaHome
C:\OEM\git-64-bit.exe /VERYSILENT /NORESTART /NOCANCEL /SP- /SUPPRESSMSGBOXES
C:\OEM\vc_redist.x64.exe /install /quiet /norestart
if exist C:\OEM\mesa\systemwidedeploy.cmd (
    pushd C:\OEM\mesa
    call systemwidedeploy.cmd 1
    popd
    setx /M GALLIUM_DRIVER llvmpipe
)
"""


GUEST_BYTES = 64 << 20
QUIET: dict[str, Any] = dict.fromkeys(("stdin", "stdout", "stderr"), subprocess.DEVNULL)


def home_dir() -> Path:
    """Return the root data directory for golden images, snapshots, runs, and caches.

    @agent gemini-4-neon
    """
    env = os.environ.get("AGENT_VM_HOME") or os.environ.get("LOCAL_CI_VM_HOME")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".local" / "share" / "agent-vm"


def cache_dir() -> Path:
    """Return the download cache directory.

    @agent gemini-4-neon
    """
    return home_dir() / "cache"


def golden_dir() -> Path:
    """Return the golden images directory.

    @agent gemini-4-neon
    """
    return home_dir() / "golden"


def snapshots_dir() -> Path:
    """Return the VM disk snapshots directory.

    @agent gemini-4-neon
    """
    return home_dir() / "snapshots"


def runs_dir() -> Path:
    """Return the active/kept VM runs directory.

    @agent gemini-4-neon
    """
    return home_dir() / "runs"


def shots_dir() -> Path:
    """Return the screenshot and recording output directory.

    @agent gemini-4-neon
    """
    return home_dir() / "shots"


def runtime_bin() -> str:
    """Resolve the container runtime executable (podman preferred, fallback docker).

    @agent gemini-4-neon
    """
    override = os.environ.get("AGENT_VM_RUNTIME")
    if override:
        return override
    return shutil.which("podman") or shutil.which("docker") or "podman"


def has_dri_gpu() -> bool:
    """Check whether a usable DRM render node exists for Linux VM virgl/Venus acceleration.

    @agent gemini-4-neon
    """
    dri = Path("/dev/dri")
    if not dri.is_dir():
        return False
    for node in sorted(dri.glob("renderD*")):
        if os.access(node, os.R_OK | os.W_OK):
            return True
    return False


def uses_gpu(os_name: str, gpu: bool | None) -> bool:
    """Tell whether a VM shares the host's GPU: a Linux guest does when there is one, unless `gpu` is False.

    @agent claude-opus-5-6
    """
    return os_name == "linux" and (has_dri_gpu() if gpu is None else gpu)


def run_runtime(*args: str, check: bool = False, **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    """Execute a container runtime command. One that outlasts its `timeout` raises RuntimeError.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    try:
        return subprocess.run([runtime_bin(), *args], check=check, **kwargs)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{Path(runtime_bin()).name} does not answer") from None


def systemctl(*args: str, user: bool = True) -> subprocess.CompletedProcess[str]:
    """Run `systemctl`, for the user's own units unless `user` is false. A host without systemd runs none.

    @agent claude-opus-5-6
    """
    scope = ["--user"] if user else []
    try:
        return subprocess.run(["systemctl", *scope, *args], check=False, capture_output=True, text=True)
    except FileNotFoundError:
        return subprocess.CompletedProcess(args, 1, "", "this host has no systemd")


def die(message: str) -> None:
    """Exit with a formatted agent-vm error message.

    @agent gemini-4-neon
    """
    sys.exit(f"agent-vm: {message}")


def free_port() -> int:
    """Allocate an ephemeral localhost TCP port.

    @agent gemini-4-neon
    """
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def nocow_dir(path: Path) -> Path:
    """Create a directory and best-effort mark it NOCOW on btrfs to avoid VM disk fragmentation.

    @agent gemini-4-neon
    """
    path.mkdir(parents=True, exist_ok=True)
    if shutil.which("chattr"):
        subprocess.run(["chattr", "+C", str(path)], check=False, stderr=subprocess.DEVNULL)
    return path


def ensure_disk(path: Path, needed: int = 0) -> None:
    """Exit when `needed` bytes below `path` would leave a VM no room to write.

    @agent claude-opus-5-6
    """
    refusal = limits.disk_refusal(needed, shutil.disk_usage(path).free)
    if refusal:
        die(refusal)


def clone_dir(src: Path, dst: Path) -> bool:
    """Clone a VM storage directory using instant CoW reflinks when supported, falling back to sparse copy.

    `dst` appears once it is complete, so a copy that fails never leaves half a disk under its name. A linked `src` is
    copied as well: a VM with a copy of the link would write into the golden image itself.
    Returns True if reflink CoW was used, False if a fallback copy was performed.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    src, part = src.resolve(), dst.with_name(dst.name + ".part")
    shutil.rmtree(part, ignore_errors=True)
    dst.parent.mkdir(parents=True, exist_ok=True)
    ensure_disk(dst.parent)
    fast = subprocess.run(
        ["cp", "-a", "--reflink=always", str(src), str(part)],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        if fast.returncode != 0:
            shutil.rmtree(part, ignore_errors=True)
            ensure_disk(dst.parent, sum(path.stat().st_blocks * 512 for path in src.rglob("*")))
            copy = ["cp", "-a", "--reflink=auto", "--sparse=always", str(src), str(part)]
            copied = subprocess.run(copy, check=False, capture_output=True, text=True)
            if copied.returncode != 0:
                die(f"copying the disk failed: {copied.stderr.strip()}")
        shutil.rmtree(dst, ignore_errors=True)
        part.rename(dst)
    finally:
        shutil.rmtree(part, ignore_errors=True)
    return fast.returncode == 0


def ssh_key() -> Path:
    """Return the path to the generated ed25519 VM SSH private key, creating it if absent.

    @agent gemini-4-neon
    """
    key = home_dir() / "id_ed25519"
    if not key.exists():
        home_dir().mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "agent-vm", "-f", str(key)],
            check=True,
        )
    return key


def download(url: str, dest: Path) -> Path:
    """Download a file atomically with retries if not already cached.

    @agent gemini-4-neon
    """
    if dest.exists():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    subprocess.run(["curl", "-fL", "--retry", "3", "-o", str(part), url], check=True)
    os.replace(part, dest)
    return dest


def path_segment(name: str) -> str:
    """Return a VM or snapshot name, refusing one that would leave its folder.

    @agent claude-opus-5-6
    """
    if name in ("", ".", "..") or "/" in name or "\0" in name:
        die(f"{name!r} is not a valid name")
    return name


def take_lock(path: Path, patience: float) -> IO[str]:
    """Open a lock file and hold it alone until it is closed, or raise TimeoutError after `patience` seconds.

    @agent claude-opus-5-6
    """
    deadline = time.monotonic() + patience
    while True:
        lock = path.open("w")
        with contextlib.suppress(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if patience == math.inf else fcntl.LOCK_NB))
            if os.fstat(lock.fileno()).st_nlink:
                return lock
        lock.close()
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{path} is held")
        time.sleep(0.05)


def suspended() -> int:
    """Return how many seconds this host has slept since it booted.

    @agent claude-opus-5-6
    """
    return round(time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic())


class Vm:
    """Represents a named VM instance and its on-disk runtime state.

    A VM whose state names a systemd user `unit` is persistent and run by that unit instead of a container. One
    whose state names an `ssh` target is a Windows machine on another host, reached over SSH only.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """

    def __init__(self, name: str):
        self.name = name
        self.dir = runs_dir() / path_segment(name)
        self.container = f"vm-{name}"
        self.state: dict[str, Any] = {}
        try:
            self.state = dict(json.loads((self.dir / "state.json").read_text()))
        except FileNotFoundError:
            pass
        except (ValueError, TypeError) as error:
            raise ValueError(f"{self.dir / 'state.json'}: {error}") from None

    @property
    def os(self) -> str:
        return str(self.state["os"] if self.ours and not self.external else self.state.get("os", "windows"))

    @property
    def unit(self) -> str | None:
        return self.state.get("unit")

    @property
    def ssh(self) -> str | None:
        return self.state.get("ssh")

    @property
    def external(self) -> bool:
        return bool(self.unit or self.ssh)

    @property
    def ours(self) -> bool:
        """Whether `agent-vm` wrote the state, as opposed to somebody who added a machine of their own by hand."""
        return bool(self.state.keys() & {"keep", "ports"})

    @property
    def disposable(self) -> bool:
        """Whether the VM goes away with its disk when it stops. A folder without a state of ours is no VM."""
        return self.ours and not (self.external or self.state.get("keep") or self.name.startswith("build-"))

    @property
    def user(self) -> str:
        return str(self.state.get("user", "ci"))

    @property
    def label(self) -> str:
        return str(self.state.get("label", self.name))

    def stopping(self) -> bool:
        """Whether the machine's unit is shutting it down right now."""
        return bool(self.unit) and systemctl("is-active", str(self.unit)).stdout.strip() == "deactivating"

    def occupied(self) -> str | None:
        """What the machine is in use for while another system service runs it, so it cannot start here.

        `state["occupied"]` maps those services to a text, for a mode that hands it the whole GPU for example.
        """
        for unit, use in self.state.get("occupied", {}).items():
            if systemctl("is-active", unit, user=False).returncode == 0:
                return str(use)
        return None

    @property
    def shared_dir(self) -> Path:
        return self.dir / "shared"

    def save(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        part = self.dir / "state.json.part"
        part.write_text(json.dumps(self.state, indent=2))
        os.replace(part, self.dir / "state.json")

    @property
    def started(self) -> float:
        """When the container was last started, which is when its state was saved."""
        return (self.dir / "state.json").stat().st_mtime

    def age(self) -> float:
        """How many seconds the container has run, without those its host slept."""
        now = suspended()
        return time.time() - self.started - (now - self.state.get("suspended", now))

    @contextlib.contextmanager
    def in_use(self) -> Iterator[None]:
        """Keep the hub from stopping the VM as unused meanwhile and start its time over at the end."""
        (self.dir / "ctl").mkdir(parents=True, exist_ok=True)
        with (self.dir / "ctl" / "used.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            try:
                yield
            finally:
                os.utime(lock.fileno())

    @contextlib.contextmanager
    def changing(self) -> Iterator[None]:
        """Have the VM's disk and container alone while it is started, stopped, saved, restored or deleted.

        A folder without a state is no VM, so what a failed start left there goes away. Files that were there before may be
        somebody's own machine whose state is missing for a moment, such as a link that leads nowhere, or has a mistake in it,
        such as a misspelled `unit`: those stay.
        """
        (self.dir / "ctl").mkdir(parents=True, exist_ok=True)
        try:
            lock = take_lock(self.dir / "ctl" / "disk.lock", patience=1)
        except (TimeoutError, FileNotFoundError):
            die(f"{self.name} is being started, stopped, saved or restored; try again in a moment")
        with lock:
            if not self.ours and not self.name.startswith("build-") and any(p.name != "ctl" for p in self.dir.iterdir()):
                die(f"{self.dir} has files but no valid state.json; restore or correct that file, or move the folder away")
            try:
                yield
            finally:
                if not (self.dir / "state.json").exists():
                    self.delete()

    def delete(self) -> None:
        """Delete the VM's files: the disk first and the lock last, so nobody ever finds or starts half a VM."""
        with contextlib.suppress(OSError):
            for path in sorted(self.dir.iterdir(), key=lambda path: (path.name == "ctl", path.name == "state.json")):
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink()
            self.dir.rmdir()

    def busy(self) -> bool:
        """Whether a command, a viewer, a snapshot or somebody on one of its ports uses the VM right now."""
        for path in (self.dir / "ctl").glob("*.lock"):
            with path.open() as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return True
        ports = {f"0100007F:{port:04X}" for port in self.state.get("ports", {}).values()}
        connections = (line.split() for line in Path("/proc/net/tcp").read_text().splitlines())
        return any(state == "01" and ports & {local, remote} for _, local, remote, state, *_ in connections)

    def last_used(self) -> float:
        """When something last used the VM, or now while it still does."""
        if self.busy():
            return time.time()
        return max([self.started, *(path.stat().st_mtime for path in (self.dir / "ctl").glob("*.lock"))])

    def running(self) -> bool:
        if self.unit:
            return systemctl("is-active", self.unit).returncode == 0
        if self.ssh:
            return guest_ready(self)
        return self.inspect() == (True, str(home_dir().resolve()))

    def running_since(self, started: float) -> bool:
        """Whether the VM still runs as it was started then. A container runtime without an answer says nothing against it."""
        try:
            return self.running() and (self.external or self.started == started)
        except RuntimeError:
            return True
        except OSError:
            return False

    def inspect(self) -> tuple[bool, str] | None:
        """Whether the VM's container runs and which data directory it belongs to, or None when there is none.

        A runtime that does not answer is an error: a VM taken for off would lose its disk.
        """
        about = '{{.State.Running}} {{index .Config.Labels "agent-vm-home"}}'
        out = run_runtime("inspect", "-f", about, self.container, capture_output=True, text=True, timeout=15)
        if out.returncode != 0:
            if re.search("no such (object|container)", out.stderr, re.IGNORECASE):
                return None
            raise RuntimeError(f"{Path(runtime_bin()).name} does not answer: {out.stderr.strip()}")
        running, _, home = out.stdout.strip().partition(" ")
        return running == "true", home or str(home_dir().resolve())

    def socket(self, kind: str) -> Path:
        return self.dir / "ctl" / f"{kind}.sock"


def host_memory() -> tuple[int, int]:
    """Return the host's available and total memory in bytes.

    @agent claude-opus-5-6
    """
    fields = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
    available, total = (int(fields[name].split()[0]) * 1024 for name in ("MemAvailable", "MemTotal"))
    return available, total


def unit_memory(unit: str) -> int:
    """Return the memory in bytes a systemd user unit holds, without the file cache the kernel can take back.

    @agent claude-opus-5-6
    """
    group = systemctl("show", unit, "--property=ControlGroup", "--value").stdout.strip()
    try:
        stat = dict(line.split() for line in Path(f"/sys/fs/cgroup{group}/memory.stat").read_text().splitlines())
    except OSError:
        return 0
    return int(stat["anon"]) + int(stat["shmem"])


def promised_memory() -> int:
    """Return the memory in bytes that running VMs were granted but do not use yet.

    @agent claude-opus-5-6
    """

    def ask(*args: str) -> str:
        return run_runtime(*args, capture_output=True, text=True).stdout

    promised = 0
    for path in runs_dir().glob("*/state.json"):
        vm = Vm(path.parent.name)
        if vm.unit and vm.state.get("ram") and vm.running():
            promised += max(0, limits.container_memory(vm.state["ram"], gpu=True) - unit_memory(vm.unit))
    names = ask("ps", "--filter", "label=agent-vm", "--format", "{{.Names}}").split()
    if not names:
        return promised
    stats = ask("stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}}", *names)
    used = dict(line.split(maxsplit=1) for line in stats.splitlines() if line.strip())
    for container in json.loads(ask("inspect", *names) or "[]"):
        name = container["Name"].lstrip("/")
        ram = dict(entry.split("=", 1) for entry in container["Config"]["Env"] if "=" in entry).get("RAM_SIZE", "0")
        granted = container["HostConfig"]["Memory"] or limits.container_memory(ram, gpu=True)
        promised += max(0, granted - (limits.usage_bytes(used[name]) if name in used else 0))
    return promised


def ensure_memory(name: str, ram: str, gpu: bool) -> int:
    """Return the memory cap for a VM's container, or exit when starting it could run the host out of memory.

    @agent claude-opus-5-6
    """
    needed = limits.container_memory(ram, gpu)
    promised = promised_memory()
    refusal = limits.refusal(name, needed, *host_memory(), promised)
    if refusal:
        die(refusal)
    return needed


@contextlib.contextmanager
def starting() -> Iterator[None]:
    """Let VMs start one at a time, so that every memory check sees the others.

    @agent claude-opus-5-6
    """
    with (home_dir() / "start.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def remove_container(vm: Vm) -> None:
    """Remove a VM's container at once, or exit when it runs on or belongs to another data directory.

    @agent claude-opus-5-6
    """
    container = vm.inspect()
    if container is None:
        return
    if container[1] != str(home_dir().resolve()):
        die(f"the name {vm.name} is taken by a VM in {container[1]}")
    grace = ["-t", "0"] if Path(runtime_bin()).name == "podman" else []
    removed = run_runtime("rm", "-f", *grace, vm.container, capture_output=True, text=True, timeout=60)
    if vm.running():
        die(f"{vm.name} is still running: {removed.stderr.strip()}")


def start_vm(
    vm: Vm,
    image_os: str,
    ram: str,
    cpus: str,
    disk: str,
    ttl: float | None,
    extra_env: dict[str, str] | None = None,
    extra_args: list[str] | tuple[str, ...] = (),
    gpu: bool | None = None,
) -> None:
    """Start the QEMU container for a VM inside the caller's process tree. The caller holds `Vm.changing()`.

    Every VM starts here, one at a time, so the memory check sees all the others. Its container can never take more
    than that check allowed for, and the kernel kills it before anything else on the host. Its state is saved first: a
    container without one would run on unseen when its starter dies.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    if not Path("/dev/kvm").exists():
        die("/dev/kvm is missing; VMs need KVM (enable SVM/VT-x in BIOS)")
    spec = OS_SPECS[image_os]
    ports = {k: free_port() for k in spec["ports"]}
    env = {
        **spec["env"],
        "RAM_SIZE": ram,
        "CPU_CORES": cpus,
        "DISK_SIZE": disk,
        "QMP": "/ctl/qmp.sock",
        "TIMEOUT": "115",
        **(extra_env or {}),
    }
    if image_os == "macos":
        env["QMP"] = "unix:/ctl/qmp.sock,server=on,wait=off"
    else:
        env["QGA"] = "/ctl/qga.sock"

    use_gpu = uses_gpu(image_os, gpu)
    if use_gpu:
        env["GPU"] = "Y"

    nocow_dir(vm.dir / "ctl")
    vm.shared_dir.mkdir(exist_ok=True)
    rt = runtime_bin()
    options = [
        "run",
        "-d",
        "--name",
        vm.container,
        "--device",
        "/dev/kvm",
        "--stop-timeout",
        "120",
        "--oom-score-adj",
        "1000",
        "--label",
        f"agent-vm={vm.name}",
        "--label",
        f"agent-vm-home={home_dir().resolve()}",
        "-v",
        f"{vm.dir / 'storage'}:/storage",
        "-v",
        f"{vm.dir / 'ctl'}:/ctl",
        "-v",
        f"{vm.shared_dir}:/shared",
        "-e",
        "NETWORK=user",
    ]
    if use_gpu:
        options += ["--device", "/dev/dri"]
    if ttl and Path(rt).name == "podman":
        options += ["--timeout", str(int(ttl * 3600))]
    for key, value in env.items():
        options += ["-e", f"{key}={value}"]
    for kind, port in ports.items():
        options += ["-p", f"127.0.0.1:{port}:{spec['ports'][kind]}"]
        if kind == "rdp":
            options += ["-p", f"127.0.0.1:{port}:{spec['ports'][kind]}/udp"]
    size = {"ram": ram, "cpus": cpus, "disk": disk, "gpu": use_gpu, "ttl": ttl}
    with starting():
        if vm.running():
            die(f"{vm.name} is already running; inspect with `agent-vm view {vm.name}`")
        cap = str(ensure_memory(vm.name, ram, use_gpu))
        options += ["--memory", cap, "--memory-swap", cap, *extra_args, spec["image"]]
        remove_container(vm)
        vm.state.update({"os": image_os, "ports": ports, **size, "suspended": suspended()})
        vm.save()
        started = run_runtime(*options, capture_output=True, text=True)
        if started.returncode != 0:
            detail = started.stderr.strip() or started.stdout.strip()
            die(f"starting {vm.container} failed: {detail}")
        promised = promised_memory()
        if limits.refusal(vm.name, 0, *host_memory(), promised):
            remove_container(vm)
            die(f"not enough free memory to start {vm.name}: something else took it at the same moment")


def connect_unix(path: Path, timeout: float = 30) -> socket.socket:
    """Connect to a Unix domain socket with retry until timeout.

    @agent gemini-4-neon
    """
    deadline = time.time() + timeout
    while True:
        s = socket.socket(socket.AF_UNIX)
        try:
            s.settimeout(timeout)
            s.connect(str(path))
            return s
        except OSError:
            s.close()
            if time.time() > deadline:
                raise
            time.sleep(0.5)


class Channel:
    """JSON-line RPC channel over a QMP or QGA Unix socket. A line may have 64 MiB, because the guest fills this memory.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """

    piece = 1 << 20

    def __init__(self, path: Path | socket.socket, timeout: float = 30):
        self.sock = connect_unix(path, timeout) if isinstance(path, Path) else path
        self.buf = b""
        self.lock: Any = None

    def read(self) -> dict[str, Any]:
        while b"\n" not in self.buf:
            chunk = self.sock.recv(1 << 20)
            if not chunk:
                raise ConnectionError("socket closed")
            self.buf += chunk
            if len(self.buf) > GUEST_BYTES:
                raise ConnectionError("the guest sent more than 64 MiB at once")
        line, self.buf = self.buf.split(b"\n", 1)
        return json.loads(line) if line.strip() else self.read()

    def call(self, command: str, **arguments: Any) -> Any:
        payload: dict[str, Any] = {"execute": command}
        if arguments:
            payload["arguments"] = arguments
        self.sock.sendall(json.dumps(payload).encode() + b"\n")
        while True:
            reply = self.read()
            if "error" in reply:
                err = reply["error"]
                desc = err.get("desc", err) if isinstance(err, dict) else err
                raise RuntimeError(f"{command}: {desc}")
            if "return" in reply:
                return reply["return"]

    def close(self) -> None:
        try:
            self.sock.close()
        finally:
            self.release()

    def release(self) -> None:
        """Let the next one have the channel, who puts a lock of its own here as soon as this one is closed."""
        lock, self.lock = self.lock, None
        if lock is not None:
            lock.close()

    def share(self) -> None:
        """Let others have their turn between two calls of a long copy, where that takes no new connection."""

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


REMOTE_CHANNELS: dict[str, SshChannel] = {}


class SshChannel(Channel):
    """Guest agent channel over SSH that stays open between uses and reconnects after a failure.

    It copies files in small pieces, because the network can be slow and others wait for each one.

    @agent claude-opus-5-6
    """

    piece = 1 << 18

    def __init__(self, vm: Vm):
        super().__init__(remote.connect(str(vm.ssh)))
        self.name = vm.name
        self.path = vm.dir / "ctl" / "qga.lock"
        self.sock.settimeout(20)
        try:
            self.read()
        except ValueError:
            raise ConnectionError(f"{vm.ssh}: its shell prints something of its own when it starts") from None

    def call(self, command: str, **arguments: Any) -> Any:
        """Close the channel when an answer stays out, or whoever calls next would take it for its own.

        Nothing else closes it, because the commands of every other user run in it.
        """
        if self.sock.fileno() < 0:
            raise ConnectionError(f"the connection to {self.name} was lost")
        try:
            return super().call(command, **arguments)
        except RuntimeError:
            raise
        except BaseException:
            self.sock.close()
            raise

    def __exit__(self, *_: object) -> None:
        self.release()

    def share(self) -> None:
        self.release()
        time.sleep(0.01)
        self.lock = take_lock(self.path, math.inf)

    def lost(self) -> bool:
        """Whether it was closed or its SSH process ended, after a network failure or a restart of the machine."""
        try:
            self.sock.setblocking(False)
            return not self.sock.recv(1, socket.MSG_PEEK)
        except BlockingIOError:
            return False
        except OSError:
            return True


def ssh_agent(vm: Vm, timeout: float, patience: float) -> SshChannel:
    """Return the exclusively locked guest agent channel of a machine reached over SSH.

    @agent claude-opus-5-6
    """
    (vm.dir / "ctl").mkdir(parents=True, exist_ok=True)
    lock = take_lock(vm.dir / "ctl" / "qga.lock", patience)
    try:
        ch = REMOTE_CHANNELS.get(vm.name)
        if ch is None or ch.lost():
            ch = REMOTE_CHANNELS[vm.name] = SshChannel(vm)
    except Exception:
        lock.close()
        raise
    ch.lock = lock
    ch.sock.settimeout(max(timeout, 20))
    return ch


def qmp(vm: Vm, timeout: float = 30) -> Channel:
    """Open an exclusively locked QMP control channel to the VM.

    @agent gemini-4-neon
    """
    lock = (vm.dir / "ctl" / "qmp.lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX)
    try:
        ch = Channel(vm.socket("qmp"), timeout=timeout)
        ch.lock = lock
        ch.read()
        ch.call("qmp_capabilities")
        return ch
    except Exception:
        lock.close()
        raise


def qga(vm: Vm, timeout: float = 30, patience: float = math.inf) -> Channel:
    """Open an exclusively locked, synced QEMU Guest Agent channel to the VM, or fail after `patience` seconds without it.

    Windows sometimes drops the first message after a reconnect, so the sync is sent again every second.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    if vm.ssh:
        return ssh_agent(vm, timeout, patience)
    lock = take_lock(vm.dir / "ctl" / "qga.lock", patience)
    try:
        ch = Channel(vm.socket("qga"), timeout=timeout)
        ch.lock = lock
        deadline = time.time() + timeout
        ch.sock.settimeout(min(1.0, timeout))
        token = 0
        while True:
            try:
                if not token:
                    token = time.time_ns() & 0x7FFFFFFF
                    sync = {"execute": "guest-sync-delimited", "arguments": {"id": token}}
                    ch.sock.sendall(b"\xff" + json.dumps(sync).encode() + b"\n")
                data = ch.sock.recv(1 << 16)
            except TimeoutError:
                if time.time() >= deadline:
                    raise
                token = 0
                continue
            if not data:
                ch.close()
                raise ConnectionError("guest agent closed")
            ch.buf += data
            after = ch.buf.rsplit(b"\xff", 1)[-1] if b"\xff" in ch.buf else b""
            if b"\n" in after:
                line, rest = after.split(b"\n", 1)
                if json.loads(line).get("return") == token:
                    ch.buf = rest
                    ch.sock.settimeout(timeout)
                    return ch
    except Exception:
        lock.close()
        raise


def ssh_options() -> list[str]:
    """Return non-interactive OpenSSH options using the agent-vm ed25519 key.

    @agent gemini-4-neon
    """
    return [
        "-o",
        "StrictHostKeyChecking=no",
        "-o",
        "UserKnownHostsFile=/dev/null",
        "-o",
        "LogLevel=ERROR",
        "-o",
        "ConnectTimeout=10",
        "-i",
        str(ssh_key()),
    ]


def ssh_cmd(vm: Vm) -> list[str]:
    """Build the SSH command prefix for a VM.

    @agent gemini-4-neon
    """
    return ["ssh", *ssh_options(), "-p", str(vm.state["ports"]["ssh"]), "ci@127.0.0.1"]


def ssh_output(vm: Vm, command: str, timeout: float | None) -> tuple[int, bytes]:
    """Run a command in the guest over SSH and return its exit code and what it printed, at most 64 MiB.

    @agent claude-opus-5-6
    """
    streams = {**QUIET, "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}
    with subprocess.Popen([*ssh_cmd(vm), command], **streams) as ssh:
        try:
            head = ["head", "-c", str(GUEST_BYTES)]
            output = subprocess.run(head, stdin=ssh.stdout, check=False, capture_output=True, timeout=timeout).stdout
            if len(output) == GUEST_BYTES:
                raise ConnectionError("the guest sent more than 64 MiB at once")
            return ssh.wait(timeout), output
        finally:
            ssh.kill()


def scp_cmd(vm: Vm) -> list[str]:
    """Build the SCP command prefix for a VM.

    @agent gemini-4-neon
    """
    return ["scp", *ssh_options(), "-P", str(vm.state["ports"]["ssh"])]


def guest_ready(vm: Vm) -> bool:
    """Probe whether the guest is ready to accept commands.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    if vm.os == "macos":
        probe = [*ssh_cmd(vm), "true"]
        try:
            return subprocess.run(probe, check=False, timeout=15, **QUIET).returncode == 0
        except subprocess.TimeoutExpired:
            return False
    try:
        with qga(vm, timeout=5) as ch:
            ch.call("guest-ping")
        return True
    except (OSError, RuntimeError, ConnectionError, ValueError):
        return False


def guest_file_exists(vm: Vm, path: str) -> bool:
    """Check whether a file exists inside the guest over QGA.

    @agent gemini-4-neon
    """
    try:
        with qga(vm) as ch:
            handle = ch.call("guest-file-open", path=path, mode="r")
            ch.call("guest-file-close", handle=handle)
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def desktop_ready(vm: Vm) -> bool:
    """Check whether the logged-in graphical desktop session is active for normal VM boots.

    @agent gemini-4-neon
    """
    if vm.os == "windows":
        res = guest_exec(
            vm,
            "if (Get-Process -Name explorer -ErrorAction SilentlyContinue) { exit 0 } else { exit 1 }",
            timeout=15,
            stream=False,
        )
        return res == 0
    if vm.os == "linux":
        res = guest_exec(vm, "pgrep -u ci -x xfce4-session >/dev/null 2>&1", timeout=15, stream=False)
        return res == 0
    if vm.os == "macos":
        res = guest_exec(vm, "pgrep -x Dock >/dev/null 2>&1 && pgrep -x Finder >/dev/null 2>&1", timeout=15, stream=False)
        return res == 0
    return True


def wait_ready(vm: Vm, minutes: float, marker: str | None = None) -> None:
    """Wait until the VM guest responds (and an optional marker file or desktop session is ready).

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    deadline = time.time() + minutes * 60
    poll_interval = 2.0 if marker is None else 10.0
    while time.time() < deadline:
        if not vm.running():
            logs = f"journalctl --user -u {vm.unit}" if vm.unit else f"{runtime_bin()} logs {vm.container}"
            die(f"{vm.name} stopped; see `{logs}`")
        if guest_ready(vm):
            if marker is not None:
                if guest_file_exists(vm, marker):
                    return
            elif desktop_ready(vm):
                return
        time.sleep(poll_interval)
    die(f"guest not ready after {minutes:g} min")


def write_guest(vm: Vm, path: str, data: bytes) -> None:
    """Write raw bytes to a file path inside a QGA-enabled guest.

    @agent gemini-4-neon
    """
    with qga(vm, timeout=30) as ch:
        handle = ch.call("guest-file-open", path=path, mode="wb")
        try:
            for offset in range(0, max(len(data), 1), 1 << 20):
                chunk = data[offset : offset + (1 << 20)]
                if chunk:
                    ch.call("guest-file-write", handle=handle, **{"buf-b64": base64.b64encode(chunk).decode()})
        finally:
            ch.call("guest-file-close", handle=handle)


def read_guest(vm: Vm, path: str) -> bytes | None:
    """Read a file from a QGA-enabled guest, at most its first 64 MiB, returning None if unreadable or missing.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    try:
        with qga(vm, timeout=30) as ch:
            handle = ch.call("guest-file-open", path=path, mode="rb")
            data = bytearray()
            try:
                while len(data) < GUEST_BYTES:
                    part = ch.call("guest-file-read", handle=handle, count=1 << 20)
                    data += base64.b64decode(part.get("buf-b64", ""))
                    if part.get("eof"):
                        break
            finally:
                ch.call("guest-file-close", handle=handle)
        return bytes(data)
    except (OSError, RuntimeError, ValueError):
        return None


def guest_command(
    vm: Vm,
    command: str,
    detach: bool = False,
    user: str | None = None,
    cwd: str | None = None,
) -> tuple[str, list[str]]:
    """Build the guest binary and argument vector for QGA execution.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    if vm.os == "windows":
        prefix = f"$env:CI_HOME = 'C:\\Users\\{vm.user}'; "
        if cwd:
            prefix += f"Set-Location -LiteralPath '{cwd}'; "
        return "powershell.exe", ["-NoProfile", "-NonInteractive", "-Command", prefix + command]
    if cwd:
        command = f"cd {shlex.quote(cwd)} && {command}"
    if detach:
        command = f"{LINUX_SESSION} setsid -f sh -c {shlex.quote(command)} >/dev/null 2>&1"
    elif user == "ci":
        command = f"sudo -u ci env HOME=/home/ci sh -c {shlex.quote(command)}"
    return "/bin/sh", ["-c", command]


def guest_exec(
    vm: Vm,
    command: str,
    timeout: float | None = None,
    stream: bool = True,
    detach: bool = False,
    capture: bool = False,
    user: str | None = None,
    cwd: str | None = None,
) -> int | tuple[int, str]:
    """Execute a command in the guest via SSH (macOS) or QGA (Windows/Linux).

    While it runs, the guest agent stays free for others: a permanent machine's picture and input come through it too.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    if vm.os == "macos":
        if cwd:
            command = f"cd {shlex.quote(cwd)} && {command}"
        try:
            with vm.in_use():
                if capture:
                    code, output = ssh_output(vm, command, timeout)
                    return code, output.decode("utf-8", "replace")
                ssh = [*ssh_cmd(vm), command]
                return subprocess.run(ssh, check=False, timeout=timeout, **({} if stream else QUIET)).returncode
        except subprocess.TimeoutExpired:
            print(f"agent-vm: timed out after {timeout} s", file=sys.stderr)
            return (124, "") if capture else 124

    path, args = guest_command(vm, command, detach=detach, user=user, cwd=cwd)
    with vm.in_use():
        with qga(vm) as ch:
            pid = ch.call("guest-exec", path=path, arg=args, **{"capture-output": True})["pid"]
            status = ch.call("guest-exec-status", pid=pid)
        deadline = time.time() + timeout if timeout else math.inf
        while not status.get("exited") and time.time() < deadline:
            time.sleep(0.25)
            with qga(vm) as ch:
                status = ch.call("guest-exec-status", pid=pid)
        if not status.get("exited"):
            with qga(vm) as ch:
                if vm.os == "windows":
                    ch.call("guest-exec", path="taskkill.exe", arg=["/PID", str(pid), "/T", "/F"])
                else:
                    ch.call("guest-exec", path="/bin/sh", arg=["-c", f"pkill -9 -P {pid}; kill -9 {pid}"])
            print(f"agent-vm: timed out after {timeout} s; killed the command", file=sys.stderr)
            return (124, f"timed out after {timeout} s") if capture else 124

    out = base64.b64decode(status.get("out-data", ""))
    err = base64.b64decode(status.get("err-data", ""))
    if capture:
        combined = out + (b"\n" + err if out and err else err)
        return int(status.get("exitcode", 1)), combined.decode("utf-8", "replace")
    if stream:
        sys.stdout.buffer.write(out)
        sys.stderr.buffer.write(err)
    return int(status.get("exitcode", 1))


def desktop_exec(
    vm: Vm,
    command: str,
    detach: bool = False,
    timeout: float | None = None,
    capture: bool = False,
    cwd: str | None = None,
) -> int | tuple[int, str]:
    """Run a command as user `ci` inside the logged-in graphical desktop session.

    In Windows, what detached and failed ones left behind goes away after a day. The wait for one ends when its VM is gone, and
    after every silence that was a restart of Windows. A machine on another host may be silent for 2 minutes.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    if vm.os == "macos":
        if cwd:
            command = f"cd {shlex.quote(cwd)} && {command}"
        if detach:
            command = f"nohup sh -c {shlex.quote(command)} >/dev/null 2>&1 &"
        return guest_exec(vm, command, timeout=timeout, stream=not detach, capture=capture)

    if vm.os != "windows":
        if detach:
            return guest_exec(vm, command, detach=True, cwd=cwd)
        work = f"cd {shlex.quote(cwd)} && " if cwd else "cd ~ && "
        session = f"{LINUX_SESSION} sh -c {shlex.quote(work + command)}"
        return guest_exec(vm, session, timeout=timeout, capture=capture)

    job = f"vm-{time.time_ns()}"
    folder = f"C:\\ProgramData\\vm-desktop\\{job}"
    prepare = (
        f"New-Item -ItemType Directory -Force '{folder}' | Out-Null; "
        f"Get-ChildItem '{folder}\\..' | Where-Object LastWriteTime -lt (Get-Date).AddDays(-1) | "
        f"Remove-Item -Recurse -Force -ErrorAction SilentlyContinue"
    )
    guest_exec(vm, prepare, stream=False)
    start_dir = f"Set-Location -LiteralPath '{cwd}'" if cwd else "Set-Location $env:USERPROFILE"
    command_file = (
        f"{start_dir}\r\n{command}\r\n"
        f"if ($null -ne $LASTEXITCODE -and $LASTEXITCODE -ne 0) {{ exit $LASTEXITCODE }}\r\n"
        f"if (-not $?) {{ exit 1 }}\r\n"
    )
    runner = (
        f"Set-Content '{folder}\\pid' $PID\r\n"
        f"powershell.exe -NoProfile -ExecutionPolicy Bypass -File '{folder}\\command.ps1' *>&1 | "
        f"Out-File -Encoding utf8 '{folder}\\out.log'\r\n"
        f"Set-Content '{folder}\\exit' $LASTEXITCODE\r\n"
    )
    write_guest(vm, f"{folder}\\command.ps1", b"\xef\xbb\xbf" + command_file.encode())
    write_guest(vm, f"{folder}\\run.ps1", b"\xef\xbb\xbf" + runner.encode())
    register = (
        f"$a = New-ScheduledTaskAction -Execute 'conhost.exe' -Argument "
        f"'--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"{folder}\\run.ps1\"'; "
        f"$p = New-ScheduledTaskPrincipal -UserId '{vm.user}' -LogonType Interactive -RunLevel Highest; "
        f"$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit 0 -AllowStartIfOnBatteries; "
        f"Register-ScheduledTask -TaskName '{job}' -Action $a -Principal $p -Settings $s -Force | Out-Null; "
        f"Start-ScheduledTask -TaskName '{job}'; "
        f"for ($i = 0; $i -lt 200 -and -not (Test-Path '{folder}\\pid'); $i++) {{ Start-Sleep -Milliseconds 100 }}; "
        f"Unregister-ScheduledTask -TaskName '{job}' -Confirm:$false; "
        f"if (-not (Test-Path '{folder}\\pid')) {{ exit 1 }}"
    )
    if guest_exec(vm, register, stream=False) != 0:
        die(f"starting the desktop task failed; is {vm.user} signed in?")
    if detach:
        return (0, "") if capture else 0
    deadline = time.time() + timeout if timeout else None
    started, looked, heard = vm.started, time.monotonic(), time.monotonic()
    gone = f"{vm.name} stopped or was restarted while the command ran"
    lost = (
        f"if (-not (Get-Process -Id (Get-Content '{folder}\\pid') -ErrorAction SilentlyContinue | "
        f"Where-Object StartTime -lt (Get-Item '{folder}\\pid').LastWriteTime) -and "
        f"-not (Test-Path '{folder}\\exit')) {{ exit 3 }}"
    )
    with vm.in_use():
        while not (code_raw := read_guest(vm, f"{folder}\\exit")):
            if deadline and time.time() > deadline:
                pid = (read_guest(vm, f"{folder}\\pid") or b"").decode("utf-8-sig").strip()
                if pid:
                    guest_exec(vm, f"taskkill.exe /PID {pid} /T /F", stream=False)
                msg = f"timed out after {timeout} s; killed the command; log: {folder}\\out.log"
                print(f"agent-vm: {msg}", file=sys.stderr)
                return (124, msg) if capture else 124
            if time.monotonic() - looked > 10:
                looked = time.monotonic()
                if not vm.ssh and not vm.running_since(started):
                    die(gone)
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    if guest_ready(vm):
                        verdict = guest_exec(vm, lost, timeout=60, stream=False) if looked - heard > 15 else 0
                        if verdict == 3:
                            die(gone)
                        if verdict != 124:
                            heard = looked
                if vm.ssh and looked - heard > 120:
                    die(f"{vm.name} gives no answer, but the command may still run; log: {folder}\\out.log")
            time.sleep(1.0)
    output = (read_guest(vm, f"{folder}\\out.log") or b"").decode("utf-8-sig", "replace")
    guest_exec(vm, f"Remove-Item -Recurse -Force '{folder}'", stream=False)
    code = int(code_raw.decode("utf-8-sig").strip() or 1)
    if capture:
        return code, output
    sys.stdout.buffer.write(output.encode())
    return code


def copy_in(vm: Vm, src: str, dest: str) -> None:
    """Copy a local file or directory into the guest, creating parent folders automatically.

    @agent gemini-4-neon
    """
    src_path = Path(src).expanduser()
    if not src_path.exists():
        die(f"source does not exist: {src}")

    if src_path.is_dir():
        if vm.os == "macos":
            guest_exec(vm, f"mkdir -p {shlex.quote(dest)}", stream=False)
            subprocess.run([*scp_cmd(vm), "-r", f"{src_path}/.", f"ci@127.0.0.1:{dest}"], check=True)
            return
        with tempfile.NamedTemporaryFile(suffix=".tar", dir=vm.dir) as tmp:
            with tarfile.open(tmp.name, "w") as tf:
                for child in src_path.iterdir():
                    tf.add(child, arcname=child.name)
            remote_tar = f"C:\\Windows\\Temp\\avm-{time.time_ns()}.tar" if vm.os == "windows" else f"/tmp/avm-{time.time_ns()}.tar"
            copy_in(vm, tmp.name, remote_tar)
            if vm.os == "windows":
                cmd = (
                    f"New-Item -ItemType Directory -Force '{dest}' | Out-Null; "
                    f"tar -xf '{remote_tar}' -C '{dest}'; Remove-Item -Force '{remote_tar}'"
                )
            else:
                cmd = f"mkdir -p {shlex.quote(dest)} && tar -xf {shlex.quote(remote_tar)} -C {shlex.quote(dest)} && rm -f {shlex.quote(remote_tar)}"
            if guest_exec(vm, cmd, stream=False) != 0:
                die(f"extracting directory into {dest} failed")
        return

    if vm.os == "macos":
        parent = os.path.dirname(dest)
        if parent:
            guest_exec(vm, f"mkdir -p {shlex.quote(parent)}", stream=False)
        subprocess.run([*scp_cmd(vm), str(src_path), f"ci@127.0.0.1:{dest}"], check=True)
        return

    if vm.os == "windows":
        if "\\" in dest:
            parent = dest.rsplit("\\", 1)[0]
            guest_exec(vm, f"New-Item -ItemType Directory -Force '{parent}' | Out-Null", stream=False)
    else:
        parent = os.path.dirname(dest)
        if parent:
            guest_exec(vm, f"mkdir -p {shlex.quote(parent)}", stream=False)

    with qga(vm, timeout=30) as ch:
        handle = ch.call("guest-file-open", path=dest, mode="wb")
        try:
            with open(src_path, "rb") as f:
                while chunk := f.read(ch.piece):
                    ch.call("guest-file-write", handle=handle, **{"buf-b64": base64.b64encode(chunk).decode()})
                    ch.share()
        finally:
            ch.call("guest-file-close", handle=handle)


def copy_out(vm: Vm, src: str, dest: str) -> None:
    """Copy a file from the guest back to the host.

    @agent gemini-4-neon
    """
    dest_path = Path(dest).expanduser()
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    if vm.os == "macos":
        subprocess.run([*scp_cmd(vm), f"ci@127.0.0.1:{src}", str(dest_path)], check=True)
        return
    with qga(vm, timeout=30) as ch:
        handle = ch.call("guest-file-open", path=src, mode="rb")
        try:
            with open(dest_path, "wb") as f:
                while True:
                    part = ch.call("guest-file-read", handle=handle, count=ch.piece)
                    f.write(base64.b64decode(part.get("buf-b64", "")))
                    if part.get("eof"):
                        break
                    ch.share()
        finally:
            ch.call("guest-file-close", handle=handle)


def need_vm(name: str) -> Vm:
    """Resolve an existing, running VM or exit with a clear hint.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    vm = Vm(name)
    if not vm.state:
        die(f"no VM named {name}")
    if not vm.running():
        die(f"{name} is not running; start it with `agent-vm up {name}`")
    with vm.in_use():
        return vm


def format_view(vm: Vm) -> str:
    """Format web viewer, VNC, RDP, SSH, and shared folder details for a VM.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    if vm.external:
        return f"{vm.name} ({vm.os}): " + (f"run by {vm.unit}" if vm.unit else f"ssh {vm.ssh}")
    ports = vm.state["ports"]
    parts = [
        f"{vm.name} ({vm.os}): http://127.0.0.1:{ports['web']}/",
        f"vnc 127.0.0.1:{ports['vnc']}",
    ]
    if "rdp" in ports:
        parts.append(f"rdp 127.0.0.1:{ports['rdp']} (ci / ci)")
    parts.append(f"ssh -i {ssh_key()} -p {ports['ssh']} ci@127.0.0.1")
    parts.append(f"shared {vm.shared_dir}")
    return "  ".join(parts)


def discard(name: str) -> None:
    """Delete a throwaway VM that does not run, unless something works on it right now.

    @agent claude-opus-5-6
    """
    if not Vm(name).running():
        with contextlib.suppress(SystemExit), Vm(name).changing():
            vm = Vm(name)
            if vm.disposable and not vm.running():
                remove_container(vm)
                vm.delete()


def sweep_stopped(unused: float = 0) -> None:
    """Clean up stopped throwaway VM directories, and screenshots that are a day old and whose VM is gone.

    They outlive their VM because `agent-vm run --shots` deletes it before anybody can look at them. A VM that was in use less
    than `unused` seconds ago stays, for its container's log or a snapshot.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    for state in runs_dir().glob("*/state.json"):
        with contextlib.suppress(OSError, ValueError):
            vm = Vm(state.parent.name)
            if vm.disposable and (not unused or time.time() - vm.last_used() > unused):
                discard(vm.name)
    for folder in shots_dir().glob("*/"):
        if not (runs_dir() / folder.name).exists():
            with contextlib.suppress(OSError):
                for shot in folder.glob("[0-9]" * 6 + "-" + "[0-9]" * 4 + "-*.png"):
                    if time.time() - shot.stat().st_mtime > 24 * 3600:
                        shot.unlink()
                folder.rmdir()


def up_vm(
    name: str,
    os_name: str | None = None,
    keep: bool = False,
    fresh: bool = False,
    ram: str | None = None,
    cpus: str | None = None,
    ttl: float = 8.0,
    wait: float = 15.0,
    from_snapshot: str | None = None,
    gpu: bool | None = None,
) -> Vm:
    """Boot a VM from a golden image or saved snapshot and wait until its guest agent responds.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    vm = Vm(name)
    if vm.ssh:
        try:
            with qga(vm) as ch:
                ch.call("guest-ping")
        except (OSError, RuntimeError, ValueError) as error:
            die(f"{name} does not answer; if it is off, start it on its own host. {error}")
    if vm.ssh or vm.running():
        die(f"{name} is already running; inspect with `agent-vm view {name}`")
    if vm.unit:
        if fresh or from_snapshot:
            die(f"{name} is run by {vm.unit} and keeps its own disk")
        if not vm.state.get("ram"):
            die(f'add how much memory {vm.unit} takes to {vm.dir / "state.json"}, such as "ram": "16G"')
        with starting():
            ensure_memory(name, vm.state["ram"], gpu=True)
            started = systemctl("start", vm.unit)
        if started.returncode != 0:
            die(f"starting {vm.unit} failed: {started.stderr.strip()}")
        wait_ready(vm, wait)
        return vm

    source_dir: Path | None = None
    meta: dict[str, Any] = {}

    if from_snapshot:
        snap = snapshots_dir() / path_segment(from_snapshot)
        meta_path = snap / "snapshot.json"
        if not meta_path.exists():
            die(f"no snapshot named {from_snapshot!r}; run `agent-vm list` to see available snapshots")
        meta = json.loads(meta_path.read_text())
        os_name = meta["os"]
        source_dir = snap / "storage"
    else:
        os_name = os_name or vm.state.get("os")
        if not os_name:
            die("pass --os windows|linux|macos (or --from <snapshot>)")
        golden = golden_dir() / os_name
        meta_path = golden / "golden.json"
        if not meta_path.exists():
            die(f"no golden {os_name} image in {golden}; run `agent-vm build {os_name}` first")
        meta = json.loads(meta_path.read_text())
        source_dir = golden

    keep_flag = keep or vm.state.get("keep", False)
    ram = ram or meta["ram"]
    ensure_memory(name, ram, uses_gpu(os_name, gpu))
    with vm.changing():
        if vm.running():
            die(f"{name} is already running; inspect with `agent-vm view {name}`")
        nocow_dir(vm.dir)
        vm.state.update({"os": os_name, "keep": keep_flag})
        if from_snapshot:
            vm.state["from_snapshot"] = from_snapshot
        vm.save()
        if not (vm.dir / "storage").exists() or not keep_flag or fresh or from_snapshot:
            clone_dir(source_dir, vm.dir / "storage")
        start_vm(
            vm,
            os_name,
            ram,
            cpus or meta["cpus"],
            meta["disk"],
            None if keep_flag else ttl,
            gpu=gpu,
        )
    wait_ready(vm, wait)
    return vm


def power_off(vm: Vm, hurry: Callable[[], bool] = lambda: False) -> None:
    """Shut a VM's guest down, or give up after two minutes or as soon as there is a `hurry`.

    The guest is asked from inside, because a Linux desktop answers the power button with a question nobody clicks: by
    its agent, or over SSH where it has none or a long command occupies it. The button comes last.

    @agent claude-opus-5-6
    """
    if not vm.running():
        return
    agent = None
    if vm.os != "macos":
        with contextlib.suppress(OSError, RuntimeError, ValueError):
            agent = qga(vm, timeout=5, patience=2)
            agent.sock.sendall(b'{"execute": "guest-shutdown"}\n')
    if agent is None and not hurry():
        ask = [*ssh_cmd(vm), OS_SPECS[vm.os]["off"]]
        with contextlib.suppress(subprocess.TimeoutExpired):
            subprocess.run(ask, check=False, timeout=15, **QUIET)
        run_runtime("kill", "--signal", "TERM", vm.container, capture_output=True)
    try:
        deadline = time.monotonic() + 120
        while vm.running() and time.monotonic() < deadline and not hurry():
            time.sleep(0.5)
    finally:
        if agent is not None:
            agent.close()


def down_vm(name: str, keep: bool = False, hurry: Callable[[], bool] = lambda: False, delete: bool = False) -> None:
    """Stop a VM and delete its disk unless it was marked persistent, which `keep` does and `delete` overrules.

    Throwaway VMs stop immediately since their disk is discarded; kept VMs get a graceful shutdown unless in a `hurry`.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    vm = Vm(name)
    if vm.ssh:
        die(f"{name} runs on another host; stop it there")
    if delete and not vm.state:
        die(f"no VM named {name}")
    if vm.unit:
        if delete:
            die(f"{name} is run by {vm.unit} and keeps its own disk")
        systemctl("stop", vm.unit)
        return
    with vm.changing():
        if vm.state and (keep or vm.state.get("keep")) and not delete:
            if not vm.state.get("keep"):
                vm.state["keep"] = True
                vm.save()
            power_off(vm, hurry)
            remove_container(vm)
        else:
            remove_container(vm)
            vm.delete()


def snapshot_save(name: str, tag: str, restart: bool = True, wait: float = 15.0) -> Path:
    """Save a copy-on-write disk checkpoint of a VM for fast multi-case test resets.

    The VM is marked as kept while it is off, so it survives when this is interrupted or it does not start again.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    vm = Vm(name)
    if not vm.state or not (vm.dir / "storage").exists():
        die(f"no VM disk found for {name}")
    kept = vm.state.get("keep", False)
    target = snapshots_dir() / path_segment(tag)
    part = target.with_name(f"{tag}.part")
    with vm.in_use(), vm.changing():
        was_running = vm.running()
        if was_running:
            vm.state["keep"] = True
            vm.save()
            power_off(vm)
            remove_container(vm)
        try:
            nocow_dir(target.parent)
            shutil.rmtree(part, ignore_errors=True)
            clone_dir(vm.dir / "storage", part / "storage")
            meta = {
                "tag": tag,
                "os": vm.os,
                "ram": vm.state["ram"],
                "cpus": vm.state["cpus"],
                "disk": vm.state["disk"],
                "source": name,
                "created": time.strftime("%Y-%m-%d %H:%M"),
            }
            (part / "snapshot.json").write_text(json.dumps(meta, indent=2))
            shutil.rmtree(target, ignore_errors=True)
            part.rename(target)
        finally:
            shutil.rmtree(part, ignore_errors=True)
            if was_running and restart:
                start_vm(
                    vm,
                    vm.os,
                    vm.state["ram"],
                    vm.state["cpus"],
                    vm.state["disk"],
                    None if kept else 8.0,
                    gpu=vm.state.get("gpu"),
                )
                vm.state["keep"] = kept
                vm.save()
    if was_running and restart:
        wait_ready(vm, wait)
    return target


def snapshot_restore(name: str, tag: str, wait: float = 15.0) -> Vm:
    """Reset an existing VM's disk back to a saved checkpoint and boot it.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    snap = snapshots_dir() / path_segment(tag)
    meta_path = snap / "snapshot.json"
    if not meta_path.exists():
        die(f"no snapshot named {tag!r}")
    meta = json.loads(meta_path.read_text())
    vm = Vm(name)
    if vm.external:
        die(f"{name} is run by {vm.unit or vm.ssh} and keeps its own disk")
    with vm.in_use(), vm.changing():
        remove_container(vm)
        nocow_dir(vm.dir)
        clone_dir(snap / "storage", vm.dir / "storage")
        start_vm(
            vm,
            meta["os"],
            vm.state.get("ram", meta["ram"]),
            vm.state.get("cpus", meta["cpus"]),
            meta["disk"],
            None if vm.state.get("keep") else 8.0,
            gpu=vm.state.get("gpu"),
        )
    wait_ready(vm, wait)
    return vm


def snapshot_delete(tag: str) -> None:
    """Delete a saved VM checkpoint.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    snap = snapshots_dir() / path_segment(tag)
    if not snap.exists():
        die(f"no snapshot named {tag!r}")
    shutil.rmtree(snap)


def list_state() -> str:
    """Format a summary of golden images, snapshots, and VMs.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    lines: list[str] = []
    for golden in sorted(golden_dir().glob("*/golden.json")):
        meta = json.loads(golden.read_text())
        profile = f" ({meta['profile']})" if meta.get("profile") else ""
        lines.append(f"golden   {meta['os']:12} built {meta['built']}{profile}")
    for snap in sorted(snapshots_dir().glob("*/snapshot.json")):
        meta = json.loads(snap.read_text())
        lines.append(f"snapshot {meta['tag']:12} {meta['os']:8} created {meta['created']} (from {meta.get('source', '?')})")
    for state in sorted(runs_dir().glob("*/state.json")):
        vm = Vm(state.parent.name)
        if not vm.state:
            continue
        status = "running" if vm.running() else "stopped"
        kept = "  kept" if vm.state.get("keep") else ""
        lines.append(f"vm       {vm.name:12} {vm.os:8} {status}{kept}")
    return "\n".join(lines) or "no golden images, snapshots, or VMs yet; run `agent-vm doctor`"


def linux_seed(storage: Path) -> Path:
    """Prepare the Ubuntu 24.04 cloud-init seed ISO and qcow2 disk.

    @agent gemini-4-neon
    """
    image = download(UBUNTU_IMAGE, cache_dir() / "linux" / "noble-server-cloudimg-amd64.img")
    shutil.copyfile(image, storage / "data.qcow2")
    seed = nocow_dir(storage.parent / "seed")
    key = Path(f"{ssh_key()}.pub").read_text().strip()
    (seed / "user-data").write_text(LINUX_USER_DATA.replace("{key}", json.dumps(key)))
    (seed / "meta-data").write_text("instance-id: ci-linux\nlocal-hostname: ci-linux\n")
    made = run_runtime(
        "run",
        "--rm",
        "-v",
        f"{seed}:/seed",
        "--entrypoint",
        "genisoimage",
        OS_SPECS["linux"]["image"],
        "-quiet",
        "-output",
        "/seed/seed.iso",
        "-volid",
        "cidata",
        "-joliet",
        "-rock",
        "/seed/user-data",
        "/seed/meta-data",
    )
    if made.returncode != 0:
        die("building the cloud-init seed failed")
    return seed / "seed.iso"


def build_windows_oem(oem: Path, profile: str = "dev") -> None:
    """Assemble the Windows /oem unattended payload directory, auto-downloading missing files.

    @agent gemini-4-neon
    """
    from .setup import ensure_windows_payloads

    ensure_windows_payloads(profile=profile)
    payloads = cache_dir() / "windows"
    shutil.rmtree(oem, ignore_errors=True)
    oem.mkdir(parents=True, exist_ok=True)
    base_files = ("qemu-ga-x86_64.msi", "openssh-win64.msi")
    dev_files = ("temurin25.msi", "git-64-bit.exe", "vc_redist.x64.exe")
    wanted = base_files + (dev_files if profile == "dev" else ())
    for name in wanted:
        src = payloads / name
        if not src.exists():
            die(f"missing Windows payload: {src}")
        shutil.copy(src, oem / name)
    if profile == "dev" and (cache_dir() / "mesa" / "systemwidedeploy.cmd").exists():
        shutil.copytree(cache_dir() / "mesa", oem / "mesa", ignore=shutil.ignore_patterns("*.7z", "x86"))
    shutil.copy(f"{ssh_key()}.pub", oem / "authorized_keys")
    script = WINDOWS_INSTALL_BASE + (WINDOWS_INSTALL_DEV_EXTRAS if profile == "dev" else "") + "echo done> C:\\OEM\\done.txt\n"
    (oem / "install.bat").write_text(script.replace("\n", "\r\n"))


def finish_golden(vm: Vm, os_name: str, profile: str | None = None) -> Path:
    """Stop a build VM and promote its storage directory to the golden image.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    target = golden_dir() / os_name
    with vm.changing():
        power_off(vm)
        remove_container(vm)
        shutil.rmtree(target, ignore_errors=True)
        nocow_dir(target.parent)
        os.rename(vm.dir / "storage", target)
        meta: dict[str, Any] = {
            "os": os_name,
            "ram": vm.state["ram"],
            "cpus": vm.state["cpus"],
            "disk": vm.state["disk"],
            "built": time.strftime("%Y-%m-%d %H:%M"),
        }
        if profile:
            meta["profile"] = profile
        (target / "golden.json").write_text(json.dumps(meta, indent=2))
        vm.delete()
    return target


def build_vm(
    os_name: str,
    force: bool = False,
    ram: str | None = None,
    cpus: str | None = None,
    disk: str | None = None,
    timeout: int = 120,
    profile: str = "dev",
) -> Path | None:
    """Build a golden VM image for windows, linux, or macos.

    @agent gemini-4-neon
    @agent claude-opus-5-6
    """
    target = golden_dir() / os_name
    if (target / "golden.json").exists() and not force:
        die(f"{target} already exists; pass --force to rebuild")
    vm = Vm(f"build-{os_name}")
    spec = OS_SPECS[os_name]
    extra_args: list[str] = []
    extra_env: dict[str, str] = {}
    marker: str | None = None
    with vm.changing():
        remove_container(vm)
        vm.delete()
    with vm.changing():
        storage = nocow_dir(vm.dir / "storage")
        if os_name == "windows":
            build_windows_oem(vm.dir / "oem", profile=profile)
            extra_args = ["-v", f"{vm.dir / 'oem'}:/oem"]
            iso = cache_dir() / "windows-win11x64.iso"
            if iso.exists():
                extra_args += ["-v", f"{iso}:/custom.iso:ro"]
            marker = r"C:\OEM\done.txt"
        elif os_name == "linux":
            seed = linux_seed(storage)
            extra_args = ["-v", f"{seed}:/seed.iso:ro"]
            extra_env = {"ARGUMENTS": "-drive file=/seed.iso,if=virtio,format=raw,readonly=on"}
            marker = "/var/lib/ci-ready"

        resolved_ram = "8G" if os_name == "macos" else (ram or spec["ram"])
        start_vm(vm, os_name, resolved_ram, cpus or spec["cpus"], disk or spec["disk"], None, extra_env, extra_args)
    print(f"agent-vm: building {os_name}; watch at http://127.0.0.1:{vm.state['ports']['web']}/", flush=True)
    if os_name == "macos":
        print(
            "agent-vm: macOS requires interactive install (Apple EULA applies only to Apple hardware).\n"
            "  1. Open the web viewer above or drive `build-macos` via agent-vm.\n"
            "  2. Disk Utility -> erase VirtIO disk as APFS, Reinstall macOS.\n"
            "  3. Create user `ci` / `cici`, enable SSH (`launchctl bootstrap system /System/Library/LaunchDaemons/ssh.plist`),\n"
            "     install ~/.ssh/authorized_keys from ~/.local/share/agent-vm/id_ed25519.pub, and enable autologin.\n"
            "  4. Run `agent-vm finish macos`."
        )
        return None
    wait_ready(vm, timeout, marker)
    if os_name == "linux":
        wait_ready(vm, 30)
    return finish_golden(vm, os_name, profile=profile if os_name == "windows" else None)
