# memory_log.py — temporary diagnostics: what holds memory after a scan?
#
# Read-only. Logs the container's memory breakdown and per-process memory a
# while after each scan. Only process names are logged, never command lines or
# environment variables. Does nothing where /proc doesn't exist (e.g. Windows).

import functools
import logging
import os
import threading

logger = logging.getLogger(__name__)

PROC_DIR = "/proc"
CGROUP_DIR = "/sys/fs/cgroup"
DELAYS_SECONDS = (120, 3600)  # 2 minutes and 1 hour after a scan ends
MB = 1_000_000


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
    # anon = memory owned by processes; file = cached files (shmem is the part
    # of it held in shared memory / RAM-backed files); kernel = kernel's own use
    try:
        total = int(_read(os.path.join(CGROUP_DIR, "memory.current")))
        stat = _fields(_read(os.path.join(CGROUP_DIR, "memory.stat")))
    except (OSError, ValueError):
        return "container breakdown unavailable"
    parts = [f"total={total / MB:.0f}MB"]
    for key in ("anon", "file", "inactive_file", "shmem", "kernel"):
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


def log_memory_after(func):
    """After func finishes (or raises), log memory at each delay."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        finally:
            for delay in DELAYS_SECONDS:
                timer = threading.Timer(delay, log_memory, args=(f"{delay // 60}min after scan",))
                timer.daemon = True  # never blocks the bot from shutting down
                timer.start()
    return wrapper
