"""Screen output backends.

- PygameDisplay: SDL2 via KMS/DRM straight to HDMI (no desktop needed), or a
  window on a desktop for testing. Supports a cross-fade.
- FramebufferDisplay: writes to /dev/fb0. No dependencies beyond Pillow, no fade.
- NullDisplay: headless (API/GUI only, useful for development).

Each backend has: .size, .name, .show(rgb_bytes, transition, fade_ms),
.pump() -> list of commands from the keyboard, .close().
"""
import logging
import os
import time

log = logging.getLogger(__name__)


class NullDisplay:
    name = "none"
    needs_pump = False

    def __init__(self, size=(1920, 1080)):
        self.size = size

    def show(self, rgb, transition="none", fade_ms=0):
        pass

    def pump(self):
        return []

    def close(self):
        pass


class PygameDisplay:
    needs_pump = True

    def __init__(self, windowed=False, window_size=(1280, 720), max_size=(1920, 1080)):
        os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
        if not windowed and not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
            os.environ.setdefault("SDL_VIDEODRIVER", "kmsdrm")
        import pygame
        self.pg = pygame
        try:
            self._open(windowed, window_size, max_size)
        except Exception:
            # Don't leave SDL half-initialized (holding the DRM device) when we
            # fall back to the framebuffer: shut it down completely.
            try:
                pygame.display.quit()
                pygame.quit()
            except Exception:
                pass
            raise

    def _open(self, windowed, window_size, max_size):
        pygame = self.pg
        pygame.display.init()  # only video; skips audio/joystick init
        if windowed:
            self.screen = pygame.display.set_mode(window_size)
            pygame.display.set_caption("Photo Frame")
        else:
            mode = self._pick_mode(max_size)
            self.screen = pygame.display.set_mode(mode, pygame.FULLSCREEN)
            pygame.mouse.set_visible(False)
        self.size = self.screen.get_size()
        if not windowed and max_size and (self.size[0] > max_size[0] or self.size[1] > max_size[1]):
            log.warning("Screen runs at %dx%d; could not switch to %dx%d or lower. This is much "
                        "slower on a Pi Zero - add video=HDMI-A-1:1920x1080-32@60 to "
                        "/boot/firmware/cmdline.txt (or run install.sh --hdmi-1080p)",
                        self.size[0], self.size[1], max_size[0], max_size[1])
        self.name = "window" if windowed else "pygame/" + pygame.display.get_driver()
        self.clock = pygame.time.Clock()
        self._has_image = False
        self.screen.fill((0, 0, 0))
        pygame.display.flip()

    def _pick_mode(self, max_size):
        """(0, 0) = keep the current mode; otherwise the best mode within max_size.

        A 4K TV usually starts at 3840x2160. Driving it at 1080p instead means 4x
        fewer pixels per frame and the TV upscales for free.
        """
        pg = self.pg
        info = pg.display.Info()
        native = (info.current_w, info.current_h)
        if not max_size or (native[0] <= max_size[0] and native[1] <= max_size[1]):
            return (0, 0)
        try:
            modes = pg.display.list_modes()
        except pg.error:
            modes = []
        if not isinstance(modes, list):  # -1 means "any size"
            return max_size
        fits = [m for m in modes if m[0] <= max_size[0] and m[1] <= max_size[1]]
        if not fits:
            return (0, 0)
        aspect = native[0] / native[1] if native[1] else 16 / 9
        # same shape as the TV first, then the largest
        best = max(fits, key=lambda m: (abs(m[0] / m[1] - aspect) < 0.02, m[0] * m[1]))
        log.info("TV mode %dx%d -> using %dx%d", native[0], native[1], best[0], best[1])
        return best

    def show(self, rgb, transition="none", fade_ms=0):
        pg = self.pg
        surf = pg.image.frombuffer(rgb, self.size, "RGB").convert()
        if transition == "fade" and fade_ms > 0 and self._has_image:
            # Blend the new frame onto what is already on screen, one blit per
            # frame. Alpha per step is chosen so total coverage follows an
            # ease-in-out curve over `fade_ms`, however slow each frame is.
            start = time.monotonic()
            covered = 0.0
            while True:
                t = (time.monotonic() - start) * 1000.0 / fade_ms
                if t >= 1.0:
                    break
                target = t * t * (3 - 2 * t)
                alpha = int(round(255 * (target - covered) / (1.0 - covered)))
                if alpha >= 1:
                    surf.set_alpha(alpha)
                    self.screen.blit(surf, (0, 0))
                    pg.display.flip()
                    covered += (1.0 - covered) * alpha / 255.0
                pg.event.pump()
                self.clock.tick(60)
            surf.set_alpha(None)
        self.screen.blit(surf, (0, 0))
        pg.display.flip()
        self._has_image = True

    def pump(self):
        pg = self.pg
        cmds = []
        for ev in pg.event.get():
            if ev.type == pg.QUIT:
                cmds.append("quit")
            elif ev.type == pg.KEYDOWN:
                if ev.key in (pg.K_ESCAPE, pg.K_q):
                    cmds.append("quit")
                elif ev.key in (pg.K_RIGHT, pg.K_n, pg.K_PAGEDOWN):
                    cmds.append("next")
                elif ev.key in (pg.K_LEFT, pg.K_p, pg.K_PAGEUP):
                    cmds.append("prev")
                elif ev.key == pg.K_SPACE:
                    cmds.append("toggle")
        return cmds

    def close(self):
        try:
            self.pg.display.quit()
        except Exception:
            pass


class FramebufferDisplay:
    name = "fb"
    needs_pump = False

    def __init__(self, device="/dev/fb0"):
        base = "/sys/class/graphics/" + os.path.basename(device)

        def read(f):
            with open(os.path.join(base, f)) as fh:
                return fh.read().strip()

        w, h = (int(x) for x in read("virtual_size").split(","))
        self.bpp = int(read("bits_per_pixel"))
        try:
            self.stride = int(read("stride"))
        except OSError:
            self.stride = w * self.bpp // 8
        self.size = (w, h)
        self.rawmode = {32: "BGRX", 24: "BGR", 16: "RGB565"}.get(self.bpp)
        if not self.rawmode:
            raise RuntimeError("Unsupported framebuffer depth: %d bpp" % self.bpp)
        self.fb = open(device, "r+b", buffering=0)
        try:  # hide the blinking console cursor (works when running as root)
            with open("/sys/class/graphics/fbcon/cursor_blink", "w") as f:
                f.write("0")
        except OSError:
            pass

    def show(self, rgb, transition="none", fade_ms=0):
        from PIL import Image
        im = Image.frombytes("RGB", self.size, rgb)
        data = _rgb565(im) if self.rawmode == "RGB565" else im.tobytes("raw", self.rawmode)
        row = self.size[0] * self.bpp // 8
        self.fb.seek(0)
        if row == self.stride:
            self.fb.write(data)
        else:
            pad = b"\0" * (self.stride - row)
            for y in range(self.size[1]):
                self.fb.write(data[y * row:(y + 1) * row] + pad)

    def pump(self):
        return []

    def close(self):
        self.fb.close()


_BAYER4 = (0, 8, 2, 10, 12, 4, 14, 6, 3, 11, 1, 9, 15, 7, 13, 5)
_dither_cache = {}


def _dither_patterns(size):
    """Ordered (Bayer 4x4) dither offsets for 5-bit (R, B) and 6-bit (G) channels."""
    pats = _dither_cache.get(size)
    if pats is None:
        from PIL import Image
        pats = []
        for step in (8, 4):  # 8 levels lost per 5-bit step, 4 per 6-bit step
            tile = Image.new("L", (4, 4))
            tile.putdata([b * step // 16 for b in _BAYER4])
            row = Image.new("L", (size[0] + 4, 4))
            for x in range(0, size[0] + 4, 4):
                row.paste(tile, (x, 0))
            full = Image.new("L", size)
            for y in range(0, size[1], 4):
                full.paste(row, (0, y))
            pats.append(full)
        _dither_cache[size] = pats
    return pats


def _rgb565(im, dither=True):
    """Pack an RGB image as little-endian RGB565 (Pillow has no packer for it).

    16-bit color has only 32/64 levels per channel, so smooth gradients (skies!)
    show bands. Ordered dithering spreads the rounding error into a fine,
    invisible pattern instead.
    """
    from PIL import Image, ImageChops
    r, g, b = im.split()
    if dither:
        p5, p6 = _dither_patterns(im.size)
        r, g, b = ImageChops.add(r, p5), ImageChops.add(g, p6), ImageChops.add(b, p5)
    hi = ImageChops.add(r.point([v & 0xF8 for v in range(256)]),
                        g.point([v >> 5 for v in range(256)]))
    lo = ImageChops.add(g.point([(v << 3) & 0xE0 for v in range(256)]),
                        b.point([v >> 3 for v in range(256)]))
    return Image.merge("LA", (lo, hi)).tobytes()


def open_display(kind, fbdev="/dev/fb0", window_size=(1280, 720), max_size=(1920, 1080)):
    if kind == "none":
        return NullDisplay(max_size or (1920, 1080))
    if kind == "window":
        return PygameDisplay(windowed=True, window_size=window_size)
    if kind == "pygame":
        return PygameDisplay(max_size=max_size)
    if kind == "fb":
        return FramebufferDisplay(fbdev)
    # auto
    for factory in (lambda: PygameDisplay(max_size=max_size), lambda: FramebufferDisplay(fbdev)):
        try:
            return factory()
        except Exception as e:
            log.warning("Display backend failed: %s", e)
    log.error("No display available - running headless (web GUI and API still work)")
    return NullDisplay()
