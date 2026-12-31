"""Own just the verification process tree. Start user code only after containment."""
from contextlib import contextmanager
import os
import signal
import time

from .common import HarnessError


@contextmanager
def verifier_tree(proc):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes as wt
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateJobObjectW
        create.argtypes, create.restype = [ctypes.c_void_p, wt.LPCWSTR], wt.HANDLE
        assign = kernel.AssignProcessToJobObject
        assign.argtypes, assign.restype = [wt.HANDLE, wt.HANDLE], wt.BOOL
        terminate = kernel.TerminateJobObject
        terminate.argtypes, terminate.restype = [wt.HANDLE, wt.UINT], wt.BOOL
        close = kernel.CloseHandle
        close.argtypes, close.restype = [wt.HANDLE], wt.BOOL
        query = kernel.QueryInformationJobObject
        query.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p]
        query.restype = wt.BOOL

        class Accounting(ctypes.Structure):
            _fields_ = [("times", ctypes.c_int64 * 4), ("faults", wt.DWORD), ("total", wt.DWORD),
                        ("active", wt.DWORD), ("terminated", wt.DWORD)]

        job = create(None, None)
        if not job or not assign(job, int(proc._handle)):
            if job:
                close(job)
            proc.kill()
            proc.wait()
            raise HarnessError("VERIFIER_JOB", "Could not isolate the verifier process group.")
    try:
        proc.stdin.write(b"start\n")
        proc.stdin.close()
        yield
    finally:
        if os.name == "nt":
            try:
                if not terminate(job, 1):
                    if proc.poll() is None:
                        proc.kill()
                    raise HarnessError("VERIFIER_CLEANUP", "Could not terminate verification job.")
                # TerminateJobObject can return before child handles (including cwd) are released.
                limit = time.monotonic() + 5
                stats = Accounting()
                while True:
                    if not query(job, 1, ctypes.byref(stats), ctypes.sizeof(stats), None):
                        raise HarnessError("VERIFIER_CLEANUP", "Could not inspect verification job.")
                    if stats.active == 0:
                        break
                    if time.monotonic() >= limit:
                        raise HarnessError("VERIFIER_CLEANUP", "Verifier process cleanup timed out.")
                    time.sleep(0.02)
            finally:
                close(job)
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait()
