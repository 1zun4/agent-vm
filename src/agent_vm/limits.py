"""Memory and time limits that keep VMs from running their host out of memory."""

from __future__ import annotations

import re
from typing import NamedTuple

GIB = 1 << 30


class Disposable(NamedTuple):
    """A running disposable VM: when it started, when it was last used, and the hours it was given.

    @agent claude-opus-5-6
    """

    name: str
    started: float
    used: float
    hours: float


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

    @agent claude-opus-5-6
    """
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


def low_memory(available: int, total: int) -> str | None:
    """Why a disposable VM has to stop right now, or None while at least half the reserve is free.

    @agent claude-opus-5-6
    """
    if available >= reserve(total) // 2:
        return None
    return f"stopped because its host ran low on memory ({available / GIB:.1f} GiB free)"


def overdue(vm: Disposable, now: float) -> str | None:
    """Why a disposable VM is over its time, or None: 30 minutes unused, or its hours are up, at most 8.

    @agent claude-opus-5-6
    """
    hours = min(vm.hours, 8)
    if now - vm.started >= hours * 3600:
        return f"stopped at its limit of {hours:g} hours"
    if now - vm.used >= 1800:
        return "stopped after 30 minutes without use"
    return None


def due(vms: list[Disposable], available: int, total: int, now: float) -> dict[str, str]:
    """Which disposable VMs have to stop now and why: only the newest while memory runs low, else all over their time.

    @agent claude-opus-5-6
    """
    low = low_memory(available, total)
    if low and vms:
        return {max(vms, key=lambda vm: vm.started).name: low}
    return {vm.name: reason for vm in vms if (reason := overdue(vm, now))}
