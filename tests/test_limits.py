"""Tests for the limits that keep VMs from running their host out of memory, with made-up numbers."""

from __future__ import annotations

import math

import pytest

from agent_vm import limits
from agent_vm.limits import GIB, Running


@pytest.mark.parametrize(
    ("size", "expected"),
    [("8G", 8 * GIB), ("2.5g", 5 * GIB // 2), ("512M", GIB // 2), ("8GB", 8 * GIB), ("8", 8 * GIB), ("4096", 4 * GIB)],
)
def test_ram_sizes_read_like_the_vm_images_read_them(size: str, expected: int) -> None:
    """Verify every way to write a RAM size gives the bytes the guest gets.

    @agent claude-opus-5-6
    """
    assert limits.ram_bytes(size) == expected


def test_a_ram_size_without_a_number_is_refused() -> None:
    """Verify sizes that depend on free memory cannot slip past the check.

    @agent claude-opus-5-6
    """
    for size in ("max", "half", ""):
        with pytest.raises(ValueError, match="not a RAM size"):
            limits.ram_bytes(size)


def test_memory_usage_of_docker_and_podman() -> None:
    """Verify both runtimes' `stats` columns turn into bytes.

    @agent claude-opus-5-6
    """
    assert limits.usage_bytes("1.5GiB / 7GiB") == 3 * GIB // 2
    assert limits.usage_bytes("512MiB / 4GiB") == GIB // 2
    assert limits.usage_bytes("5.4GB / 8.59GB") == 5_400_000_000
    assert limits.usage_bytes("812kB / 4.295GB") == 812_000
    assert limits.usage_bytes("0B / 0B") == 0
    assert limits.usage_bytes("-- / --") == 0


def test_the_host_keeps_five_percent_but_at_least_two_gib() -> None:
    """Verify the reserve on small and large hosts.

    @agent claude-opus-5-6
    """
    assert limits.reserve(16 * GIB) == 2 * GIB
    assert limits.reserve(200 * GIB) == 10 * GIB


def test_a_vm_starts_only_when_its_whole_cap_and_the_reserve_fit() -> None:
    """Verify the boundary, and that memory other VMs may still take does not count as free.

    @agent claude-opus-5-6
    """
    cap = limits.container_memory("8G", gpu=False)
    assert cap == 9 * GIB
    assert limits.container_memory("8G", gpu=True) == 10 * GIB
    assert limits.refusal("win-1", cap, available=11 * GIB, total=32 * GIB, promised=0) is None
    assert limits.refusal("win-1", cap, available=11 * GIB - 1, total=32 * GIB, promised=0)
    assert limits.refusal("win-1", cap, available=16 * GIB, total=32 * GIB, promised=5 * GIB) is None

    refused = limits.refusal("win-1", cap, available=16 * GIB, total=32 * GIB, promised=6 * GIB)
    assert refused == (
        "not enough free memory to start win-1: it can use up to 9.0 GiB and the host keeps 2.0 GiB for itself, "
        "but only 16.0 GiB is free, 6.0 GiB of it promised to running VMs"
    )


def test_a_disk_is_copied_only_when_the_vm_can_write_to_it() -> None:
    """Verify 10 GiB have to stay free next to the copy.

    @agent claude-opus-5-6
    """
    assert limits.disk_refusal(12 * GIB, free=22 * GIB) is None
    assert limits.disk_refusal(12 * GIB, free=22 * GIB - 1) == (
        "not enough free disk space: the VM's disk takes 12.0 GiB and needs 10.0 GiB more to run, but only 22.0 GiB is free"
    )


def test_memory_is_low_below_half_the_reserve_or_when_it_falls_there() -> None:
    """Verify the boundary, that a fast fall counts for the next 1.5 seconds, and that a VM filling its RAM is no alarm.

    @agent claude-opus-5-6
    """
    assert limits.low_memory(GIB, 32 * GIB) is None
    assert limits.low_memory(GIB - 1, 32 * GIB) == "stopped because its host ran low on memory (1.0 GiB free)"
    assert limits.low_memory(3 * GIB // 2, 32 * GIB, falling=GIB // 8) is None
    assert limits.low_memory(3 * GIB // 2, 32 * GIB, falling=GIB // 4) == "stopped because its host ran low on memory (1.5 GiB free)"
    assert limits.low_memory(2 * GIB, 32 * GIB, falling=4 * GIB) is None
    assert not limits.out_of_memory(GIB // 2, 32 * GIB)
    assert limits.out_of_memory(GIB // 2 - 1, 32 * GIB)


def test_low_memory_takes_the_newest_vm_first_and_kept_ones_last() -> None:
    """Verify one VM stops at a time, whatever its age.

    @agent claude-opus-5-6
    """
    old, new = Running("old", 7200, 7200, 8), Running("new", 60, 0, 8)
    kept = Running("kept", 5, 0, math.inf, kept=True)
    assert limits.due([old, new, kept], "low") == {"new": "low"}
    assert limits.due([old, kept], "low") == {"old": "low"}
    assert limits.due([kept, Running("older", 9, 0, math.inf, kept=True)], "low") == {"kept": "low"}
    assert limits.due([], "low") == {}
    assert limits.due([new, kept], None) == {}


def test_unused_and_old_vms_are_due() -> None:
    """Verify the 30 minutes and hours of a disposable VM, and that a kept one only has its 2 unused hours.

    @agent claude-opus-5-6
    """

    def vm(age: float, unused: float, hours: float = 8, kept: bool = False) -> list[Running]:
        return [Running("vm", age * 3600, unused * 60, hours, kept)]

    assert limits.due(vm(age=7.9, unused=29), None) == {}
    assert limits.due(vm(age=1, unused=30), None) == {"vm": "stopped after 30 minutes without use"}
    assert limits.due(vm(age=8, unused=0), None) == {"vm": "stopped at its limit of 8 hours"}
    assert limits.due(vm(age=1.5, unused=0, hours=1.5), None) == {"vm": "stopped at its limit of 1.5 hours"}
    assert limits.due(vm(age=100, unused=119, hours=math.inf, kept=True), None) == {}
    assert limits.due(vm(age=100, unused=120, hours=math.inf, kept=True), None) == {"vm": "stopped after 2 hours without use"}
