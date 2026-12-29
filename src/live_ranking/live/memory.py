"""How much memory this process has needed."""

import ctypes
import os
import resource
import sys


def largest_memory() -> int:
    """Return the most memory that this process has needed so far, in bytes.

    macOS compresses memory when it runs short, and then leaves it out of ``ru_maxrss``. Its other measure,
    the footprint, counts it.
    """
    if sys.platform != "darwin":
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
    # The answer to version 4 of this question has the largest footprint in place 30.
    usage = (ctypes.c_uint64 * 64)()
    if ctypes.CDLL("/usr/lib/libproc.dylib").proc_pid_rusage(os.getpid(), 4, usage):
        raise OSError("macOS does not say how much memory this process needs")
    return usage[30]
