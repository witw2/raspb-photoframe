"""Image decoding/resizing tuned for slow CPUs.

Key trick: for JPEGs we call Image.draft() so libjpeg decodes directly at a
reduced scale (1/2, 1/4, 1/8). A 12 MP phone photo then decodes several times
faster and uses a fraction of the RAM, which matters a lot on a Pi Zero.
"""
import math
import os
import socket
import threading

from PIL import Image, ImageDraw, ImageFont, ImageOps

try:
    RESAMPLE = Image.Resampling.LANCZOS
except AttributeError:  # Pillow < 9.1
    RESAMPLE = Image.LANCZOS

FONT_PATHS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
)


def _to_rgb(im):
    if im.mode == "RGB":
        return im
    if im.mode in ("RGBA", "LA", "PA") or (im.mode == "P" and "transparency" in im.info):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (0, 0, 0))
        bg.paste(im, mask=im.getchannel("A"))
        return bg
    return im.convert("RGB")


def _open_scaled(path, box, cover):
    """Open, auto-rotate (EXIF) and roughly downscale an image for `box`."""
    im = Image.open(path)
    try:
        orientation = im.getexif().get(0x0112, 1)
    except Exception:
        orientation = 1
    rotated = orientation in (5, 6, 7, 8)
    w, h = im.size
    if rotated:
        w, h = h, w
    scale = (max if cover else min)(box[0] / w, box[1] / h)
    if im.format == "JPEG" and scale < 1:
        req = (max(1, math.ceil(w * scale)), max(1, math.ceil(h * scale)))
        if rotated:
            req = (req[1], req[0])
        im.draft("RGB", req)
    im = ImageOps.exif_transpose(im)
    return _to_rgb(im)


def _save_jpeg(im, dst, quality, full_color=False):
    tmp = "%s.%d.tmp" % (dst, threading.get_ident())
    if full_color:
        # 4:4:4 = no chroma subsampling: keeps smooth color gradients (skies) clean
        im.save(tmp, "JPEG", quality=quality, subsampling=0)
    else:
        im.save(tmp, "JPEG", quality=quality)
    os.replace(tmp, dst)


def render_display(src, dst, size, fit, save=True):
    """Render `src` at exactly the screen size; save to `dst` if `save`; return the image."""
    bw, bh = size
    im = _open_scaled(src, size, fit == "cover")
    if fit == "cover":
        out = ImageOps.fit(im, size, RESAMPLE)
    else:
        w, h = im.size
        s = min(bw / w, bh / h)
        nw, nh = max(1, round(w * s)), max(1, round(h * s))
        if (nw, nh) != (w, h):
            if s < 1:
                im = im.resize((nw, nh), RESAMPLE, reducing_gap=3.0)
            else:
                im = im.resize((nw, nh), RESAMPLE)
        out = Image.new("RGB", size, (0, 0, 0))
        out.paste(im, ((bw - nw) // 2, (bh - nh) // 2))
    if save:
        _save_jpeg(out, dst, 95, full_color=True)
    return out


def render_thumb(src, dst, short_side=360):
    im = _open_scaled(src, (short_side, short_side), True)
    w, h = im.size
    s = short_side / min(w, h)
    if s < 1:
        im = im.resize((max(1, round(w * s)), max(1, round(h * s))), RESAMPLE, reducing_gap=2.0)
    _save_jpeg(im, dst, 82)


def verify_image(path):
    with Image.open(path) as im:
        im.verify()


def _font(px):
    for p in FONT_PATHS:
        try:
            return ImageFont.truetype(p, px)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=px)
    except TypeError:
        return ImageFont.load_default()


def placeholder(size, title, lines):
    """A simple text screen (used when there is nothing to show)."""
    w, h = size
    im = Image.new("RGB", size, (12, 12, 14))
    d = ImageDraw.Draw(im)
    rows = [(title, _font(max(16, h // 13)), (240, 236, 228))]
    rows += [(t, _font(max(12, h // 30)), (150, 146, 140)) for t in lines]
    heights = []
    for text, font, _ in rows:
        box = d.textbbox((0, 0), text, font=font)
        heights.append((box, box[3] - box[1]))
    gap = h // 30
    y = (h - sum(hh for _, hh in heights) - gap * (len(rows) - 1)) // 2
    for (text, font, color), (box, hh) in zip(rows, heights):
        x = (w - (box[2] - box[0])) // 2 - box[0]
        d.text((x, y - box[1]), text, font=font, fill=color)
        y += hh + gap
    return im


def local_ip():
    """Best-guess LAN address. UDP connect() sends no packets."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return socket.gethostname()
    finally:
        s.close()
