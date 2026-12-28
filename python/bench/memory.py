# coding: utf-8
"""このプロセスが使ったメモリの最大値。"""
import os
import sys


def max_memory_mb() -> int:
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        *((n, ctypes.c_size_t) for n in ("PeakWorkingSetSize", "WorkingSetSize", "a", "b", "c", "d", "e", "f"))]

        c = Counters(cb=ctypes.sizeof(Counters))
        k = ctypes.WinDLL("kernel32")
        k.GetCurrentProcess.restype = wintypes.HANDLE
        k.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        k.K32GetProcessMemoryInfo(k.GetCurrentProcess(), ctypes.byref(c), c.cb)
        return c.PeakWorkingSetSize >> 20
    if sys.platform == "linux":  # ru_maxrss は、起動元のプロセスの値を引き継ぐことがある
        with open("/proc/self/status") as f:
            return int(f.read().split("VmHWM:")[1].split()[0]) >> 10
    import resource
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss >> 20  # macOS ではバイト単位
