"""Memory and time limits that keep VMs from running their host out of memory."""

from __future__ import annotations

import re
from typing import NamedTuple

GIB = 1 << 30


class Running(NamedTuple):
    """A running VM: how many seconds ago it started and was last used, and how many hours it may run.

    A `kept` one has a disk that outlives it, so it only shuts down.

    @agent claude-opus-5-6
    """

    name: str
    age: float
    unused: float
    hours: float
    kept: bool = False


def ram_bytes(size: str) -> int:
    """Bytes of a RAM size as the VM images read it: `8G`, `512M`, or a bare number, GiB below 130 and MiB above.

    @agent claude-opus-5-6
    """
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([MGT]?)B?", str(size).strip().upper())
    if not match:
        raise ValueError(f"{size!r} is not a RAM size such as 8G")
    number = float(match[1])
    unit = match[2] or ("G" if number < 130 else "M")
    return int(number * {"M": 1 << 20, "G": GIB, "T": 1 << 40}[unit])


def container_memory(ram: str, gpu: bool) -> int:
    """Hard cap in bytes for a VM's container: the guest's RAM plus what QEMU itself needs, more with a virtual GPU.

    @agent claude-opus-5-6
    """
    return ram_bytes(ram) + (2 if gpu else 1) * GIB


def usage_bytes(usage: str) -> int:
    """Bytes in use from the `MemUsage` column of `docker stats` (`6.1GiB / 7GiB`) or `podman stats` (`6.5GB / 8.6GB`).

    Docker writes `-- / --` for a container that just went away.

    @agent claude-opus-5-6
    """
    if usage.startswith("--"):
        return 0
    match = re.match(r"([\d.]+)\s*([KMGT]?)(I?)B", usage.strip().upper())
    if not match:
        raise ValueError(f"cannot read the memory usage {usage!r}")
    return int(float(match[1]) * (1024 if match[3] else 1000) ** " KMGT".index(match[2] or " "))


def reserve(total: int) -> int:
    """Memory VMs always leave to their host: 5 percent of it, at least 2 GiB.

    @agent claude-opus-5-6
    """
    return max(2 * GIB, total // 20)


def refusal(name: str, needed: int, available: int, total: int, promised: int) -> str | None:
    """Why VM `name` may not start, or None when it fits.

    `needed` is its container's hard cap and `promised` what running VMs were granted but do not use yet, which still
    counts as `available` on the host.

    @agent claude-opus-5-6
    """
    if available - promised >= needed + reserve(total):
        return None
    text = (
        f"not enough free memory to start {name}: it can use up to {needed / GIB:.1f} GiB and the host keeps "
        f"{reserve(total) / GIB:.1f} GiB for itself, but only {available / GIB:.1f} GiB is free"
    )
    return text + (f", {promised / GIB:.1f} GiB of it promised to running VMs" if promised else "")


def disk_refusal(needed: int, free: int) -> str | None:
    """Why a disk of `needed` bytes may not be copied, or None when 10 GiB stay free for what its VM will write.

    @agent claude-opus-5-6
    """
    if free >= needed + 10 * GIB:
        return None
    return (
        f"not enough free disk space: the VM's disk takes {needed / GIB:.1f} GiB and needs 10.0 GiB more to run, "
        f"but only {free / GIB:.1f} GiB is free"
    )


def low_memory(available: int, total: int, falling: int = 0) -> str | None:
    """Why a VM has to stop right now, or None while at least half the reserve is free.

    `falling` is what the host lost in the last half second. Below the full reserve that counts as going on for the 1.5
    seconds a stop can take. Above it, the VMs may only be taking what they were promised, which never touches the reserve.

    @agent claude-opus-5-6
    """
    expected = available - 3 * falling if available < reserve(total) else available
    if expected >= reserve(total) // 2:
        return None
    return f"stopped because its host ran low on memory ({available / GIB:.1f} GiB free)"


def out_of_memory(available: int, total: int) -> bool:
    """Tell whether so little memory is left that a VM cannot get the time to shut down cleanly.

    @agent claude-opus-5-6
    """
    return available < reserve(total) // 4


def overdue(vm: Running) -> str | None:
    """Why a VM is over its time, or None: its hours are up, or nothing used it for 30 minutes, 2 hours for a kept one.

    @agent claude-opus-5-6
    """
    if vm.age >= vm.hours * 3600:
        return f"stopped at its limit of {vm.hours:g} hours"
    if vm.unused >= (7200 if vm.kept else 1800):
        return f"stopped after {'2 hours' if vm.kept else '30 minutes'} without use"
    return None


def due(vms: list[Running], low: str | None) -> dict[str, str]:
    """Which VMs have to stop now and why.

    While memory runs `low` that is only the newest, a kept one after all others, else every VM over its time.

    @agent claude-opus-5-6
    """
    if low and vms:
        return {min(vms, key=lambda vm: (vm.kept, vm.age)).name: low}
    return {vm.name: reason for vm in vms if (reason := overdue(vm))}
