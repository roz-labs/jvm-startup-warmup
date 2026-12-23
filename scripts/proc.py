"""Process and host helpers that differ between Linux/macOS and Windows (standard library only).

Every function returns a fact or does one mechanical thing; none of them decides anything.
Where a value cannot be read on this platform the result is None and the caller writes
"unknown", it never guesses.

Stopping a JVM so that it writes its AOT cache:
  The JVM writes -XX:AOTCacheOutput / -XX:ArchiveClassesAtExit on its normal exit path.
  On Linux/macOS SIGTERM takes that path. On Windows there is no SIGTERM: Popen.terminate()
  is TerminateProcess, which ends the process without running its exit path. The console
  equivalent of SIGTERM on Windows is a Ctrl+C event (the JVM maps it to SIGINT and runs its
  shutdown sequence). So every child that may need a graceful stop is started in its own
  hidden console (spawn_kwargs) and stop() sends Ctrl+C to that console only, through a
  short-lived helper process (a process cannot send Ctrl+C to another console directly).
"""
import os
import signal
import subprocess
import sys

WINDOWS = os.name == "nt"


# --------------------------------------------------------------------------- start / stop

def spawn_kwargs():
    """Popen keyword arguments for a child that stop() must be able to stop gracefully."""
    if not WINDOWS:
        return {"start_new_session": True}  # own process group: killpg reaches its children too
    _process_ctrl_c()
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0  # SW_HIDE: the new console exists but is not shown
    return {"creationflags": subprocess.CREATE_NEW_CONSOLE, "startupinfo": si}


def _process_ctrl_c():
    """Windows: "ignore Ctrl+C" is inherited by child processes (SetConsoleCtrlHandler docs). Some parents set it
    for us (e.g. Git Bash for a command in a pipeline); a JVM that inherits it never runs its exit path on our
    Ctrl+C, so it writes no AOT cache. Turn it off in this process before starting children."""
    import ctypes
    ctypes.WinDLL("kernel32").SetConsoleCtrlHandler(None, False)


# Runs in a separate process: leave our console, attach to the child's, ignore Ctrl+C
# ourselves, send it to every process on that console (only the child and us).
_CTRL_C_HELPER = r"""
import ctypes, sys
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.FreeConsole()
if not k.AttachConsole(int(sys.argv[1])):
    sys.exit(2)
k.SetConsoleCtrlHandler(None, True)
sys.exit(0 if k.GenerateConsoleCtrlEvent(0, 0) else 3)
"""


def _send_ctrl_c(pid):
    p = subprocess.run([sys.executable, "-I", "-c", _CTRL_C_HELPER, str(pid)],
                       capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    return p.returncode == 0


def _kill_tree(proc):
    if WINDOWS:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    proc.wait()


def stop(proc, grace_s=10, before_kill=None):
    """Stop a child started with spawn_kwargs(). Returns how it ended (a fact for the session record):
    'already_exited', 'sigterm' / 'ctrl_c' (exited within grace_s after the graceful request),
    'killed: <why>' (the graceful request was not delivered, or grace_s passed).
    before_kill(proc) runs just before a kill after a delivered request, e.g. to record a thread dump."""
    if proc.poll() is not None:
        return "already_exited"
    if WINDOWS:
        how = "ctrl_c"
        delivered = _send_ctrl_c(proc.pid)
    else:
        how = "sigterm"
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            delivered = True
        except ProcessLookupError:
            return "already_exited"
    if not delivered:
        _kill_tree(proc)
        return f"killed: {how} not delivered"
    try:
        proc.wait(grace_s)
        return how
    except subprocess.TimeoutExpired:
        pass
    if before_kill:
        try:
            before_kill(proc)
        except Exception:  # a diagnostic must never keep the process alive
            pass
    _kill_tree(proc)
    return f"killed: no exit {grace_s} s after {how}"


# --------------------------------------------------------------------------- CPU limit

def cpu_limit(n):
    """How this machine can run a child on n CPUs (a fact, nothing is changed here). None for n == 0 (no limit).

    affinity  Linux (sched_setaffinity) and Windows (process affinity mask): the child and its threads may run
              only on the CPUs in "app"; "rest" are the CPUs left for other processes (e.g. the load generator).
              The JVM reads the affinity when it starts (Runtime.availableProcessors); jvm_sees() checks that.
    jvm_flag  macOS (no API to bind a process to cores) and anything else: only -XX:ActiveProcessorCount=n.
              The JVM sizes its GC/JIT threads and availableProcessors for n CPUs, but runs on all cores.
    Raises ValueError when n is more than this process may use."""
    if not n:
        return None
    usable = _usable_cpus()
    if usable is not None and n > len(usable):
        raise ValueError(f"{n} CPUs requested, this process may use {len(usable)}")
    if usable is None:
        total = os.cpu_count() or 0
        if total and n > total:
            raise ValueError(f"{n} CPUs requested, this machine has {total}")
        return {"n": n, "mechanism": "jvm_flag", "jvm_flags": [f"-XX:ActiveProcessorCount={n}"],
                "app": None, "rest": None, "host_cpus": total or None}
    return {"n": n, "mechanism": "affinity", "jvm_flags": [], "app": usable[:n], "rest": usable[n:],
            "host_cpus": os.cpu_count()}


def _usable_cpus():
    """CPU numbers this process may run on, where the OS lets a child be bound to them; None elsewhere."""
    if hasattr(os, "sched_getaffinity"):
        return sorted(os.sched_getaffinity(0))
    if WINDOWS and (os.cpu_count() or 0) <= 64:  # one processor group: the mask covers every CPU
        mask = _win_affinity()
        if mask:
            return [i for i in range(64) if mask >> i & 1]
    return None


def _kernel32():
    """kernel32 with the signatures used here (a HANDLE is pointer-sized: without argtypes ctypes passes a C int)."""
    import ctypes
    from ctypes import wintypes as w
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetCurrentProcess.restype = w.HANDLE
    k.GetProcessAffinityMask.argtypes = [w.HANDLE, ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(ctypes.c_size_t)]
    k.SetProcessAffinityMask.argtypes = [w.HANDLE, ctypes.c_size_t]
    return k


def _win_affinity():
    import ctypes
    k = _kernel32()
    pm, sm = ctypes.c_size_t(), ctypes.c_size_t()
    if not k.GetProcessAffinityMask(k.GetCurrentProcess(), ctypes.byref(pm), ctypes.byref(sm)):
        return None
    return pm.value


class _OwnAffinity:
    """Windows: a child inherits its parent's affinity mask when it is created. There is no Popen hook that runs
    in the child, so this process takes the mask for the moment of creation and then restores its own."""

    def __init__(self, cpus):
        self.mask = sum(1 << c for c in cpus)

    def __enter__(self):
        import ctypes
        self.k = _kernel32()
        self.old = _win_affinity()
        if not self.k.SetProcessAffinityMask(self.k.GetCurrentProcess(), self.mask):
            raise OSError(f"SetProcessAffinityMask failed ({ctypes.get_last_error()})")
        return self

    def __exit__(self, *exc):
        self.k.SetProcessAffinityMask(self.k.GetCurrentProcess(), self.old)
        return False


def popen(cmd, cpus=None, **kw):
    """subprocess.Popen whose process (and every process it starts) runs only on the CPUs in `cpus`
    (a list of CPU numbers from cpu_limit; None or empty = no binding)."""
    if not cpus:
        return subprocess.Popen(cmd, **kw)
    if WINDOWS:
        with _OwnAffinity(cpus):
            return subprocess.Popen(cmd, **kw)
    s = set(cpus)
    return subprocess.Popen(cmd, preexec_fn=lambda: os.sched_setaffinity(0, s), **kw)


def run(cmd, cpus=None, timeout=None, **kw):
    """subprocess.run with popen()'s CPU binding (same keywords: capture_output, text, ...)."""
    if kw.pop("capture_output", False):
        kw["stdout"] = kw["stderr"] = subprocess.PIPE
    with popen(cmd, cpus, **kw) as p:
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            raise
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


PROBE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "java", "CpuProbe.java")


def jvm_sees(limit, java="java"):
    """Runtime.availableProcessors() of a JVM started the way lab.py starts the app under `limit`
    (cpu_limit result, or None for no limit). None if the probe could not run."""
    jvm_flags = limit["jvm_flags"] if limit else []
    p = run([java, *jvm_flags, PROBE], limit["app"] if limit else None, capture_output=True, text=True,
            errors="replace", timeout=120)
    try:
        return int(p.stdout.strip().splitlines()[-1]) if p.returncode == 0 else None
    except (ValueError, IndexError):
        return None


# --------------------------------------------------------------------------- memory

def tree_memory_kb(root_pid):
    """Resident memory (KiB) of root_pid plus all its descendants, or None if unreadable.
    Linux/macOS: RSS from `ps`. Windows: working set (GetProcessMemoryInfo), see memory_metric()."""
    table = _win_process_table() if WINDOWS else _ps_table()
    if table is None:
        return None
    children, mem = {}, {}
    for pid, ppid, kb in table:
        children.setdefault(ppid, []).append(pid)
        mem[pid] = kb
    if root_pid not in mem:
        return None
    total, stack, seen = 0, [root_pid], set()
    while stack:
        p = stack.pop()
        if p in seen:  # Windows reuses pids; a stale ppid can point back into the tree
            continue
        seen.add(p)
        total += mem.get(p) or 0
        stack.extend(children.get(p, []))
    return total


def memory_metric():
    """What tree_memory_kb() measures on this platform (written to the session manifest)."""
    return "working_set" if WINDOWS else "rss"


def _ps_table():
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,rss="], capture_output=True, text=True,
                             check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    rows = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 3:
            rows.append(tuple(map(int, parts)))
    return rows


def _win_process_table():
    import ctypes
    from ctypes import wintypes as w
    k = ctypes.WinDLL("kernel32", use_last_error=True)

    class PE32(ctypes.Structure):
        _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD),
                    ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", ctypes.c_long), ("dwFlags", w.DWORD),
                    ("szExeFile", w.WCHAR * 260)]

    class PMC(ctypes.Structure):
        _fields_ = [("cb", w.DWORD), ("PageFaultCount", w.DWORD), ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t), ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t), ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t), ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t)]

    k.CreateToolhelp32Snapshot.restype = w.HANDLE
    k.OpenProcess.restype = w.HANDLE
    snap = k.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snap in (None, w.HANDLE(-1).value):
        return None
    pairs = []
    try:
        e = PE32()
        e.dwSize = ctypes.sizeof(PE32)
        ok = k.Process32FirstW(w.HANDLE(snap), ctypes.byref(e))
        while ok:
            pairs.append((e.th32ProcessID, e.th32ParentProcessID))
            ok = k.Process32NextW(w.HANDLE(snap), ctypes.byref(e))
    finally:
        k.CloseHandle(w.HANDLE(snap))
    rows = []
    for pid, ppid in pairs:
        kb = None
        h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if h:
            pmc = PMC()
            pmc.cb = ctypes.sizeof(PMC)
            if k.K32GetProcessMemoryInfo(w.HANDLE(h), ctypes.byref(pmc), pmc.cb):
                kb = pmc.WorkingSetSize // 1024
            k.CloseHandle(w.HANDLE(h))
        rows.append((pid, ppid, kb))
    return rows


# --------------------------------------------------------------------------- host state

def loadavg1():
    """1-minute load average, or None where the OS has none (Windows)."""
    try:
        return round(os.getloadavg()[0], 2)
    except (AttributeError, OSError):
        return None


def power_source():
    """'AC', 'battery' or 'unknown' (a desktop or VM without a battery reports AC)."""
    if sys.platform == "darwin":
        out = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True).stdout
        return "AC" if "AC Power" in out else ("battery" if "Battery Power" in out else "unknown")
    if WINDOWS:
        import ctypes

        class SPS(ctypes.Structure):
            _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                        ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                        ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
        s = SPS()
        if ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s)):
            return {1: "AC", 0: "battery"}.get(s.ACLineStatus, "unknown")
        return "unknown"
    return "n/a"


class KeepAwake:
    """Keep the machine from sleeping while a session runs (context manager).
    macOS: caffeinate -i; Windows: SetThreadExecutionState; elsewhere nothing. .how says which."""

    def __enter__(self):
        self.how, self._p = "none", None
        if sys.platform == "darwin" and _which("caffeinate"):
            self._p = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
            self.how = "caffeinate"
        elif WINDOWS:
            import ctypes
            if ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001):  # CONTINUOUS|SYSTEM_REQUIRED
                self.how = "SetThreadExecutionState"
        return self

    def __exit__(self, *exc):
        if self._p:
            self._p.terminate()
            self._p.wait()
        elif self.how == "SetThreadExecutionState":
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
        return False


class MachineLock:
    """One lab session at a time on this machine (per user): an OS file lock, not a marker file.
    The OS drops the lock when the holder's process ends in any way (exit, crash, kill -9, power loss),
    so a crashed session never leaves a lock behind. Linux/macOS: flock; Windows: msvcrt.locking.
    Who holds it is written next to it (<lock>.json) for the message a second session prints;
    that file is only read when the lock is taken, so an old one from a crashed session is harmless."""

    def __init__(self, path):
        self.path = path
        self.info_path = path.with_name(path.name + ".json")
        self._f = None

    def acquire(self, info):
        """True and the holder's facts written, or False (someone else holds it; see holder())."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = open(self.path, "a+b")
        try:
            if WINDOWS:
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            return False
        self._f = f
        self.update(info)
        return True

    def update(self, info):
        import json
        self.info = {**getattr(self, "info", {}), **info}
        tmp = self.info_path.with_name(self.info_path.name + f".{os.getpid()}")
        tmp.write_text(json.dumps(self.info, indent=2), encoding="utf-8")
        os.replace(tmp, self.info_path)

    def holder(self):
        import json
        try:
            return json.loads(self.info_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def release(self):
        if self._f:
            try:
                self.info_path.unlink()
            except OSError:
                pass
            self._f.close()  # closing the handle drops the lock (also on Windows)
            self._f = None


def _which(name):
    import shutil
    return shutil.which(name)


def utf8_stdout():
    """Print reports on consoles whose code page cannot show every character (Windows cp1252)."""
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass

