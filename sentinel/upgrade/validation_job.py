"""Windows lifetime limits for the authenticated config-validation child.

The installed-Python entry gate holds candidate execution until assignment.
This remains a resource/lifetime guard, not an adversarial process sandbox
or a substitute for deployment trust.
"""

import ctypes
from ctypes import wintypes


class Job:
    def __init__(self, process):
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)

        class Basic(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_int64),
                        ("job_time", ctypes.c_int64), ("flags", wintypes.DWORD),
                        ("min_working_set", ctypes.c_size_t),
                        ("max_working_set", ctypes.c_size_t),
                        ("active_processes", wintypes.DWORD),
                        ("affinity", ctypes.c_size_t),
                        ("priority", wintypes.DWORD), ("scheduling", wintypes.DWORD)]

        class Counters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_uint64) for name in
                        ("read_ops", "write_ops", "other_ops", "read_bytes",
                         "write_bytes", "other_bytes")]

        class Extended(ctypes.Structure):
            _fields_ = [("basic", Basic), ("io", Counters),
                        ("process_memory", ctypes.c_size_t),
                        ("job_memory", ctypes.c_size_t),
                        ("peak_process", ctypes.c_size_t),
                        ("peak_job", ctypes.c_size_t)]

        kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        kernel.CreateJobObjectW.restype = wintypes.HANDLE
        kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                   ctypes.c_void_p, wintypes.DWORD]
        kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        self.kernel = kernel
        self.handle = kernel.CreateJobObjectW(None, None)
        if not self.handle:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = Extended()
        # ACTIVE_PROCESS, PROCESS_MEMORY, KILL_ON_JOB_CLOSE.
        limits.basic.flags = 0x8 | 0x100 | 0x2000
        limits.basic.active_processes = 1
        limits.process_memory = 512 * 1024 * 1024
        if not kernel.SetInformationJobObject(self.handle, 9,
                                              ctypes.byref(limits), ctypes.sizeof(limits)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error
        if not kernel.AssignProcessToJobObject(self.handle, int(process._handle)):
            error = ctypes.WinError(ctypes.get_last_error())
            self.close()
            raise error

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None
