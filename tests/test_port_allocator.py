"""Tests for PortAllocator"""
import threading
import time
from backend.core.port_allocator import PortAllocator, PortExhaustedError, PF_BASE_PORT, PF_MAX_PORT


def test_acquire_and_release():
    alloc = PortAllocator(PF_BASE_PORT, PF_BASE_PORT + 99)
    p1 = alloc.acquire()
    assert PF_BASE_PORT <= p1 <= PF_BASE_PORT + 99
    assert alloc.in_use == 1
    assert alloc.available == 99

    p2 = alloc.acquire()
    assert p2 != p1
    assert alloc.in_use == 2

    alloc.release(p1)
    assert alloc.in_use == 1

    alloc.release(p2)
    assert alloc.in_use == 0


def test_idempotent_release():
    alloc = PortAllocator(PF_BASE_PORT, PF_BASE_PORT + 10)
    p = alloc.acquire()
    alloc.release(p)
    alloc.release(p)  # should not raise
    alloc.release(p + 999)  # releasing unallocated port should be safe


def test_exhaustion():
    alloc = PortAllocator(40000, 40002)  # only 3 ports
    alloc.acquire()
    alloc.acquire()
    alloc.acquire()
    try:
        alloc.acquire()
        assert False, "Should have raised PortExhaustedError"
    except PortExhaustedError:
        pass


def test_concurrent_safety():
    alloc = PortAllocator(PF_BASE_PORT, PF_BASE_PORT + 49)
    acquired = []
    errors = []

    def worker():
        try:
            p = alloc.acquire()
            acquired.append(p)
            time.sleep(0.01)
            alloc.release(p)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)

    assert len(errors) == 0, f"Concurrent errors: {errors}"
    assert alloc.in_use == 0, f"Leaked {alloc.in_use} ports"


def test_stats():
    alloc = PortAllocator(40000, 40004)
    stats = alloc.stats()
    assert stats["base"] == 40000
    assert stats["max"] == 40004
    assert stats["in_use"] == 0
    assert stats["available"] == 5
    assert stats["capacity"] == 5

    alloc.acquire()
    stats = alloc.stats()
    assert stats["in_use"] == 1
    assert stats["available"] == 4


def test_reset():
    alloc = PortAllocator(40000, 40004)
    alloc.acquire()
    alloc.acquire()
    assert alloc.in_use == 2
    alloc.reset()
    assert alloc.in_use == 0
    assert alloc.available == 5


def test_is_allocated():
    alloc = PortAllocator(40000, 40004)
    p = alloc.acquire()
    assert alloc.is_allocated(p)
    assert not alloc.is_allocated(99999)
    alloc.release(p)
    assert not alloc.is_allocated(p)


def test_acquire_skips_port_already_listening_on_host():
    """A port held by an unrelated host process (another kubectl port-forward,
    a previous server instance, anything) must never be handed out."""
    import socket
    alloc = PortAllocator(41000, 41002)  # 3 candidate ports

    holdout = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holdout.bind(("127.0.0.1", 41000))
    holdout.listen(1)
    try:
        first = alloc.acquire()
        assert first != 41000, "allocator handed out a port another process is listening on"
        second = alloc.acquire()
        assert {first, second} == {41001, 41002}, (first, second)
        try:
            alloc.acquire()
            assert False, "only two ports are truly free; third acquire must exhaust"
        except PortExhaustedError:
            pass
    finally:
        holdout.close()


def test_exhaustion_counts_only_ports_bindable_on_host():
    import socket
    alloc = PortAllocator(41100, 41101)
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("0.0.0.0", 41100))
    blocker.listen(1)
    try:
        p = alloc.acquire()
        assert p == 41101
        try:
            alloc.acquire()
            assert False, "41100 is taken on the host; must exhaust, not re-issue it"
        except PortExhaustedError:
            pass
    finally:
        blocker.close()


def test_acquire_starts_from_base_port_not_base_modulo_offset():
    """Regression: counter was seeded with count(base_port), so the start cursor was
    base + (base % range) == 32512 for the default 32000-32767 range, skipping the
    first 512 ports forever and landing on whatever external process held them."""
    import socket
    base, top = 41200, 41967  # same 768-wide range shape as the default; must not be touched by host processes
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.bind(("127.0.0.1", base))  # raises (test errors) only if the host genuinely holds base
    probe.close()
    alloc = PortAllocator(base, top)
    assert alloc.acquire() == base
    assert alloc.acquire() == base + 1
    alloc.reset()
    assert alloc.acquire() == base
