# memory_log.py — temporary diagnostics and cleanup after each scan
#
# After each scan, 2 minutes later, it:
#   * logs the container's memory breakdown and per-process memory
#   * collects finished ("zombie") child processes the bot never waited for
#   * if no scan is running, asks Linux to drop clean cached file pages, then
#     logs the breakdown again so we can see whether that helped
# One hour after the scan it logs the breakdown again, to show whether memory
# stayed down. Only process names are logged, never command lines or
# environment variables. Does nothing where /proc doesn't exist (e.g. Windows).

import functools
import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

PROC_DIR = "/proc"
CGROUP_DIR = "/sys/fs/cgroup"
CACHE_ROOT = "/"
CACHE_SKIP_DIRS = ("/proc", "/sys", "/dev")
DELAYS_SECONDS = (120, 3600)  # 2 minutes and 1 hour after a scan ends
MB = 1_000_000

_active_scans = 0
_state_lock = threading.Lock()
_release_lock = threading.Lock()


def _read(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read()


def _fields(text):
    """Parse 'key value' / 'Key:   value kB' lines into {key: first value}."""
    parsed = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            parsed[parts[0].rstrip(":")] = parts[1]
    return parsed


def _container_summary():
    # anon = memory owned by processes; file = cached files (active/inactive:
    # recently used or not; file_mapped: in use by a running program; shmem:
    # RAM-backed files); kernel = kernel's own use
    try:
        total = int(_read(os.path.join(CGROUP_DIR, "memory.current")))
        stat = _fields(_read(os.path.join(CGROUP_DIR, "memory.stat")))
    except (OSError, ValueError):
        return "container breakdown unavailable"
    parts = [f"total={total / MB:.0f}MB"]
    for key in ("anon", "file", "active_file", "inactive_file", "file_mapped", "shmem", "kernel"):
        if key in stat:
            parts.append(f"{key}={int(stat[key]) / MB:.0f}MB")
    return " ".join(parts)


def _process_age_seconds(pid_dir, uptime):
    # Field 22 of /proc/<pid>/stat is the start time. Split after the ")" that
    # closes the process name, because the name itself can contain spaces.
    after_name = _read(os.path.join(pid_dir, "stat")).rsplit(")", 1)[1].split()
    ticks_per_second = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
    return uptime - int(after_name[19]) / ticks_per_second


def _process_groups():
    """Group processes by name. Returns rows sorted by memory, largest first."""
    uptime = float(_read(os.path.join(PROC_DIR, "uptime")).split()[0])
    groups = {}
    for entry in os.listdir(PROC_DIR):
        if not entry.isdigit():
            continue
        pid_dir = os.path.join(PROC_DIR, entry)
        try:
            status = {}
            for line in _read(os.path.join(pid_dir, "status")).splitlines():
                key, _, value = line.partition(":")
                status[key] = value.strip()
            age = _process_age_seconds(pid_dir, uptime)
        except (OSError, ValueError, IndexError):
            continue  # process exited while we were reading it

        # PSS splits shared memory fairly between processes, so it can be added
        # up; plain RSS (the fallback) counts shared memory once per process.
        try:
            kb = int(_fields(_read(os.path.join(pid_dir, "smaps_rollup")))["Pss"])
        except (OSError, KeyError, ValueError):
            kb = int(status.get("VmRSS", "0").split()[0])

        group = groups.setdefault(status.get("Name", "?"),
                                  {"count": 0, "zombies": 0, "kb": 0, "oldest": 0.0})
        group["count"] += 1
        group["zombies"] += status.get("State", "").startswith("Z")
        group["kb"] += kb
        group["oldest"] = max(group["oldest"], age)
    return sorted(groups.items(), key=lambda item: item[1]["kb"], reverse=True)


def log_memory(label):
    if not os.path.isdir(PROC_DIR):
        return
    try:
        logger.info(f"[mem] {label}: {_container_summary()}")
        for name, g in _process_groups():
            logger.info(
                f"[mem] {label}:   {name} count={g['count']} zombies={g['zombies']} "
                f"memory={g['kb'] * 1024 / MB:.0f}MB oldest={g['oldest'] / 60:.0f}min"
            )
    except Exception:
        # Diagnostics must never affect the bot
        logger.warning("[mem] memory logging failed", exc_info=True)


def reap_zombie_children():
    """Collect the exit status of finished child processes nobody waited for
    (Chromium helpers left behind by a scan). Only zombies whose parent is
    this process are touched. Returns (collected, zombies_seen)."""
    me = os.getpid()
    seen = collected = 0
    for entry in os.listdir(PROC_DIR):
        if not entry.isdigit():
            continue
        try:
            status = _fields(_read(os.path.join(PROC_DIR, entry, "status")))
            if not status.get("State", "").startswith("Z"):
                continue
            seen += 1
            if int(status.get("PPid", "0")) != me:
                continue
            if os.waitpid(int(entry), os.WNOHANG)[0]:
                collected += 1
        except (OSError, ValueError):
            continue  # process exited or was collected meanwhile
    return collected, seen


def release_file_cache():
    """Ask Linux to drop the cached pages of every file. It never changes any
    file; pages a running program is using stay, and anything dropped is simply
    read from disk again when needed. Returns the number of files visited."""
    if not hasattr(os, "posix_fadvise"):
        return 0
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    visited = 0
    for dirpath, dirnames, filenames in os.walk(CACHE_ROOT, followlinks=False):
        dirnames[:] = [d for d in dirnames if os.path.join(dirpath, d) not in CACHE_SKIP_DIRS]
        for name in filenames:
            try:
                fd = os.open(os.path.join(dirpath, name), flags)
            except OSError:
                continue  # symlink, pipe, no permission, vanished...
            try:
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
                visited += 1
            except OSError:
                pass
            finally:
                os.close(fd)
    return visited


def _clean_up(label):
    if not os.path.isdir(PROC_DIR):
        return
    try:
        collected, seen = reap_zombie_children()
        logger.info(f"[mem] {label}: collected {collected} of {seen} finished processes")

        with _state_lock:
            scanning = _active_scans > 0
        if scanning:
            logger.info(f"[mem] {label}: a scan is running, skipping cache release")
            return
        if not _release_lock.acquire(blocking=False):
            return
        try:
            started = time.monotonic()
            files = release_file_cache()
            logger.info(f"[mem] {label}: released cached files ({files} files, "
                        f"{time.monotonic() - started:.1f}s)")
        finally:
            _release_lock.release()
        logger.info(f"[mem] {label} (after release): {_container_summary()}")
    except Exception:
        logger.warning("[mem] cleanup failed", exc_info=True)


def _report(label, clean_up):
    log_memory(label)
    if clean_up:
        _clean_up(label)


def log_memory_after(func):
    """Track running scans; after func finishes (or raises), report at each delay."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        global _active_scans
        with _state_lock:
            _active_scans += 1
        try:
            return func(*args, **kwargs)
        finally:
            with _state_lock:
                _active_scans -= 1
            for delay in DELAYS_SECONDS:
                timer = threading.Timer(
                    delay, _report,
                    args=(f"{delay // 60}min after scan", delay == DELAYS_SECONDS[0]),
                )
                timer.daemon = True  # never blocks the bot from shutting down
                timer.start()
    return wrapper
