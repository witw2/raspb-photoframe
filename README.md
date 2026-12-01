# Photo Frame for Raspberry Pi Zero

A photo frame for the TV that understands its photos. A Raspberry Pi Zero W shows a
fullscreen slideshow over HDMI, and any phone or computer on the home network can manage it
through a web GUI or a REST API. It can also:

- **search photos by what's in them**, in any language ("pies na śniegu", "sunset over the sea");
- **play a varied shuffle** that never shows two similar photos in a row;
- **find people**: faces are grouped by person and you name each group once;
- **lay the whole library out as a 2D or 3D map** where similar photos sit together;
- **filter by date and camera**: year ranges, a month in any year, On this day.

A Pi Zero can't run a neural network, so the heavy work runs once per photo on a PC with a GPU,
and the Pi only stores the results as numbers. Everything keeps working when the PC is off.

- **No desktop needed:** it starts at boot on a command-line-only Pi and draws straight to HDMI
  through KMS/DRM.
- **Built for one core and 512 MB of RAM:** the next photo is prepared while the current one
  shows, and a 3840×2160 JPEG is decoded directly at half size for a 1080p screen.
- **Nothing to compile on the Pi:** one Python process, using Pillow, pygame and numpy from apt.
- **Survives power cuts:** every save is flushed to the SD card and swapped in atomically.

Contents: [How it works](#how-it-works) · [Install](#install) · [Using it](#using-it) ·
[Smart search](#smart-search) · [Varied shuffle](#varied-shuffle) · [People](#people) ·
[Map](#map) · [Dates and cameras](#dates-and-cameras) · [REST API](#rest-api) ·
[Project layout](#project-layout) · [Performance](#performance-on-a-pi-zero) ·
[Troubleshooting](#troubleshooting)

## How it works

![The PC thinks once, the Pi stores and serves, the browser asks](docs/images/architecture.svg)

The work is split across three machines by what each is good at:

| Machine | Role | Does |
|---|---|---|
| **PC with an NVIDIA GPU** | thinks, once per photo | runs the neural networks: SigLIP 2 image vectors, YuNet + SFace faces, the t-SNE map layout; renders map videos; deploys updates |
| **Raspberry Pi Zero W** | stores, serves, shows, all day | the slideshow, the API and the web GUI; keeps vectors, faces and the map as plain data; search is arithmetic |
| **Browser** (phone or laptop) | asks, per person | turns search text into a vector with the same model; draws the 3D map with WebGL |

The Pi is at the centre: the PC and the browsers only ever talk to it, over plain HTTP and JSON.
It never opens a connection itself. The PC's helper *asks* the Pi whether there is work (long
polling), so the PC needs no open port.

Key decisions, in short:

- **Vectors are filed under each file's SHA-1 fingerprint**, not its name, so renames keep them
  and the PC finds photos in its own archive under any name.
- **Vectors are stored as int8** (8.6 MB for 10,818 photos instead of 33 MB as float32), and
  search scores every photo exactly, with no index to maintain.
- **The date comes from the file name** (`YYYYMMDD…`), which the curator sets; EXIF dates in
  scanned or old photos are often wrong.
- **Face fingerprints stay on the PC.** The Pi only knows where each face is and which group
  it belongs to, and it is the authority for names and merges.

## Install

On Raspberry Pi OS **Lite** (Bookworm or newer), copy this folder to the Pi and run:

```bash
cd raspberry-img
sudo ./install.sh --hdmi-1080p
sudo reboot
```

Options: `--user pi` (account it runs as), `--photos /home/pi/photos`, `--port 80`,
`--token SECRET` (require a password-like token for the GUI/API), `--hdmi-1080p` (set HDMI to
1080p at boot; recommended for 4K TVs, see [4K TVs](#4k-tvs)), `--no-watchdog`.

When it finishes it prints the address. Open it from any device on your network:

```
http://<pi-ip>/          e.g. http://192.168.1.50/
http://<hostname>.local/ e.g. http://raspberrypi.local/
```

While there are no photos, the TV shows this address too. Re-run `sudo ./install.sh` after
updating the code; your photos, settings and cache are kept.

For smart search, People and the map, set up the PC tools once: see
[tools/embed/README.md](tools/embed/README.md).

### Updating from a PC in one command

`tools\deploy.ps1` packs the code on a Windows PC, copies it to the Pi and runs the installer
there. It needs, once, an SSH key whose user may run the installer without a sudo password:

1. On the PC: `ssh-keygen -t ed25519 -N "" -f $HOME\.ssh\photoframe_ed25519`, and in
   `$HOME\.ssh\config`:
   ```
   Host frame
       HostName 192.168.1.29
       User cezary
       IdentityFile ~/.ssh/photoframe_ed25519
       IdentitiesOnly yes
   ```
   Windows' SSH refuses a config or key that other accounts can change; if it complains about
   "Bad permissions", restrict both files to your own account.
2. On the Pi, as that user: add the public key to `~/.ssh/authorized_keys`, and allow the
   installer in sudo:
   ```
   echo "cezary ALL=(root) NOPASSWD: /home/cezary/photoframe-src/install.sh" | sudo tee /etc/sudoers.d/photoframe-deploy
   sudo chmod 440 /etc/sudoers.d/photoframe-deploy
   ```
3. Then, from the project folder: `powershell -ExecutionPolicy Bypass -File tools\deploy.ps1`
   (options: `-Target`, `-Options "--user slide --photos /foto --hdmi-1080p"`, `-Url`). It
   prints the version the frame is running when it's back.

The installer runs as root and installs whatever is in `~/photoframe-src`, so anyone with that
key is effectively root on the Pi: keep the key on your own PC. To revoke it, delete
`/etc/sudoers.d/photoframe-deploy` and the key's line in `~/.ssh/authorized_keys`.

## Using it

### Web GUI

The GUI has six tabs: **Frame**, **Search**, **People**, **Map**, **Statistics** and **Health**.

**Frame**
- **Now on TV**: the current photo (tap it for its options), ⏮ previous (goes back through
  what was actually shown), ⏯ pause/resume, ⏭ next.
- **Time per photo**: 5 s to 1 h presets, or type any number of seconds.
- **Order**: *In order* (library order), *Shuffle* (random, every photo once per round) or
  *Varied*, a shuffle that keeps similar photos apart. See [Varied shuffle](#varied-shuffle).
- **Display**: fade or cut transition, fade length, and fit: *Whole photo* (black bars) or
  *Fill screen* (cropped).
- **Upload**: drag photos onto the page or use "choose files". JPEG, PNG, WebP, GIF and BMP.
- **Library**: search by name, filter (all / in slideshow / hidden), scroll to load more. Tap a
  photo to show it on the TV now, hide it from the slideshow, rename it, move it, open the
  original, regenerate its thumbnail or delete it. Drag photos to reorder them. **Select**
  hides, includes or deletes many at once.
- **Filters** opens a panel with photos per year (tap a bar for that year), a from–to range
  (year, optionally with month), a month in any year (e.g. every July), **On this day**
  (today's date in past years) and camera. **Play on TV** plays everything that matches.
- **New photos not processed yet**: on the PC that runs the helper, a notice says how many new
  photos haven't been processed for Search, People and the map, with an **Add them now**
  button. Other devices don't show it.

**Search**: describe a photo in any language and press Enter; the best matches come first. The
same filter panel is here, so "plaża" + Mama + 2005–2010 works. The text is optional: with only
filters and/or a person (e.g. On this day + Mama) it lists those photos. **Play on TV** plays
the results until you press **Back to all photos**, **Show on map** highlights them on the map,
and **More like this** in any photo's options opens the most similar photos here, with the
original shown small for comparison. See [Smart search](#smart-search).

**People**: the faces in your photos, grouped by person. Name each group once, merge groups of
the same person, remove a wrong face, ignore strangers, and **Play on TV** one person's
photos. The photo dialog says who is in a photo. See [People](#people).

**Map**: every photo on one zoomable map where similar photos sit together, as a flat 2D map or
a 3D cloud, filling the page below the tabs (⛶ for full screen). See [Map](#map).

**Statistics**: how often each photo was shown, when it was last shown and how long it was on
screen; shows per day for the last two weeks; recently shown; never-shown photos; and the
**Varied shuffle check**, which shows on real photos how varied the order is.

**Health**: CPU use (the whole Pi, the frame and the busiest programs), temperature, power
supply, Wi-Fi signal, SD card space and writes, memory, uptime, and what the Wi-Fi watchdog has
done. Updates every 5 seconds.

**Keyboard** in the GUI: ← → to change photo and space to pause (on the Map tab the keys move
around the map instead).

### Other ways in

- Copy photos straight into the photo folder (scp, Samba, USB). New and removed files are picked
  up within 30 seconds.
- **On the TV**, a USB keyboard works too: ← → to change photo, space to pause, Esc to quit (the
  service restarts it).
- Scripts can use the [REST API](#rest-api).

## Smart search

Search by what's in a photo with **SigLIP 2** (`google/siglip2-base-patch16-224`), a
multilingual model that puts pictures and text in the same 768-number space. The Pi never runs
the model:

![A search is one text encoding in the browser and one matrix product on the Pi](docs/images/search-flow.svg)

1. **Your PC** computes a vector (768 numbers describing the photo) for each photo and uploads
   it: `tools/embed/embed.py`, see [its README](tools/embed/README.md). It crops the letterbox
   bars first, so the model sees only the photo. About 3 minutes for 10,000 photos on an RTX
   3060. Run it again after adding photos: it only does the new ones.
2. **The browser** (phone or laptop) turns the search text into a vector with the same model,
   lowercased and padded the same way. It downloads the model once per device, about 320 MB
   from Hugging Face, and keeps it in IndexedDB.
3. **The Pi** stores the vectors (8.6 MB for 10,818 photos, as int8) and compares them: one
   matrix product, about 1.7 s for the whole library. It identifies photos by a SHA-1
   fingerprint, computed once per photo in the background, so renaming a photo keeps its vector.

The Pi needs numpy for this (`install.sh` installs `python3-numpy`). numpy is loaded only once
vectors exist, so the frame uses no extra memory until you use the feature.

**Why SigLIP 2 base:** it understands Polish (OpenAI's CLIP learned mostly from English), it is
strong at finding images from text, its text half is small enough for a phone's browser, and
it is Apache-2.0 licensed.

**New photos, one click.** Photos uploaded later have no vector until the PC script runs again.
To add them with one click, leave the helper running on your PC: `tools/embed/frame-helper.cmd`,
which can start at login (see [its README](tools/embed/README.md)). Browsers on that PC then show
an **Add them now** button. The helper checks in with the frame every ~25 s and waits with ~33 MB
of RAM; each run happens in a separate process that frees the model's memory afterwards.

## Varied shuffle

Plain shuffle is random, so runs of similar photos happen: same event, same place, same kind
of scene. **Varied** keeps them apart:

- Each round still shows every photo exactly once; only the order changes.
- For the next photo, the frame takes the next **64** photos of the shuffled round and shows
  the one **least like the last 12 shown**. A candidate is scored by its closest match among
  those 12, newer photos counting more (4% less per step back).
- It uses the vectors from [Smart search](#smart-search). Photos without a vector yet are
  shown now and then, as if they were average.

Cost on a Pi Zero: 64 × 12 comparisons per photo change, about 114 ms, done while the current
photo is on screen, so it doesn't slow the change down. No extra disk writes.

**See it work:** Statistics tab → **Varied shuffle check**. It draws 16 photos as plain shuffle
would and 16 as varied shuffle would, plus what the TV really showed. Under each photo is its
similarity to the previous one, and very similar neighbours are outlined.

## People

Who is in which photo, without tagging 10,000 photos by hand. As with search, the Pi never runs
a neural network:

1. **Your PC** (`tools/embed`, the same script and the same **Add them now** button) finds the
   faces in every photo with OpenCV's **YuNet** and computes a 128-number face fingerprint with
   OpenCV's **SFace**. Both run offline and are Apache-2.0. It then groups faces of the same
   person: a new face joins a named person if it closely matches their faces, and the rest are
   grouped among themselves with Chinese whispers, which doesn't need to know how many people
   there are. About 14 photos/s: ~13 minutes for 10,000 photos the first time, seconds after
   that. **The face fingerprints stay on the PC.**
2. **The Pi** gets, for each face, which photo it's in, where it is and its group, plus a small
   112×112 picture of the face for the People tab: about 1 MB of data and ~4 KB of picture per
   face.
3. **You** name the groups on the **People** tab. Grouping is deliberately strict, so one person
   may come out as several groups (e.g. as a child and as an adult): a split takes one merge to
   fix, a stranger in someone's group is worse. Open one, pick **Same person as… → Merge**.
   Wrong faces go with ✕ on the Faces view, and strangers' groups with **Ignore**. The next run
   respects all of this, and new faces of a named person are added to them automatically.

Only faces that are large enough are used (about 40 px or more at 1080p), so tiny faces in
crowds are skipped. Measured on 300 photos from a family library: 454 faces in 15 groups.

## Map

The map places all photos so that similar ones are close together, computed from the same
vectors as search:

1. **Your PC** (the same **Add them now**) downloads the vectors from the frame (~9 MB) and lays
   them out with **t-SNE**, in 2D and in 3D, on the GPU: about 45 s each for 10,818 photos,
   written in PyTorch with no extra packages. It also stores every photo's 6 nearest
   neighbours. New photos are placed at the weighted average of their 10 nearest neighbours, so
   the map doesn't reshuffle; it's laid out again from scratch when more than 10% are new, or
   with `embed.py --map-rebuild`.
2. **The Pi** stores the layout and makes "atlas" pages: a 64×64 picture of every photo, 256
   per 1024×1024 JPEG, from the existing thumbnails. That's a one-time background job at the
   lowest priority, then a moment per new photo. Measured: 10,818 pictures in ~7 minutes on a
   Pi Zero (CPU ~90% busy meanwhile, 48–49 °C), 43 pages, ~13 MB. The map data is one cached
   response of ~1 MB, served in 0.34 s.
3. **Your browser** downloads the layout and the atlas pages once (they're cached), and draws
   everything with WebGL (three.js, loaded from a CDN): one draw call per atlas page. Zooming,
   rotating and panning don't involve the Pi at all. Only when you zoom far into the 2D map does
   it load the real thumbnails of the few photos on screen.

Using it: **Size** scales the pictures from tiny dots to big tiles. Tap a photo for lines to its
6 nearest neighbours, **Next neighbour →** to hop along them, **Open** or **Show on TV**. **Find
the TV's photo** jumps to what's on the TV, and **Show on map** on the Search tab highlights
search results. While the frame is still making the small pictures, the bottom line counts them.

On a computer the keyboard moves you too: hold **WASD** or the **arrows** (in 3D you fly forward
and sideways), **Q/E** zoom in 2D and turn in 3D, **R/F** go up and down in 3D, **Shift** is 3×
faster and **Esc** closes the photo card.

`tools/embed/video.py` renders a flight through the 3D map as an MP4 on the PC, optionally
highlighting the matches for a search (`--query "plaża o zachodzie"`). See
[tools/embed/README.md](tools/embed/README.md#map-video-mp4).

## Dates and cameras

- **Dates** come from the file names: `YYYYMMDD` at the start, e.g. `20120708.0.0052min.jpg`.
  A month or day of `00` means unknown: `20230000…` counts as "some time in 2023" for year
  ranges, but not for "On this day". Nothing is read from the files for this.
- **Camera and hour taken** come from each photo's EXIF. The frame reads only the start of each
  file (~128 KB), once per photo, in the background at the lowest priority, and keeps the result
  per fingerprint in `meta/exif.json` (~60 bytes per photo). New uploads are read a few seconds
  after they arrive. The photo dialog shows the camera; the date isn't shown, because the
  photos are stamped already.

Filtering checks a small table in memory (date and camera per photo), so it takes milliseconds
even with 10,000+ photos.

## REST API

**Full reference for script authors: [API.md](API.md)**, including a ready-made sync script in
[`examples/upload_folder.py`](examples/upload_folder.py). **Interactive docs:** open
`http://<pi-ip>/docs` (or the **API** button in the GUI) to try every endpoint from the browser;
the OpenAPI description is at `/openapi.json`. The GUI uses nothing but this API.

All endpoints are under `/api`. Responses are JSON. Photo names are file names and must be
URL-encoded (`my photo.jpg` becomes `my%20photo.jpg`). Errors come back as `{"error": "..."}`.

| Method & path | What it does |
|---|---|
| `GET /api/status` | current photo, paused, seconds to the next change, position, counts |
| `POST /api/control/{next\|prev\|pause\|resume\|toggle}` | slideshow control |
| `GET /api/settings` / `PATCH /api/settings` | `interval` (s, 2–86400), `shuffle`, `varied`, `transition` (`fade`/`none`), `fade_ms`, `fit` (`contain`/`cover`), `paused` |
| `GET /api/photos?offset=0&limit=100&q=&filter=all\|enabled\|hidden` | one page of photos (limit up to 500) and the `total`; also date, camera and person filters |
| `POST /api/photos?name=x.jpg` | upload, with the file as the raw request body. Add `&overwrite=1` to replace a file with the same name |
| `POST /api/photos` (multipart) | upload one or more files as form data |
| `GET /api/photos/{name}` | one photo's details |
| `PATCH /api/photos/{name}` | `{"enabled": false}`, `{"name": "new.jpg"}`, `{"position": 1}` |
| `DELETE /api/photos/{name}` | delete the file |
| `POST /api/photos/{name}/show` | show this photo on the TV now |
| `GET /api/photos/{name}/file` / `.../thumb` | the original file / its thumbnail (`POST .../thumb` remakes it) |
| `POST /api/photos/bulk` | `{"action": "delete\|enable\|disable", "names": [...]}` |
| `PUT /api/order` | `{"names": [...]}`: these photos go first, in this order |
| `POST /api/rescan` | re-read the photo folder now |
| `POST /api/search`, `GET /api/photos/{name}/similar` | search with a text vector / similar photos |
| `PUT /api/playlist` / `DELETE /api/playlist` | play only these photos / back to all |
| `GET /api/people…`, `GET /api/map…`, `GET /api/meta` | People, the map, dates and cameras |
| `GET\|PUT\|DELETE /api/vectors`, `GET /api/vectors/missing` | the vector store, used by `tools/embed` |
| `GET /api/health`, `GET /api/stats…` | the Health and Statistics tabs |

Examples:

```bash
PI=http://192.168.1.50
curl -X POST --data-binary @beach.jpg "$PI/api/photos?name=beach.jpg"
curl -F "a=@one.jpg" -F "b=@two.jpg" $PI/api/photos
curl -X POST $PI/api/control/prev
curl -X PATCH -d '{"interval": 30, "shuffle": true}' $PI/api/settings
curl -X DELETE "$PI/api/photos/beach.jpg"
```

With `--token`, add `-H "Authorization: Bearer SECRET"` (or `?token=SECRET`). The GUI asks for
the token once and remembers it.

## Network access

The GUI and API answer **only devices on your local network** (192.168.x.x, 10.x.x.x,
172.16–31.x.x, localhost, IPv6 local addresses). Requests from other addresses get `403`. Do not
forward the port on your router. To allow another range, for example a Tailscale VPN, set it in
the service file: `Environment=PHOTOFRAME_ALLOW=100.64.0.0/10`. `any` turns the check off.

Nothing is sent outside your home: the models are downloaded once from Hugging Face, and the GUI
loads Transformers.js and three.js from a CDN when Search and the Map are first used.

## Project layout

```
install.sh, hide-console.sh   Pi installer (apt packages, systemd services, HDMI 1080p)
photoframe/                   the Pi application: python3 -m photoframe
  __main__.py                 starts and wires everything
  display.py                  pygame on KMS/DRM, /dev/fb0 or headless
  player.py                   the slideshow: order, timing, commands, varied pick
  renderer.py, imaging.py     thumbnails and screen-sized frames, one ahead
  library.py                  the photo folder, uploads, power-cut-safe saves
  settings.py, stats.py       slideshow settings, show statistics
  vectors.py                  fingerprints, vector store, search, varied shuffle
  people.py, meta.py          face groups and names; dates and cameras
  photomap.py                 map layout and atlas pages
  health.py, watchdog.py      Health tab; Wi-Fi watchdog (its own service)
  server.py                   REST API + static files (Python standard library)
  web/index.html              the whole GUI in one file, no build step
  web/openapi.json, docs.html API description and interactive docs
tools/
  deploy.ps1                  update the Pi from a Windows PC in one command
  embed/                      PC tools: embed.py (vectors, helper), faces.py,
                              mapper.py (t-SNE), video.py (map MP4)
examples/upload_folder.py     sync a folder to the frame over the API
```

On the Pi, settings, statistics, caches, vectors, people and the map live in
`~/.local/share/photoframe/` of the service user, apart from the photos, so reinstalling never
touches them.

## 4K TVs

The Pi outputs **1080p** and the TV upscales it. A Pi Zero (like the Pi 1–3 and Zero 2 W) can't
output 4K at all: its HDMI tops out around 1920×1200. 4K photos (3840×2160) are decoded at
exactly half size, which is fast. A Pi 4 or Pi 5 can drive 4K; with `--max-resolution native`
the app then shows 4K photos at full resolution.

There are two layers of protection:
1. The app switches the TV to the best mode up to 1920×1080 when it starts (`--max-resolution`,
   default `1920x1080`; `native` turns this off).
2. `install.sh --hdmi-1080p` adds `video=HDMI-A-1:1920x1080@60` to `/boot/firmware/cmdline.txt`
   (it keeps a backup in `cmdline.txt.photoframe.bak`). This makes the whole boot run at 1080p,
   so it also covers the `fb` fallback. It takes effect after a reboot.

The log reports the mode in use (`journalctl -u photoframe`), and warns if the screen is still
above 1080p.

## Tips for a clean TV picture

The Linux text console shares the screen with the slideshow. So that its cursor and messages
(like the login prompt "My IP address is … login:") never show over the photos, the service runs
`hide-console.sh` as root: it detaches the text console from the screen while the slideshow runs
and gives it back when the slideshow stops (so a keyboard and the TV still work for
troubleshooting after `sudo systemctl stop photoframe`). `--hdmi-1080p` also adds
`vt.global_cursor_default=0` to `cmdline.txt`, so no cursor shows during boot. To also hide the
boot messages, add `quiet` to `/boot/firmware/cmdline.txt` (it is all on one line).

If fades look choppy on your TV, set the transition to **Cut** in the Display settings.

## Wi-Fi watchdog

A separate small service (`photoframe-watchdog`, runs as root) keeps the frame reachable. Every
30 seconds it checks the network (NetworkManager's state plus a ping to the router) and, if it
stays down:

1. after 3 failed checks (~1.5 min) reconnects Wi-Fi,
2. after 8 (~4 min) resets the Wi-Fi chip (reloads its driver),
3. after 20 (~10 min) reboots the Pi.

Safety rules: ping failures only count once a ping to the router has worked since boot (so a
router that ignores pings can't cause reboots); it never reboots within 15 minutes of boot, and
at most once an hour. What it did is shown on the GUI's **Health** tab and in
`journalctl -u photoframe-watchdog`.

Change the numbers in `/etc/default/photoframe-watchdog` (e.g. `WATCHDOG_REBOOT=0` to never
reboot), then `sudo systemctl restart photoframe-watchdog`. Install with `--no-watchdog` to turn
it off.

## Service commands

```bash
journalctl -u photoframe -f          # live log
journalctl -u photoframe-watchdog    # what the Wi-Fi watchdog did
sudo systemctl restart photoframe
sudo systemctl stop photoframe       # frees the screen
sudo nano /etc/systemd/system/photoframe.service   # change options, then:
sudo systemctl daemon-reload && sudo systemctl restart photoframe
```

## Options

All of these can also be set as `PHOTOFRAME_*` environment variables in the service file.

| Option | Default | |
|---|---|---|
| `--photos` | `~/photos` | photo folder |
| `--data` | `~/.local/share/photoframe` | settings, order, cache |
| `--port` | 8080 (installer uses 80) | web port |
| `--display` | `auto` | `pygame` (KMS/DRM), `fb` (`/dev/fb0`, no fades), `window` (desktop testing), `none` (headless) |
| `--max-resolution` | `1920x1080` | highest screen mode to use; `native` = keep the TV's mode |
| `--token` | none | require a token for the API |
| `--allow` | none | extra networks allowed besides the local network |
| `--display-cache` | 300 | screen-sized images kept on disk (~300–500 KB each) |
| `--rescan` | 30 | seconds between photo-folder checks; 0 = off |
| `--max-upload-mb` | 60 | maximum upload size |

## Performance on a Pi Zero

Measured on a Raspberry Pi Zero (single core, 512 MB of which 426 MB usable) driving a 4K TV at
1080p, over Wi-Fi, with the slideshow running. Pi numbers come from `/api/health`, sampled every
30 seconds.

### At a glance (10,818 photos)

| | |
|---|---|
| Smart search, whole library | ~1.7 s on the Pi |
| Varied shuffle pick | ~114 ms, while the current photo shows |
| App memory with vectors, people and the map | ~135–152 MB |
| First fingerprint pass (~4 GB) | ~5 minutes, in the background |
| Map atlas pages | ~7 minutes once, at the lowest priority |
| PC: vectors / faces / map layout | ~3 min / ~13 min / ~45 s per layout |

### Slideshow (v1.2.0, 6,648 photos, 12-minute run)

| | |
|---|---|
| Preparing a 3840×2160 photo for the screen | ~0.45–0.75 s, in the background while the previous photo shows. Occasionally 1–2 s when a web request arrives at the same time |
| Photos taking the fast path (no resizing, framing or re-encoding) | 25 of 25 |
| CPU load, 1-minute average | 0.26 on average (0.05–0.65) |
| CPU temperature | 42–44 °C, no heatsink |
| SD card writes | ~12 MB/day, mostly statistics. Version 1.1 wrote an estimated ~1.5 GB/day of re-encoded copies |
| App memory | ~110 MB. About 18 MB of it keeps the last 6 photos in RAM, so ⏮ is instant |

The web GUI costs about 2% CPU while the Frame tab is open and about 10% while the Health tab is
open (it refreshes every 5 s). Nothing when it's closed.

### Smart search (v1.3.0, 10,818 photos with vectors)

The script ran 4 minutes idle, 38 searches, 40 searches back to back, then 3 minutes idle. Times
are as seen by the client; a basic request takes ~35 ms there and back.

| | |
|---|---|
| Text search (after the 768 numbers arrive) | **1.8 s** median (1.6–3.9 s) |
| More like this | **1.7 s** median (1.6–3.3 s) |
| Scrolling to the next 60 results | 1.9 s (every page redoes the comparison) |
| Text encoding in the browser | ~0.2 s on a laptop. A phone takes longer; the 0.5–1 s estimate wasn't measured |
| Vector store | 8.6 MB on disk and in RAM |
| App memory | 135 MB idle (110 MB in 1.2.0 with 6,648 photos), 139 MB peak while searching, back to 136 MB after |
| Free memory | 190–200 MB throughout |
| CPU load | idle 0.36. After 40 searches back to back: 1.4 and 48 °C. Back to 0.2 and 42 °C within 3 minutes |
| Slideshow during a burst of searches | photo preparation slowed from ~0.45 s to ~4 s (shared CPU). No photo change was seen to be late, since each photo has the whole interval to get ready. A fade that happens at the same moment as a search may stutter briefly |

Each search keeps the CPU busy for about 1.7 s. Computing the vectors on an RTX 3060 PC
(`tools/embed`) ran at about 50–90 photos/s, limited by reading the 4K JPEGs from disk (the GPU
alone manages ~130 photos/s), so a 10,000-photo library takes about 3 minutes.

### Varied shuffle and People (v1.5, 10,820 photos, 14,137 faces)

| | |
|---|---|
| Varied shuffle: picking the next photo | 114 ms on average, once per photo change, while the current photo shows |
| People list / a page of a person's photos / their faces | 0.11 s / 0.32 s / 0.17 s |
| A face picture | 0.05 s |
| App memory with vectors and people loaded | ~152 MB, 200–215 MB still free |
| Face data on the SD card | `people.json` ~1.5 MB, face pictures ~47 MB |
| PC: finding faces | ~14 photos/s (decoding 4K photos is the bottleneck): 10,518 photos in 12½ minutes, 13,681 faces |
| PC: the helper while waiting | ~33 MB of RAM, no GPU. During a run the models load in a separate process (~0.9 GB), freed afterwards |

The Health tab shows CPU use since the last refresh: the whole Pi, the photo frame, and the
busiest programs. Measured after installing 1.5.1, slideshow running with varied shuffle and the
GUI in use: load 0.25–0.6, the frame at 3–43% CPU (photo changes, page requests), every other
program under 3%.

### How it scales

Search scores every photo, so its time grows with the library: roughly 4 s at 25,000 photos and
8 s at 50,000 on a Pi Zero (estimated from the measurement above). Varied shuffle does not grow
(always 64 × 12 comparisons). A Pi 4 or 5 has four cores with SIMD that numpy uses, so the same
code would search much faster there (not measured).

Possible speed-ups, not done: remember the last search's scores so scrolling is instant;
precompute which vector belongs to which photo; keep the vectors pre-converted to decimals (+33
MB of RAM). Together they could bring a search well under 1 second.

## Troubleshooting

- **A thumbnail looks broken**: open the photo and press **Regenerate thumbnail**. The frame also
  checks every thumbnail once per start and remakes empty or cut-off ones by itself.
- **Power cuts**: settings, statistics, vectors, People, the map and uploaded photos are written
  so a power cut leaves either the old or the new version, never an empty file.
- **Black screen / "Display backend failed" in the log**: make sure no desktop is running (use
  Raspberry Pi OS Lite) and the user is in the `video` and `render` groups (the installer does
  this; reboot once after installing). If needed, force the framebuffer:
  `Environment=PHOTOFRAME_DISPLAY_MODE=fb`.
- **First start with thousands of photos**: thumbnails for the GUI are made in the background at
  low priority (roughly half a second per photo on a Zero). The slideshow runs during this.
- **The Add them now button doesn't appear**: it shows only in browsers on the PC where the
  helper runs, and only while the helper is running (`tools/embed/.cache/helper.log`).
- **Develop on a PC**: `pip install -r requirements.txt`, then
  `python -m photoframe --display window --photos ./photos`.
