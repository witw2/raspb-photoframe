"""Wi-Fi watchdog: keeps a headless frame reachable.  Runs as root:

    python3 -m photoframe.watchdog

Every INTERVAL seconds it checks the network (NetworkManager state + a ping to
the router). When the network stays down it escalates:

  1. after RECONNECT_AFTER failed checks: reconnect Wi-Fi           (~1.5 min)
  2. after RESET_AFTER failed checks:     reset the Wi-Fi chip       (~4 min)
  3. after REBOOT_AFTER failed checks:    reboot the Pi              (~10 min)

Safety rules, so it can never cause trouble on its own:
  * ping failures only count once a ping to the router has worked since boot
    (a router that ignores pings must not cause reboots); a link that
    NetworkManager reports as down always counts;
  * no reboot during the first MIN_UPTIME seconds after boot;
  * at most one watchdog reboot per REBOOT_GAP seconds.

Status for the web GUI's Health page is written to /run/photoframe/watchdog.json.
Settings come from environment variables (see /etc/default/photoframe-watchdog).
"""
import json
import os
import subprocess
import sys
import time

DEFAULTS = {
    "INTERVAL": 30,
    "RECONNECT_AFTER": 3,
    "RESET_AFTER": 8,
    "REBOOT_AFTER": 20,
    "REBOOT": 1,
    "MIN_UPTIME": 900,
    "REBOOT_GAP": 3600,
}
STATUS_FILE = "/run/photoframe/watchdog.json"
STAMP_FILE = "/var/lib/photoframe-watchdog/last_reboot"


def config(env=os.environ):
    cfg = {}
    for key, default in DEFAULTS.items():
        try:
            cfg[key] = int(env.get("WATCHDOG_" + key, default))
        except ValueError:
            cfg[key] = default
    return cfg


def run(cmd, timeout=20):
    """(returncode, stdout); returncode None if the command is missing or hangs."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None, ""


def read_uptime():
    try:
        with open("/proc/uptime") as f:
            return float(f.read().split()[0])
    except (OSError, ValueError):
        return 0.0


class Watchdog:
    def __init__(self, cfg, run=run, now=time.time, uptime=read_uptime, sleep=time.sleep,
                 status_file=STATUS_FILE, stamp_file=STAMP_FILE, log=print):
        self.cfg = cfg
        self.run = run
        self.now = now
        self.uptime = uptime
        self.sleep = sleep
        self.status_file = status_file
        self.stamp_file = stamp_file
        self.log = log
        self.fails = 0
        self.ping_seen = False      # a ping to the router has worked since boot
        self.last_ok = None
        self.reconnects = 0
        self.resets = 0
        self.last_action = None
        self.last_action_at = None
        self.events = []
        self.state = "starting"
        self.gateway = None
        self.wifi = None
        self.nm_state = None

    # ---- probing ---------------------------------------------------------
    def wifi_device(self):
        code, out = self.run(["nmcli", "-t", "-f", "DEVICE,TYPE", "device"])
        if code == 0:
            for line in out.splitlines():
                dev, _, kind = line.partition(":")
                if kind == "wifi":
                    return dev
        return "wlan0"

    def probe(self):
        """True = network fine, False = down, None = can't tell (don't act)."""
        self.wifi = self.wifi_device()
        code, out = self.run(["nmcli", "-t", "-f", "STATE", "general"])
        self.nm_state = out if code == 0 else None
        nm_up = None if self.nm_state is None else self.nm_state.startswith("connected")

        code, out = self.run(["ip", "-4", "route", "show", "default"])
        parts = out.split()
        self.gateway = parts[parts.index("via") + 1] if code == 0 and "via" in parts else None

        ping_ok = False
        if self.gateway:
            code, _ = self.run(["ping", "-c", "2", "-W", "3", self.gateway])
            ping_ok = code == 0
        if ping_ok:
            self.ping_seen = True
            return True
        if nm_up is False:
            return False                      # NetworkManager says the link is down
        if self.ping_seen:
            return False                      # router answered before, not anymore
        if nm_up is True:
            return True                       # router may just ignore pings
        return None

    # ---- actions ---------------------------------------------------------
    def event(self, msg):
        self.log("watchdog: " + msg)
        self.events = (self.events + [{"at": self.now(), "msg": msg}])[-10:]

    def act(self, name, msg):
        self.last_action, self.last_action_at = name, self.now()
        self.event(msg)

    def reconnect(self):
        self.reconnects += 1
        self.act("reconnect", "network down for %d checks - reconnecting Wi-Fi (%s)" % (self.fails, self.wifi))
        self.run(["nmcli", "device", "disconnect", self.wifi])
        self.sleep(3)
        self.run(["nmcli", "device", "connect", self.wifi], timeout=60)

    def reset(self):
        self.resets += 1
        self.act("reset", "network still down after %d checks - resetting the Wi-Fi chip" % self.fails)
        self.run(["nmcli", "radio", "wifi", "off"])
        self.run(["modprobe", "-r", "brcmfmac"])
        self.sleep(3)
        self.run(["modprobe", "brcmfmac"])
        self.sleep(5)
        self.run(["nmcli", "radio", "wifi", "on"])

    def last_reboot(self):
        try:
            with open(self.stamp_file) as f:
                return float(f.read().strip())
        except (OSError, ValueError):
            return None

    def may_reboot(self):
        if not self.cfg["REBOOT"]:
            return "reboots are disabled"
        if self.uptime() < self.cfg["MIN_UPTIME"]:
            return "booted less than %d min ago" % (self.cfg["MIN_UPTIME"] // 60)
        last = self.last_reboot()
        if last and self.now() - last < self.cfg["REBOOT_GAP"]:
            return "already rebooted %d min ago" % ((self.now() - last) // 60)
        return None

    def reboot(self):
        self.act("reboot", "network down for %d checks - rebooting" % self.fails)
        try:
            os.makedirs(os.path.dirname(self.stamp_file), exist_ok=True)
            with open(self.stamp_file, "w") as f:
                f.write(str(self.now()))
        except OSError:
            pass
        self.write_status()
        self.run(["systemctl", "reboot"])

    # ---- main loop -------------------------------------------------------
    def step(self):
        ok = self.probe()
        c = self.cfg
        if ok:
            if self.fails >= c["RECONNECT_AFTER"]:
                self.event("network is back after %d failed checks" % self.fails)
            self.fails = 0
            self.last_ok = self.now()
            self.state = "ok"
        elif ok is None:
            self.state = "unknown"
        else:
            self.fails += 1
            self.state = "failing"
            if self.fails >= c["REBOOT_AFTER"]:
                why_not = self.may_reboot()
                if why_not is None:
                    self.reboot()
                    return
                self.state = "waiting"
                if self.fails == c["REBOOT_AFTER"]:
                    self.event("would reboot now, but %s - will keep trying to reconnect" % why_not)
                if (self.fails - c["REBOOT_AFTER"]) % c["RESET_AFTER"] == 0:
                    self.reset()
            elif self.fails >= c["RESET_AFTER"] and (self.fails - c["RESET_AFTER"]) % c["RESET_AFTER"] == 0:
                self.reset()
                self.state = "recovering"
            elif self.fails % c["RECONNECT_AFTER"] == 0:
                self.reconnect()
                self.state = "recovering"
        self.write_status()

    def status(self):
        return {
            "state": self.state,
            "updated": self.now(),
            "interface": self.wifi,
            "gateway": self.gateway,
            "network_manager": self.nm_state,
            "ping_checks_active": self.ping_seen,
            "failed_checks": self.fails,
            "last_ok": self.last_ok,
            "reconnects_since_boot": self.reconnects,
            "resets_since_boot": self.resets,
            "last_action": self.last_action,
            "last_action_at": self.last_action_at,
            "last_watchdog_reboot": self.last_reboot(),
            "settings": self.cfg,
            "events": list(reversed(self.events)),
        }

    def write_status(self):
        try:
            os.makedirs(os.path.dirname(self.status_file), exist_ok=True)
            tmp = self.status_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.status(), f)
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.status_file)
        except OSError as e:
            self.log("watchdog: cannot write status: %s" % e)

    def loop(self):
        self.event("started (check every %ds, reconnect after %d, chip reset after %d, reboot after %d failed checks%s)"
                   % (self.cfg["INTERVAL"], self.cfg["RECONNECT_AFTER"], self.cfg["RESET_AFTER"],
                      self.cfg["REBOOT_AFTER"], "" if self.cfg["REBOOT"] else ", reboots disabled"))
        while True:
            try:
                self.step()
            except Exception as e:  # never let the watchdog die
                self.log("watchdog: check failed: %r" % (e,))
            self.sleep(self.cfg["INTERVAL"])


if __name__ == "__main__":
    sys.stdout.reconfigure(line_buffering=True)
    Watchdog(config()).loop()
