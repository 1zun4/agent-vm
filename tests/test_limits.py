"""Tests for the limits that keep VMs from running their host out of memory, with made-up numbers."""

from __future__ import annotations

import pytest

from agent_vm import limits
from agent_vm.limits import GIB, Disposable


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


def test_low_memory_takes_the_newest_vm_first_and_then_the_next() -> None:
    """Verify one VM stops at a time, newest first, only below half the reserve, whatever its age.

    @agent claude-opus-5-6
    """
    now = 100_000.0
    old, new = Disposable("old", now - 7200, now - 7200, 8), Disposable("new", now - 60, now, 8)
    half = 1 * GIB
    assert limits.due([old, new], half - 1, 32 * GIB, now) == {
        "new": "stopped because its host ran low on memory (1.0 GiB free)"
    }
    assert list(limits.due([old], half - 1, 32 * GIB, now)) == ["old"]
    assert limits.due([], half - 1, 32 * GIB, now) == {}
    assert limits.due([new], half, 32 * GIB, now) == {}


def test_unused_and_old_vms_are_due() -> None:
    """Verify the 30 minute and 8 hour limits, and that a longer or shorter life asked for at the start is respected.

    @agent claude-opus-5-6
    """
    now = 100_000.0
    plenty = (20 * GIB, 32 * GIB, now)

    def vm(age: float, unused: float, hours: float = 8) -> Disposable:
        return Disposable("vm", now - age * 3600, now - unused * 60, hours)

    assert limits.due([vm(age=7.9, unused=29)], *plenty) == {}
    assert limits.due([vm(age=1, unused=30)], *plenty) == {"vm": "stopped after 30 minutes without use"}
    assert limits.due([vm(age=8, unused=0)], *plenty) == {"vm": "stopped at its limit of 8 hours"}
    assert limits.due([vm(age=8, unused=0, hours=24)], *plenty) == {"vm": "stopped at its limit of 8 hours"}
    assert limits.due([vm(age=1.5, unused=0, hours=1.5)], *plenty) == {"vm": "stopped at its limit of 1.5 hours"}
