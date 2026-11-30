"""System health for the Health page: temperature, power, Wi-Fi, storage, app.

Everything is best-effort: a value that can't be read (another OS, missing
tool, no permission) is reported as null instead of failing the request.
"""
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import threading
import time

from . import __version__
from .imaging import local_ip

# vcgencmd get_throttled bits (Raspberry Pi firmware)
THROTTLE_BITS = {
    0: "under_voltage_now", 1: "freq_capped_now", 2: "throttled_now", 3: "soft_temp_limit_now",
    16: "under_voltage_since_boot", 17: "freq_capped_since_boot",
    18: "throttled_since_boot", 19: "soft_temp_limit_since_boot",
}


def _read(path, default=None):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip().strip("\x00")
    except OSError:
        return default


def _run(cmd, timeout=3):
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return out.stdout.strip() if out.returncode == 0 else None
    except (OSError, subprocess.SubprocessError):
        return None


def parse_throttled(text):
    """'throttled=0x50005' -> {'raw': '0x50005', 'under_voltage_now': True, ...}"""
    if not text or "=" not in text:
        return None
    raw = text.split("=", 1)[1].strip()
    try:
        value = int(raw, 16)
    except ValueError:
        return None
    result = {"raw": raw}
    for bit, name in THROTTLE_BITS.items():
        result[name] = bool(value & (1 << bit))
    return result


def parse_wireless(text):
    """/proc/net/wireless -> {'interface', 'quality_pct', 'signal_dbm'} for the first interface."""
    for line in (text or "").splitlines()[2:]:
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        parts = rest.split()
        try:
            link = float(parts[1].rstrip("."))
            level = float(parts[2].rstrip("."))
        except (IndexError, ValueError):
            continue
        if level > 0:  # some drivers report an unsigned value
            level -= 256
        return {"interface": iface.strip(), "quality_pct": max(0, min(100, round(link / 70 * 100))),
                "signal_dbm": int(level)}
    return None


def parse_active_ssid(text):
    """`nmcli -t -f ACTIVE,SSID device wifi list` -> SSID of the active network (or None)."""
    for line in (text or "").splitlines():
        if line.startswith("yes:"):
            return line[4:].replace("\\:", ":").replace("\\\\", "\\") or None
    return None


def connection_label(name):
    """NetworkManager connection name -> something readable ('netplan-wlan0-MyWifi' -> 'MyWifi')."""
    if name and name.startswith("netplan-"):
        parts = name.split("-", 2)
        if len(parts) == 3:
            return parts[2]
    return name


def parse_block_stat(text):
    """/sys/block/<dev>/stat -> bytes written since boot (field 7 = sectors written, 512 bytes each)."""
    try:
        return int(text.split()[6]) * 512
    except (AttributeError, IndexError, ValueError):
        return None


def disk_written(path, root="/"):
    """{'device': 'mmcblk0', 'bytes': ...}: bytes written to the whole disk holding `path`, since boot."""
    try:
        st = os.stat(path)
        dev = os.path.realpath(os.path.join(root, "sys/dev/block/%d:%d" % (os.major(st.st_dev), os.minor(st.st_dev))))
    except (OSError, AttributeError):  # AttributeError: no os.major on Windows
        return None
    if os.path.exists(os.path.join(dev, "partition")):
        dev = os.path.dirname(dev)  # count the whole card, not just this partition
    written = parse_block_stat(_read(os.path.join(dev, "stat")))
    if written is None:
        return None
    return {"device": os.path.basename(dev), "bytes": written}


def _disk(path):
    try:
        u = shutil.disk_usage(path)
    except OSError:
        return None
    return {"path": path, "total_mb": round(u.total / 1048576), "free_mb": round(u.free / 1048576),
            "used_pct": round(100 * (u.total - u.free) / u.total, 1) if u.total else None}


def _dir_size(path):
    count = size = 0
    try:
        for e in os.scandir(path):
            if e.name.endswith(".jpg"):
                try:
                    size += e.stat().st_size
                    count += 1
                except OSError:
                    pass
    except OSError:
        pass
    return {"files": count, "mb": round(size / 1048576, 1)}


class Health:
    CACHE_SECONDS = 3
    SLOW_CACHE_SECONDS = 60  # cache folder sizes: thousands of files are slow to stat on a Zero

    def __init__(self, library, renderer, display, data_dir,
                 watchdog_file="/run/photoframe/watchdog.json", root="/"):
        self.lib = library
        self.renderer = renderer
        self.display = display
        self.data_dir = data_dir
        self.watchdog_file = watchdog_file
        self.root = root
        self.started = time.time()
        self._lock = threading.Lock()
        self._cache = (0.0, None)
        self._slow = (0.0, None)
        self._writes_at_start = disk_written(library.photo_dir, root)

    def _p(self, path):
        return os.path.join(self.root, path.lstrip("/"))

    def _cpu(self):
        """CPU use since the previous call: whole system, this app, and the busiest programs."""
        try:
            tick = os.sysconf("SC_CLK_TCK")
        except (AttributeError, ValueError, OSError):
            return None
        stat = _read(self._p("/proc/stat"), "") or ""
        if not stat.startswith("cpu "):
            return None
        f = [int(x) for x in stat.splitlines()[0].split()[1:]]
        total, idle, iowait = sum(f[:8]), f[3], f[4]
        procs = {}
        try:
            pids = [d for d in os.listdir(self._p("/proc")) if d.isdigit()]
        except OSError:
            pids = []
        for pid in pids:
            raw = _read(self._p("/proc/%s/stat" % pid))
            if not raw or ")" not in raw:
                continue
            name = raw[raw.index("(") + 1:raw.rindex(")")]
            rest = raw[raw.rindex(")") + 2:].split()
            try:
                procs[pid] = (name, int(rest[11]) + int(rest[12]))
            except (IndexError, ValueError):
                continue
        now = (time.monotonic(), total, idle, iowait, procs)
        prev, self._cpu_prev = getattr(self, "_cpu_prev", None), now
        if not prev or now[1] <= prev[1]:
            return None
        span = now[1] - prev[1]
        busy = span - (now[2] - prev[2]) - (now[3] - prev[3])
        secs = max(0.001, now[0] - prev[0])
        me = str(os.getpid())
        top = []
        for pid, (name, t) in procs.items():
            old = prev[4].get(pid)
            if old and old[0] == name and t > old[1]:
                top.append((round(100 * (t - old[1]) / tick / secs, 1), name, pid))
        top.sort(reverse=True)
        return {"over_s": round(secs), "busy_pct": round(100 * busy / span, 1),
                "iowait_pct": round(100 * (now[3] - prev[3]) / span, 1),
                "app_pct": next((p for p, _, pid in top if pid == me), 0.0),
                "top": [{"name": n, "pid": int(pid), "pct": p} for p, n, pid in top[:5]]}

    def collect(self):
        with self._lock:
            at, data = self._cache
            if data is not None and time.monotonic() - at < self.CACHE_SECONDS:
                return data
            data = self._collect()
            self._cache = (time.monotonic(), data)
            return data

    def _collect(self):
        now = time.time()
        uptime = _read(self._p("/proc/uptime"))
        temp = _read(self._p("/sys/class/thermal/thermal_zone0/temp"))
        meminfo = {}
        for line in (_read(self._p("/proc/meminfo"), "") or "").splitlines():
            k, _, v = line.partition(":")
            if v.strip().endswith("kB"):
                meminfo[k] = int(v.split()[0]) // 1024
        os_name = None
        for line in (_read(self._p("/etc/os-release"), "") or "").splitlines():
            if line.startswith("PRETTY_NAME="):
                os_name = line.split("=", 1)[1].strip('"')
        try:
            load = [round(x, 2) for x in os.getloadavg()]
        except (AttributeError, OSError):
            load = None

        wifi = parse_wireless(_read(self._p("/proc/net/wireless"), "")) or {}
        iface = wifi.get("interface") or "wlan0"
        # the network's name (SSID); NetworkManager's connection name is only a fallback
        ssid = parse_active_ssid(_run(["nmcli", "-t", "-f", "ACTIVE,SSID", "device", "wifi", "list",
                                       "ifname", iface, "--rescan", "no"]))
        if ssid is None:
            ssid = _run(["iwgetid", "-r"]) or None
        if ssid is None:
            conn = _run(["nmcli", "-t", "-f", "GENERAL.CONNECTION", "device", "show", iface])
            if conn and ":" in conn:
                ssid = connection_label(conn.split(":", 1)[1]) or None
        wifi.update({"interface": iface, "ssid": ssid, "ip": local_ip(),
                     "connected": bool(wifi.get("signal_dbm") is not None or ssid)})

        cpu = self._cpu()
        rss = None
        for line in (_read("/proc/self/status", "") or "").splitlines():
            if line.startswith("VmRSS:"):
                rss = round(int(line.split()[1]) / 1024, 1)

        at, slow = self._slow
        if slow is None or time.monotonic() - at > self.SLOW_CACHE_SECONDS:
            slow = {"display_cache": _dir_size(self.renderer.disp_dir),
                    "thumbnails": _dir_size(self.renderer.thumb_dir)}
            self._slow = (time.monotonic(), slow)

        items = self.lib.items()
        photos_disk = _disk(self.lib.photo_dir)
        data_disk = _disk(self.data_dir)
        same_fs = False
        try:
            same_fs = os.stat(self.lib.photo_dir).st_dev == os.stat(self.data_dir).st_dev
        except OSError:
            pass

        sd_writes = None
        written = disk_written(self.lib.photo_dir, self.root)
        if written:
            up = float(uptime.split()[0]) if uptime else None
            sd_writes = {"device": written["device"], "since_boot_mb": round(written["bytes"] / 1048576, 1),
                         "per_day_since_boot_mb": round(written["bytes"] / 1048576 / up * 86400) if up else None,
                         "since_app_start_mb": None, "per_day_since_app_start_mb": None}
            start = self._writes_at_start
            if start and start["device"] == written["device"]:
                delta = max(0, written["bytes"] - start["bytes"])
                elapsed = now - self.started
                sd_writes["since_app_start_mb"] = round(delta / 1048576, 1)
                if elapsed >= 600:  # need a few minutes for a meaningful daily rate
                    sd_writes["per_day_since_app_start_mb"] = round(delta / 1048576 / elapsed * 86400)

        watchdog = None
        raw = _read(self.watchdog_file)
        if raw:
            try:
                watchdog = json.loads(raw)
                watchdog["age_s"] = round(now - float(watchdog.get("updated", now)))
            except (ValueError, TypeError):
                watchdog = None

        return {
            "time": now,
            "system": {
                "hostname": socket.gethostname(),
                "model": _read(self._p("/proc/device-tree/model")),
                "os": os_name or platform.platform(),
                "kernel": platform.release(),
                "uptime_s": round(float(uptime.split()[0])) if uptime else None,
                "load": load,
                "cpu_temp_c": round(int(temp) / 1000, 1) if temp and temp.lstrip("-").isdigit() else None,
                "memory_total_mb": meminfo.get("MemTotal"),
                "memory_available_mb": meminfo.get("MemAvailable"),
                "cpu": cpu,   # since the previous health check (None on the first one)
                "power": parse_throttled(_run(["vcgencmd", "get_throttled"])),
            },
            "wifi": wifi,
            "storage": {
                "photos": photos_disk,
                "data": None if same_fs else data_disk,
                "library_mb": round(sum(i["size"] for _, i in items) / 1048576, 1),
                "photo_count": len(items),
                "sd_writes": sd_writes,
                **slow,
            },
            "app": {
                "version": __version__,
                "started": self.started,
                "uptime_s": round(now - self.started),
                "memory_mb": rss,
                "python": sys.version.split()[0],
                "display": self.display.name,
                "screen": list(self.display.size),
                "preparation": self.renderer.prep_stats() if hasattr(self.renderer, "prep_stats") else None,
            },
            "watchdog": watchdog,
        }
