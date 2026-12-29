"""Keeps the server under Render's 512 MB (it was killed in the middle of the 07:00 round on 29 Dec 2026). Only does something on Linux."""
import ctypes
import gc
import sys


def tune():
    """glibc keeps freed memory by default: a heap per thread, and big arrays inside them. Few heaps, and big arrays go straight back."""
    if not sys.platform.startswith("linux"):
        return
    try:
        libc = ctypes.CDLL("libc.so.6")
        libc.mallopt(-8, 2)                 # M_ARENA_MAX
        libc.mallopt(-3, 1 << 20)           # M_MMAP_THRESHOLD: arrays over 1 MB
    except (OSError, AttributeError):
        pass


def trim():
    gc.collect()
    if sys.platform.startswith("linux"):
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except (OSError, AttributeError):
            pass


def report():
    """'memory 230 MB, highest since start 340 MB', or '' where the system does not say."""
    try:
        with open("/proc/self/status") as f:
            kb = {k: int(v.split()[0]) for k, v in (x.split(":", 1) for x in f) if k in ("VmRSS", "VmHWM")}
        return f"memory {kb['VmRSS'] / 1024:.0f} MB, highest since start {kb['VmHWM'] / 1024:.0f} MB"
    except (OSError, KeyError, ValueError):
        return ""
