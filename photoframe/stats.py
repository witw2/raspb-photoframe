"""Show statistics: how often and how long each photo was on screen.

Kept in memory and written to <data>/stats.json at most every SAVE_EVERY
seconds (and on shutdown), so an always-on frame doesn't wear out its SD card.
"""
import json
import logging
import threading
import time
import uuid
from collections import deque

from .library import load_json, replace_durably

log = logging.getLogger(__name__)

DAILY_DAYS = 60     # days of per-day counts to keep
RECENT_MAX = 50     # recently shown photos to remember


def _day(ts):
    return time.strftime("%Y-%m-%d", time.localtime(ts))


class Stats:
    SAVE_EVERY = 15 * 60

    def __init__(self, path, library):
        self.path = path
        self.lib = library
        self._lock = threading.Lock()
        data = load_json(path, {})
        if not isinstance(data, dict):
            data = {}
        self.since = float(data.get("since") or time.time())
        self.photos = {}    # name -> {"shown": int, "last": float, "seconds": float, "first": float}
        for name, row in (data.get("photos") or {}).items():
            if isinstance(row, dict):
                self.photos[name] = {
                    "shown": int(row.get("shown", 0)),
                    "last": float(row.get("last", 0)),
                    "seconds": float(row.get("seconds", 0)),
                    "first": float(row.get("first", row.get("last", 0))),
                }
        self.daily = {k: int(v) for k, v in (data.get("daily") or {}).items()}
        self.recent = deque(((n, float(t)) for n, t in (data.get("recent") or [])
                             if isinstance(n, str)), maxlen=RECENT_MAX)
        self._dirty = False
        self._saved_at = time.monotonic()
        library.add_rename_listener(self.rename)

    # ---- recording (called by the player) ------------------------------
    def record_show(self, name, now=None):
        now = now or time.time()
        with self._lock:
            row = self.photos.setdefault(name, {"shown": 0, "last": 0.0, "seconds": 0.0, "first": now})
            row["shown"] += 1
            row["last"] = now
            day = _day(now)
            self.daily[day] = self.daily.get(day, 0) + 1
            self.recent.append((name, now))
            self._dirty = True
        self.maybe_save()

    def add_seconds(self, name, seconds):
        if seconds <= 0:
            return
        with self._lock:
            row = self.photos.get(name)
            if row is not None:
                row["seconds"] += seconds
                self._dirty = True

    def rename(self, old, new):
        with self._lock:
            if old in self.photos:
                self.photos[new] = self.photos.pop(old)
            self.recent = deque(((new if n == old else n), t) for n, t in self.recent)
            self.recent = deque(self.recent, maxlen=RECENT_MAX)
            self._dirty = True

    def reset(self):
        with self._lock:
            self.photos.clear()
            self.daily.clear()
            self.recent.clear()
            self.since = time.time()
            self._dirty = True
        self.save()

    # ---- persistence ---------------------------------------------------
    def maybe_save(self):
        if self._dirty and time.monotonic() - self._saved_at >= self.SAVE_EVERY:
            self.save()

    def save(self):
        existing = set(self.lib.names())
        with self._lock:
            # forget deleted photos, keep the per-day history short
            cutoff = _day(time.time() - DAILY_DAYS * 86400)
            photos = {n: r for n, r in self.photos.items() if n in existing}
            daily = {d: c for d, c in self.daily.items() if d >= cutoff}
            if len(photos) != len(self.photos) or len(daily) != len(self.daily):
                self.photos, self.daily, self._dirty = photos, daily, True
            if not self._dirty:
                return
            data = {"since": self.since, "photos": self.photos, "daily": self.daily,
                    "recent": list(self.recent)}
            self._dirty = False
            self._saved_at = time.monotonic()
        tmp = "%s.%s.tmp" % (self.path, uuid.uuid4().hex[:8])
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
            replace_durably(tmp, self.path)
        except OSError as e:
            log.error("Could not save statistics: %s", e)
            self._dirty = True

    # ---- reading (API) -------------------------------------------------
    def get(self, name):
        with self._lock:
            row = self.photos.get(name)
            return dict(row) if row else None

    def summary(self, days=14):
        names = self.lib.items()
        with self._lock:
            shown_counts = [self.photos.get(n, {}).get("shown", 0) for n, _ in names]
            total_shows = sum(r["shown"] for r in self.photos.values())
            total_seconds = sum(r["seconds"] for r in self.photos.values())
            today = time.time()
            daily = [{"date": _day(today - i * 86400),
                      "shows": self.daily.get(_day(today - i * 86400), 0)}
                     for i in range(days - 1, -1, -1)]
            present = {n for n, _ in names}
            recent = [{"name": n, "at": t} for n, t in reversed(self.recent) if n in present][:12]
        count = len(shown_counts)
        shown = sum(1 for c in shown_counts if c > 0)
        return {
            "since": self.since,
            "total_shows": total_shows,
            "total_seconds": round(total_seconds),
            "photo_count": count,
            "photos_shown": shown,
            "never_shown": count - shown,
            "enabled_never_shown": sum(1 for (n, i), c in zip(names, shown_counts) if i["enabled"] and c == 0),
            "average_shows": round(sum(shown_counts) / count, 2) if count else 0,
            "max_shows": max(shown_counts) if shown_counts else 0,
            "daily": daily,
            "recent": recent,
        }

    def rows(self, sort="most", q="", offset=0, limit=50):
        """Per-photo statistics for the library, sorted; returns (total, page)."""
        q = (q or "").lower()
        items = [(n, i) for n, i in self.lib.items() if not q or q in n.lower()]
        with self._lock:
            rows = []
            for pos, (n, i) in enumerate(items, 1):
                r = self.photos.get(n) or {"shown": 0, "last": 0.0, "seconds": 0.0}
                rows.append((n, i, r))
        if sort == "never":
            rows = [x for x in rows if x[2]["shown"] == 0]
        key = {
            "most": lambda x: (-x[2]["shown"], -x[2]["last"], x[0]),
            "least": lambda x: (x[2]["shown"], x[2]["last"], x[0]),
            "recent": lambda x: (-x[2]["last"], x[0]),
            "longest": lambda x: (-x[2]["seconds"], x[0]),
            "never": lambda x: (x[1]["added"], x[0]),
        }.get(sort)
        if key is None:
            raise ValueError("sort must be most, least, recent, longest or never")
        rows.sort(key=key)
        return len(rows), rows[offset:offset + limit]
