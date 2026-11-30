"""Slideshow settings, persisted to <data>/settings.json."""
import logging
import threading

from .library import PhotoError, load_json, save_json

log = logging.getLogger(__name__)

DEFAULTS = {
    "interval": 15,         # seconds each photo stays on screen
    "shuffle": False,
    "varied": False,        # varied shuffle: avoid showing similar photos close together
    "transition": "fade",   # "fade" or "none"
    "fade_ms": 800,
    "fit": "contain",       # "contain" (whole photo, black bars) or "cover" (fill screen, crop)
    "paused": False,
}


def _validate(key, value):
    if key == "interval":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise PhotoError(400, "interval must be a number of seconds")
        if not 2 <= value <= 86400:
            raise PhotoError(400, "interval must be between 2 and 86400 seconds")
        return int(value) if float(value).is_integer() else float(value)
    if key in ("shuffle", "paused", "varied"):
        if not isinstance(value, bool):
            raise PhotoError(400, "%s must be true or false" % key)
        return value
    if key == "transition":
        if value not in ("fade", "none"):
            raise PhotoError(400, "transition must be 'fade' or 'none'")
        return value
    if key == "fade_ms":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 5000:
            raise PhotoError(400, "fade_ms must be between 0 and 5000")
        return int(value)
    if key == "fit":
        if value not in ("contain", "cover"):
            raise PhotoError(400, "fit must be 'contain' or 'cover'")
        return value
    raise PhotoError(400, "Unknown setting: %s" % key)


class Settings:
    def __init__(self, path):
        self.path = path
        self._lock = threading.Lock()
        self._listeners = []
        self._data = dict(DEFAULTS)
        stored = load_json(path, {})
        if isinstance(stored, dict):
            for k, v in stored.items():
                try:
                    self._data[k] = _validate(k, v)
                except PhotoError as e:
                    log.warning("Ignoring stored setting: %s", e.message)

    def add_listener(self, callback):
        """callback(changed_keys: set)"""
        self._listeners.append(callback)

    def get(self):
        with self._lock:
            return dict(self._data)

    def update(self, changes):
        if not isinstance(changes, dict):
            raise PhotoError(400, "Expected a JSON object")
        clean = {k: _validate(k, v) for k, v in changes.items()}
        with self._lock:
            changed = {k for k, v in clean.items() if self._data.get(k) != v}
            self._data.update(clean)
            if changed:
                try:
                    save_json(self.path, self._data)
                except OSError as e:
                    log.error("Could not save settings: %s", e)
            result = dict(self._data)
        if changed:
            for cb in self._listeners:
                try:
                    cb(changed)
                except Exception:
                    log.exception("settings listener failed")
        return result
