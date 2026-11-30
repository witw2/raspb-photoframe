"""Entry point: python3 -m photoframe [options]"""
import argparse
import faulthandler
import logging
import os
import signal
import threading

from . import __version__
from .display import open_display
from .health import Health
from .imaging import local_ip
from .library import Library
from .player import Player
from .renderer import Renderer
from .server import App, Server
from .settings import Settings
from .meta import Meta
from .people import People
from .photomap import PhotoMap
from .stats import Stats
from .vectors import Vectors

log = logging.getLogger("photoframe")


def env(name, default):
    return os.environ.get("PHOTOFRAME_" + name, default)


def main():
    # If native code (SDL, Pillow, libjpeg) crashes, print where it happened to
    # stderr (= the journal) instead of dying silently.
    faulthandler.enable()
    ap = argparse.ArgumentParser(prog="photoframe", description="Photo slideshow with REST API and web GUI")
    ap.add_argument("--photos", default=env("PHOTOS", "~/photos"), help="photo folder (default ~/photos)")
    ap.add_argument("--data", default=env("DATA", "~/.local/share/photoframe"),
                    help="settings + cache folder")
    ap.add_argument("--host", default=env("HOST", "0.0.0.0"))
    ap.add_argument("--port", type=int, default=int(env("PORT", "8080")))
    ap.add_argument("--display", default=env("DISPLAY_MODE", "auto"),
                    choices=["auto", "pygame", "fb", "window", "none"],
                    help="auto = pygame (KMS) then /dev/fb0; window = desktop window for testing")
    ap.add_argument("--fbdev", default=env("FBDEV", "/dev/fb0"))
    ap.add_argument("--window-size", default="1280x720")
    ap.add_argument("--max-resolution", default=env("MAX_RESOLUTION", "1920x1080"),
                    help="highest screen mode to use, e.g. 1920x1080 (a 4K TV is switched to 1080p "
                         "and upscales itself); 'native' keeps whatever the TV starts in")
    ap.add_argument("--token", default=env("TOKEN", ""),
                    help="if set, the API requires 'Authorization: Bearer <token>'")
    ap.add_argument("--allow", default=env("ALLOW", ""),
                    help="extra networks allowed besides the local network, e.g. '100.64.0.0/10' "
                         "(local/private addresses are always allowed; 'any' disables the check)")
    ap.add_argument("--max-upload-mb", type=int, default=int(env("MAX_UPLOAD_MB", "60")))
    ap.add_argument("--display-cache", type=int, default=int(env("DISPLAY_CACHE", "300")),
                    help="max number of screen-sized images kept on disk (default 300)")
    ap.add_argument("--rescan", type=float, default=float(env("RESCAN", "30")),
                    help="seconds between checks of the photo folder for outside changes (0 = off)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    photos = os.path.expanduser(args.photos)
    data = os.path.expanduser(args.data)
    os.makedirs(data, exist_ok=True)

    settings = Settings(os.path.join(data, "settings.json"))
    library = Library(photos, data)
    renderer = Renderer(library, settings, os.path.join(data, "cache"), max(10, args.display_cache))
    def parse_size(text, opt):
        try:
            w, h = (int(x) for x in text.lower().split("x"))
            return (w, h)
        except ValueError:
            ap.error("%s must look like 1920x1080" % opt)

    window_size = parse_size(args.window_size, "--window-size")
    max_size = None if args.max_resolution.lower() == "native" else parse_size(args.max_resolution, "--max-resolution")
    display = open_display(args.display, args.fbdev, window_size, max_size)
    if display.name == "fb" and max_size and (display.size[0] > max_size[0] or display.size[1] > max_size[1]):
        log.warning("Framebuffer is %dx%d, which is slow on a Pi Zero. Add video=HDMI-A-1:1920x1080-32@60 "
                    "to /boot/firmware/cmdline.txt (or run install.sh --hdmi-1080p) and reboot.",
                    display.size[0], display.size[1])
    renderer.size = display.size

    web_url = "http://%s%s/" % (local_ip(), "" if args.port == 80 else ":%d" % args.port)
    stats = Stats(os.path.join(data, "stats.json"), library)
    vectors = Vectors(library, data)
    people = People(library, vectors, data)
    meta = Meta(library, vectors, data)
    photomap = PhotoMap(library, vectors, renderer, data)
    player = Player(library, settings, renderer, display, web_url, stats, vectors)
    health = Health(library, renderer, display, data)
    try:
        app = App(library, settings, renderer, player, args.token, args.max_upload_mb, args.allow,
                  stats=stats, health=health, vectors=vectors, people=people, meta=meta, photomap=photomap)
    except ValueError as e:
        ap.error("bad --allow network: %s" % e)
    server = Server((args.host, args.port), app)
    if app.extra_networks is None:
        log.warning("--allow any: the web GUI and API accept connections from any address")
    else:
        log.info("Accepting connections from the local network%s",
                 "" if not app.extra_networks else " and " + ", ".join(map(str, app.extra_networks)))

    log.info("photoframe %s: %d photos in %s, screen %dx%d via %s", __version__,
             len(library.names()), library.photo_dir, display.size[0], display.size[1], display.name)
    log.info("Web GUI: %s", web_url)

    threading.Thread(target=server.serve_forever, name="http", daemon=True).start()
    renderer.start()
    vectors.start()
    meta.start()
    photomap.start()

    stop = threading.Event()
    if args.rescan > 0:
        def rescan_loop():
            while not stop.wait(args.rescan):
                try:
                    library.scan()
                    stats.maybe_save()
                except Exception:
                    log.exception("rescan failed")
        threading.Thread(target=rescan_loop, name="rescan", daemon=True).start()

    signal.signal(signal.SIGTERM, lambda *a: player.command("quit"))
    try:
        player.run()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.shutdown()
        player.flush_stats()
        stats.save()
        display.close()
        log.info("stopped")


if __name__ == "__main__":
    main()
