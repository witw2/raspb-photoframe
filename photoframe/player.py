"""Slideshow logic: what to show next, timing, and commands from the API/GUI."""
import logging
import random
import threading
import time
from collections import deque

from . import imaging
from .library import PhotoError

log = logging.getLogger(__name__)


VARIED_CANDIDATES = 64   # varied shuffle: how many of the round's remaining photos to consider
VARIED_RECENT = 12       # ...and how many recently shown photos they must not resemble


class Player:
    def __init__(self, library, settings, renderer, display, web_url, stats=None, vectors=None):
        self.lib = library
        self.settings = settings
        self.renderer = renderer
        self.display = display
        self.web_url = web_url
        self.stats = stats
        self.vectors = vectors
        self._cond = threading.Condition()
        self._cmds = []
        self.current = None
        self.shown_at = None        # wall-clock time the current photo appeared
        self._shown_mono = 0.0
        self._next_at = 0.0         # monotonic time of the next automatic change
        self._history = deque(maxlen=100)
        self._deck = []             # remaining photos of the current shuffle round
        self._pos = 0               # index of the current photo in the playlist
        self._placeholder = False
        self._selection = None      # temporary playlist: {"label": str, "names": [...]}
        self._recent = deque(maxlen=VARIED_RECENT)  # last photos shown, oldest first
        self._varied_next = None    # varied shuffle's choice for the next photo
        self.varied_ms = deque(maxlen=50)  # how long recent varied picks took
        library.add_listener(lambda: self.command("refresh"))
        library.add_rename_listener(self._on_rename)
        settings.add_listener(self._on_settings)

    def _on_rename(self, old, new):
        # keep showing the same photo (and history/shuffle deck) under its new name
        if self.current == old:
            self.current = new
        self._history = deque((new if n == old else n for n in self._history), maxlen=100)
        self._deck = [new if n == old else n for n in self._deck]
        self._recent = deque((new if n == old else n for n in self._recent), maxlen=VARIED_RECENT)
        if self._varied_next == old:
            self._varied_next = new
        sel = self._selection
        if sel and old in sel["names"]:
            self._selection = dict(sel, names=[new if n == old else n for n in sel["names"]])

    # ---- temporary playlist ("play these") -----------------------------
    def set_selection(self, names, label=""):
        """Play only these photos (in this order, or shuffled) until cleared."""
        known = set(self.lib.names())
        names = [n for n in dict.fromkeys(names) if n in known]
        if not names:
            raise PhotoError(400, "None of these photos exist")
        self._selection = {"label": str(label or "")[:200], "names": names}
        self._deck = []
        self._pos = 0
        self.command("show", names[0])  # start with the first (best) match
        return len(names)

    def clear_selection(self):
        if self._selection is not None:
            self._selection = None
            self._deck = []
            self.command("next")

    def selection(self):
        sel = self._selection
        return {"label": sel["label"], "count": len(sel["names"])} if sel else None

    def flush_stats(self):
        """Credit the on-screen time of the current photo (call before saving/exiting)."""
        if self.stats and self.current and self._shown_mono:
            now = time.monotonic()
            self.stats.add_seconds(self.current, now - self._shown_mono)
            self._shown_mono = now

    # ---- called from other threads ------------------------------------
    def command(self, action, arg=None):
        with self._cond:
            self._cmds.append((action, arg))
            self._cond.notify()

    def _on_settings(self, keys):
        if "fit" in keys:
            self.command("redraw")
        if keys & {"interval", "paused"}:
            self.command("retime")
        if keys & {"shuffle", "varied"}:
            self._deck = []
            self._varied_next = None
            self.command("prefetch")   # get the right next photo ready (on the player thread)

    def status(self):
        s = self.settings.get()
        playlist = self._playlist()
        if s["paused"] or self.current is None:
            next_in = None
        else:
            next_in = max(0.0, round(self._next_at - time.monotonic(), 1))
        return {
            "current": self.current,
            "shown_at": self.shown_at,
            "next_in": next_in,
            "paused": s["paused"],
            "interval": s["interval"],
            "shuffle": s["shuffle"],
            "varied": s["varied"],
            "order": "varied" if s["varied"] else "shuffle" if s["shuffle"] else "in_order",
            "varied_pick_ms": round(sum(self.varied_ms) / len(self.varied_ms), 1) if self.varied_ms else None,
            "position": playlist.index(self.current) + 1 if self.current in playlist else None,
            "playlist_count": len(playlist),
            "photo_count": len(self.lib.names()),
            "can_go_back": bool(self._history),
            "selection": self.selection(),
            "library_version": self.lib.version,
            "screen": list(self.display.size),
            "display": self.display.name,
        }

    # ---- playlist ------------------------------------------------------
    def _playlist(self):
        sel = self._selection
        if sel:
            enabled = set(self.lib.names(enabled_only=True))
            names = [n for n in sel["names"] if n in enabled and not self.renderer.is_bad(n)]
            if names:
                return names
        return [n for n in self.lib.names(enabled_only=True) if not self.renderer.is_bad(n)]

    def _ensure_deck(self, playlist):
        valid = set(playlist)
        self._deck = [n for n in self._deck if n in valid]
        if not self._deck and playlist:
            deck = playlist[:]
            random.shuffle(deck)
            if len(deck) > 1 and deck[0] == self.current:
                deck.append(deck.pop(0))
            self._deck = deck

    def _upcoming(self, consume):
        playlist = self._playlist()
        if not playlist:
            return None
        s = self.settings.get()
        if s["varied"]:
            self._ensure_deck(playlist)
            name = self._varied_next if self._varied_next in self._deck else self._pick_varied()
            if consume:
                self._deck.remove(name)
                self._varied_next = None
            else:
                self._varied_next = name
            return name
        if s["shuffle"]:
            self._ensure_deck(playlist)
            return self._deck.pop(0) if consume else self._deck[0]
        if self.current in playlist:
            return playlist[(playlist.index(self.current) + 1) % len(playlist)]
        return playlist[self._pos % len(playlist)]

    def _pick_varied(self):
        """From the next photos of the shuffled round, the one least like what was just shown.

        Every photo is still shown once per round; only the order within the round changes.
        """
        candidates = self._deck[:VARIED_CANDIDATES]
        name = None
        if self.vectors is not None and len(candidates) > 1:
            t = time.monotonic()
            try:
                name = self.vectors.pick_varied(candidates, list(self._recent))
            except Exception:
                log.exception("varied shuffle failed; using plain shuffle for this photo")
            ms = (time.monotonic() - t) * 1000
            self.varied_ms.append(ms)
            log.debug("varied pick %s in %.0f ms", name, ms)
        return name if name in candidates else candidates[0]

    def _previous(self):
        while self._history:
            name = self._history.pop()
            if name in self.lib and name != self.current:
                return name
        playlist = self._playlist()
        if not playlist:
            return None
        if self.current in playlist:
            return playlist[(playlist.index(self.current) - 1) % len(playlist)]
        return playlist[(self._pos - 1) % len(playlist)]

    # ---- main loop (runs on the main thread) ---------------------------
    def run(self):
        self.command("next")
        while True:
            for c in self.display.pump():
                if c == "quit":
                    return
                self.command(c)
            with self._cond:
                cmds, self._cmds = self._cmds, []
            action = None
            for c, arg in cmds:
                if c == "quit":
                    return
                if c in ("next", "prev"):
                    action = (c, None)
                elif c == "show":
                    action = ("show", arg)
                elif c in ("pause", "resume", "toggle"):
                    paused = {"pause": True, "resume": False}.get(c, not self.settings.get()["paused"])
                    self.settings.update({"paused": paused})
                elif c == "retime":
                    self._next_at = self._shown_mono + self.settings.get()["interval"]
                elif c == "refresh" and action is None:
                    if self.current is None or self.current not in self._playlist():
                        action = ("next", None)
                elif c == "redraw" and action is None:
                    action = ("redraw", None)
                elif c == "prefetch" and self.current:
                    nxt = self._upcoming(consume=False)
                    if nxt and nxt != self.current:
                        self.renderer.prefetch(nxt)

            s = self.settings.get()
            now = time.monotonic()
            if action is None and not s["paused"] and now >= self._next_at:
                action = ("next", None)
            if action:
                self._do(action, s)

            with self._cond:
                if not self._cmds:
                    if self.display.needs_pump:
                        timeout = 0.25
                    elif s["paused"]:
                        timeout = 5.0
                    else:
                        timeout = 1.0
                    if not s["paused"]:
                        timeout = min(timeout, self._next_at - time.monotonic())
                    self._cond.wait(max(0.01, timeout))

    def _do(self, action, s):
        kind, arg = action
        if kind == "show":
            name = arg if arg in self.lib else None
            if name is None:
                return
        elif kind == "prev":
            name = self._previous()
        elif kind == "redraw":
            name = self.current
        else:
            name = self._upcoming(consume=True)

        if name is None:
            self._show_placeholder(s)
            return

        try:
            frame = self.renderer.frame(name)
        except PhotoError:
            self.command("next")
            return
        except Exception as e:
            log.warning("Skipping %s: %s", name, e)
            self._next_at = time.monotonic() + 0.5
            if name == self.current:
                self.current = None
            return

        if kind in ("next", "show") and self.current and self.current != name:
            self._history.append(self.current)
        if kind == "show" and name in self._deck:
            self._deck.remove(name)
        if name == self._varied_next and kind != "redraw":
            self._varied_next = None
        if kind != "redraw" and (not self._recent or self._recent[-1] != name):
            self._recent.append(name)

        transition = "none" if kind == "redraw" else s["transition"]
        self.display.show(frame, transition, s["fade_ms"])
        self.flush_stats()  # credit the photo that was on screen until now
        if self.stats and kind != "redraw":
            self.stats.record_show(name)
        self.current = name
        self._placeholder = False
        self.shown_at = time.time()
        self._shown_mono = time.monotonic()
        self._next_at = self._shown_mono + s["interval"]
        playlist = self._playlist()
        if name in playlist:
            self._pos = playlist.index(name)
        nxt = self._upcoming(consume=False)
        if nxt and nxt != name:
            self.renderer.prefetch(nxt)

    def _show_placeholder(self, s):
        self.flush_stats()
        self.current = None
        self.shown_at = None
        self._next_at = time.monotonic() + max(30, s["interval"])
        if self._placeholder:
            return
        has_photos = bool(self.lib.names())
        im = imaging.placeholder(
            self.display.size,
            "Photo Frame",
            ["All photos are disabled." if has_photos else "No photos yet.",
             "Open %s to add photos" % self.web_url],
        )
        self.display.show(im.tobytes(), "none", 0)
        self._placeholder = True
