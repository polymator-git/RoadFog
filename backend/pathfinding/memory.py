"""Pausing Python's cyclic garbage collector during bulk work."""

import gc
import threading
from contextlib import contextmanager

_lock = threading.Lock()
_pauses = 0
_was_enabled = False


@contextmanager
def collector_paused():
    """Keep the cyclic collector off while loading a corridor or planning.

    Both create millions of objects that stay alive, and the collector would
    scan them again and again for cycles that are not there: more than half of
    a corridor's loading time. Reference counting still frees everything else.
    Overlapping requests share one pause; it ends with the last of them.
    """
    global _pauses, _was_enabled
    with _lock:
        if _pauses == 0:
            _was_enabled = gc.isenabled()
            gc.disable()
        _pauses += 1
    try:
        yield
    finally:
        with _lock:
            _pauses -= 1
            if _pauses == 0 and _was_enabled:
                gc.enable()
