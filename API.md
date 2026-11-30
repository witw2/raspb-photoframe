# Photo Frame REST API

The REST API of the Raspberry Pi photo frame, written for anyone writing scripts
against it. For example, a script that automatically uploads new photos.

**Try it in the browser:** `http://<frame-ip>/docs` is an interactive page (Swagger UI) where
every endpoint has a **Try it out** button, including uploading a file. It shows the real response and a
ready-to-copy `curl` command. Careful: it acts on the real frame. The machine-readable description is
at `http://<frame-ip>/openapi.json` (OpenAPI 3.0): import it into Postman or Insomnia, or generate
a client from it. (The docs page loads its viewer from a CDN, so the browser's device needs internet.)

There's a ready-to-use sync script in [`examples/upload_folder.py`](examples/upload_folder.py)
(Python 3.8+, standard library only). If all you need is "keep this folder uploaded",
run it and skip the rest.

```bash
python3 upload_folder.py ~/Pictures/frame --host 192.168.1.29             # once
python3 upload_folder.py ~/Pictures/frame --host 192.168.1.29 --watch 300 # keep syncing
```

---

## Basics

| | |
|---|---|
| **Base URL** | `http://<frame-ip>/api`, for example `http://192.168.1.29/api` (port 80) |
| **Format** | JSON in and out (`Content-Type: application/json`), except file uploads and downloads |
| **Who can call it** | Only devices on the **local network** (192.168.x.x, 10.x.x.x, 172.16–31.x.x, localhost). Anything else gets `403`. |
| **Authentication** | None by default. If the frame was set up with a token, send `Authorization: Bearer <token>` (or add `?token=<token>` to the URL). Without it you get `401`. |
| **CORS** | `Access-Control-Allow-Origin: *`, so browser scripts can call it too |

> **Use the IP address, not `raspberry.local`.** `.local` names are resolved by
> multicast DNS, which fails intermittently on many networks (in testing,
> 50% of lookups failed from a Windows PC). Each failed lookup looks like a
> connection error to your script.

### Photo names

Photos are identified by their **file name** (e.g. `IMG_0042.jpg`). Names are
case-sensitive and unique. There are no subfolders.

**Always percent-encode names** when they appear in a URL, both in the path and in
`?name=`. Encode everything except letters, digits and `-_.~`:

| Name | In a URL |
|---|---|
| `IMG_0042.jpg` | `IMG_0042.jpg` |
| `beach day.jpg` | `beach%20day.jpg` |
| `mom+dad.jpg` | `mom%2Bdad.jpg` (a raw `+` in `?name=` would become a space!) |
| `łódź.jpg` | `%C5%82%C3%B3d%C5%BA.jpg` |

Python: `urllib.parse.quote(name, safe="")`. JavaScript: `encodeURIComponent(name)`. curl: `--data-urlencode` or encode by hand.

### Errors

Every error is JSON with a human-readable message:

```json
{"error": "No such photo: IMG_9999.jpg"}
```

| Status | Meaning |
|---|---|
| `400` | Bad request: invalid JSON, bad parameter, or the file is not a readable image |
| `401` | Token required or wrong (only if the frame uses a token) |
| `403` | Your device is not on the local network |
| `404` | No such photo / no such endpoint |
| `405` | Endpoint exists, but not with this HTTP method |
| `409` | Rename target name is already taken |
| `411` | Upload without a `Content-Length` header |
| `413` | Upload larger than the limit (default 60 MB; see `max_upload_mb` in `/api/status`) |
| `415` | Unsupported file type |
| `500` | Bug on the frame; worth reporting |

**Connection errors** (refused, reset, timeout) happen while the frame restarts or
reboots, or on bad Wi-Fi. Retry them; see [Writing a reliable upload script](#writing-a-reliable-upload-script).

---

## The photo object

Returned by most photo endpoints:

```json
{
  "name": "IMG_0042.jpg",
  "enabled": true,
  "size": 214332,
  "added": 1795866051.16,
  "modified": 1795866050.98,
  "position": 12,
  "shown": 7,
  "last_shown": 1795972978.17,
  "seconds_shown": 210,
  "url": "/api/photos/IMG_0042.jpg/file",
  "thumb": "/api/photos/IMG_0042.jpg/thumb?v=1795866050"
}
```

| Field | Meaning |
|---|---|
| `name` | File name: the photo's ID |
| `enabled` | `true` = in the slideshow; `false` = hidden (still stored, just not shown) |
| `size` | File size in bytes. Compare it with your local file to see if it is the same photo. |
| `added` | When the frame first saw it (Unix time, seconds) |
| `modified` | File modification time on the frame (Unix time) |
| `position` | Place in the slideshow order, 1 = first |
| `shown` | How many times it has been on the TV (see [Statistics](#statistics--health)) |
| `last_shown` | When it was last on the TV (Unix time), `null` if never |
| `seconds_shown` | Total time on screen, in seconds |
| `url` | Download the original file (relative to the frame's address) |
| `thumb` | Small preview JPEG (~360 px), cached forever by browsers thanks to `?v=` |

---

## Uploading

### `POST /api/photos?name=<name>`: upload one file (recommended)

Send the raw file bytes as the request body. `Content-Length` is required (every
HTTP library sets it). `Content-Type` is ignored.

```bash
curl -X POST --data-binary @IMG_0042.jpg "http://192.168.1.29/api/photos?name=IMG_0042.jpg"
```

Response `201 Created`:

```json
{"uploaded": [ { "name": "IMG_0042.jpg", "enabled": true, "size": 214332, "...": "..." } ]}
```

**Read `uploaded[0].name` from the response.** It is the name the photo was actually
stored under, which can differ from what you sent:

| Situation | Stored as |
|---|---|
| Name already exists (default) | **`IMG_0042-1.jpg`**: a new copy, the existing photo is kept |
| Name already exists, with `&overwrite=1` | `IMG_0042.jpg`: the existing photo is **replaced** (it keeps its position and enabled state) |
| Extension in capitals: `IMG_0042.JPG` | `IMG_0042.jpg` (extension lowercased) |
| Contains `< > : " \| ? *`, control characters or a path | those characters and any path removed: `a/b/c:d.jpg` becomes `cd.jpg` |
| Starts with dots, ends with dots or spaces | trimmed |
| Stem longer than 150 characters | cut to 150 |

So uploading the same file twice gives you two copies. A sync script must **check first** (see below) or use `overwrite=1`.

| Parameter | |
|---|---|
| `name` (required) | File name to store it under. Alternatively send an `X-Filename` header (percent-encoded). |
| `overwrite=1` | Replace an existing photo with the same name instead of creating `-1` |

Accepted types: **JPEG, PNG, WebP, GIF, BMP** (`.jpg .jpeg .png .webp .gif .bmp`).
HEIC/HEIF (iPhone default) is **not** accepted; convert to JPEG first.
The frame checks that the file really is a readable image (`400` if not) and
fixes rotation from EXIF data automatically. New photos are enabled and go to the
end of the slideshow order.

### `POST /api/photos`: multipart form upload

For HTML forms or `curl -F`. One or more files, each with a file name:

```bash
curl -F "a=@one.jpg" -F "b=@two.jpg" http://192.168.1.29/api/photos
```

Same response, with one entry per file. **Caveat:** if one file in the batch fails, the
whole request returns an error, but the files before it **were already saved**. For
scripts, prefer one file per request.

---

## Reading the library

### `GET /api/photos`: list photos (paged)

| Parameter | Default | |
|---|---|---|
| `offset` | `0` | Skip this many |
| `limit` | `100` | Page size, max `500` |
| `q` | | Only names containing this text (case-insensitive) |
| `filter` | `all` | `all`, `enabled` (in the slideshow) or `hidden` |

```bash
curl "http://192.168.1.29/api/photos?limit=2"
```

```json
{
  "version": 74,
  "total": 85,
  "offset": 0,
  "limit": 2,
  "photos": [ { "name": "20260707.0.0061min.jpg", "position": 1, "...": "..." },
              { "name": "20260707.0.0062min.jpg", "position": 2, "...": "..." } ]
}
```

Photos come in slideshow order. To get everything, repeat with `offset += limit`
until `offset >= total`. `version` increases whenever the library changes; see
[`GET /api/status`](#get-apistatus-whats-on-screen-and-library-summary) for a cheap way to watch it.

### `GET /api/photos/{name}`: one photo

Returns the photo object, or `404` if there is no such photo. **This is how a script
checks whether a photo is already on the frame.** `HEAD` works too: same status code,
no body.

```bash
curl "http://192.168.1.29/api/photos/IMG_0042.jpg"
```

### `GET /api/photos/{name}/file`: download the original

Exactly the bytes that were uploaded. Has an `ETag` header, so `If-None-Match`
gives you a `304` when nothing changed.

### `GET /api/photos/{name}/thumb`: thumbnail

A small JPEG with the short side ~360 px. On the first request for a new photo the
frame may need about a second to make it.

---

## Changing photos

### `PATCH /api/photos/{name}`: hide/show, move, rename

Send any combination of:

```json
{"enabled": false, "position": 1, "name": "new name.jpg"}
```

| Field | |
|---|---|
| `enabled` | `true`/`false` (must be a JSON boolean): include in or hide from the slideshow |
| `position` | Integer: move to this place in the order (1 = first; larger than the count = last) |
| `name` | Rename. Cleaned like upload names; `409` if the name is taken. Afterwards, use the new name in URLs. |

Returns the updated photo object.

```bash
curl -X PATCH -d '{"enabled": false}' "http://192.168.1.29/api/photos/IMG_0042.jpg"
```

### `DELETE /api/photos/{name}`: delete

Deletes the file from the frame. **Permanent**: there is no trash. If you only want
it out of the slideshow, use `PATCH` with `{"enabled": false}` instead.

```bash
curl -X DELETE "http://192.168.1.29/api/photos/IMG_0042.jpg"
# {"deleted": "IMG_0042.jpg"}
```

### `POST /api/photos/bulk`: many at once

```json
{"action": "delete", "names": ["a.jpg", "b.jpg"]}
```

`action` is `delete`, `enable` or `disable`. All names are checked first: if any one
doesn't exist you get `404` and **nothing** is changed. Response:
`{"action": "delete", "affected": 2}`.

### `PUT /api/order`: reorder

```json
{"names": ["first.jpg", "second.jpg"]}
```

The listed photos move to the front in this order; all others keep their relative
order after them. Returns `{"order": [ ...all names... ]}`.

### `POST /api/rescan`: pick up files copied in directly

The frame watches its photo folder and notices files added or removed by other
means (scp, Samba, USB) within 30 seconds. Call this to do it immediately.
Response: `{"changed": true, "count": 86}`.

---

## Slideshow

### `GET /api/status`: what's on screen and library summary

```json
{
  "current": "20261115.1.0006min.jpg",
  "current_thumb": "/api/photos/20261115.1.0006min.jpg/thumb?v=1795863831",
  "shown_at": 1795866051.16,
  "next_in": 26.2,
  "paused": false,
  "interval": 30,
  "shuffle": true,
  "position": 78,
  "playlist_count": 85,
  "photo_count": 85,
  "can_go_back": true,
  "library_version": 74,
  "max_upload_mb": 60,
  "screen": [1920, 1080],
  "display": "fb"
}
```

| Field | |
|---|---|
| `current` | Name of the photo on the TV (`null` if nothing is shown) |
| `next_in` | Seconds until the next photo (`null` when paused) |
| `position` / `playlist_count` | Place of the current photo among the enabled ones |
| `photo_count` | All photos, including hidden ones |
| `library_version` | Changes whenever photos are added, removed, renamed, hidden or reordered. Poll this cheap endpoint and only re-list photos when it changes. |
| `max_upload_mb` | Largest accepted upload |

### `POST /api/control/{action}`: remote control

`action` is one of `next`, `prev` (goes back through what was actually shown),
`pause`, `resume`, `toggle`. Returns `{"ok": true, "action": "next"}` immediately;
the TV changes a moment later.

```bash
curl -X POST http://192.168.1.29/api/control/next
```

### `POST /api/photos/{name}/show`: show a photo now

Shows that photo on the TV immediately; the slideshow continues from there.
Returns `{"ok": true, "showing": "IMG_0042.jpg"}`.

### `GET /api/settings`, `PATCH /api/settings`

```bash
curl -X PATCH -d '{"interval": 60, "shuffle": true}' http://192.168.1.29/api/settings
```

Send only the settings you want to change; the response is all settings. Settings are
saved and survive restarts. Types are strict (`true`, not `"true"`).

| Setting | Values | |
|---|---|---|
| `interval` | number, 2–86400 | Seconds per photo |
| `shuffle` | `true`/`false` | Random order (every photo once per round) |
| `varied` | `true`/`false` | Varied shuffle: random rounds, but the next photo is the one least like the last 12 shown (needs vectors). Takes priority over `shuffle`. The GUI sets `{"shuffle": true, "varied": true}` |
| `transition` | `"fade"` / `"none"` | Fade only works on the fast display mode; this frame uses cuts |
| `fade_ms` | 0–5000 | Fade length |
| `fit` | `"contain"` / `"cover"` | Whole photo with black bars / fill the screen and crop |
| `paused` | `true`/`false` | Same as `control/pause` and `control/resume` |

### `GET /api`

Lists the endpoints. Handy to check that the frame is reachable.

---

## Statistics & health

The GUI's **Statistics** and **Health** tabs are built on these endpoints.

### `GET /api/stats`: summary

```json
{
  "since": 1795972978.2,
  "total_shows": 18342,
  "total_seconds": 550260,
  "photo_count": 850,
  "photos_shown": 846,
  "never_shown": 4,
  "enabled_never_shown": 1,
  "average_shows": 21.58,
  "max_shows": 39,
  "daily": [ {"date": "2026-11-16", "shows": 1150}, "...", {"date": "2026-11-29", "shows": 640} ],
  "recent": [ {"name": "beach.jpg", "at": 1795972978.2, "thumb": "/api/photos/beach.jpg/thumb?v=1795866050"} ]
}
```

`daily` covers the last 14 days, oldest first; change that with `?days=` (1–60). `recent` is the last
12 photos shown, newest first. `enabled_never_shown` counts photos in the slideshow that
haven't come up yet. Counting starts when the frame is installed, or at the last reset.

### `GET /api/stats/photos`: per-photo statistics

Photo objects (with `shown`, `last_shown`, `seconds_shown`), sorted and paged.

| Parameter | Default | |
|---|---|---|
| `sort` | `most` | `most`, `least` (shown), `recent` (last shown first), `longest` (on screen), `never` (only never-shown photos) |
| `q` | | Only names containing this text |
| `offset` / `limit` | `0` / `50` | Paging, `limit` max 500 |

Response: `{"total": 850, "offset": 0, "limit": 50, "sort": "most", "photos": [ ... ]}`.

### `POST /api/stats/reset`

Starts counting from zero. Photos are not touched. Returns `{"ok": true, "since": ...}`.

> Counts are kept in memory and saved every 15 minutes and when the frame stops,
> to spare the SD card. A power cut can lose the last few minutes of counts.

### `GET /api/health`: system health

Every value is best-effort: anything that can't be read is `null`.

```json
{
  "system": {
    "model": "Raspberry Pi Zero W Rev 1.1", "os": "Raspbian GNU/Linux 13 (trixie)",
    "uptime_s": 183400, "load": [0.86, 0.74, 0.69], "cpu_temp_c": 52.1,
    "memory_total_mb": 434, "memory_available_mb": 182,
    "power": {"raw": "0x0", "under_voltage_now": false, "under_voltage_since_boot": false,
              "throttled_now": false, "throttled_since_boot": false, "...": "..."}
  },
  "wifi": {"interface": "wlan0", "ssid": "MyWifi", "signal_dbm": -61, "quality_pct": 70,
           "ip": "192.168.1.29", "connected": true},
  "storage": {"photos": {"path": "/foto", "total_mb": 14800, "free_mb": 9910, "used_pct": 33.0},
              "library_mb": 174.2, "photo_count": 850,
              "sd_writes": {"device": "mmcblk0", "since_boot_mb": 210.4, "per_day_since_boot_mb": 96,
                            "since_app_start_mb": 3.1, "per_day_since_app_start_mb": 41},
              "display_cache": {"files": 0, "mb": 0}, "thumbnails": {"files": 850, "mb": 19.6}},
  "app": {"version": "1.2.0", "uptime_s": 7200, "memory_mb": 61.3, "display": "fb", "screen": [1920, 1080],
          "preparation": {"fast": {"count": 240, "avg_ms": 410, "last_ms": 395},
                          "full": {"count": 0, "avg_ms": null, "last_ms": null},
                          "disk": {"count": 0, "avg_ms": null, "last_ms": null},
                          "memory_hits": 12, "memory_slots": 6,
                          "disk_cache_enabled": false, "disk_cache_max": 300}},
  "watchdog": {"state": "ok", "failed_checks": 0, "reconnects_since_boot": 1, "resets_since_boot": 0,
               "last_action": "reconnect", "last_action_at": 1795962178.0, "events": [ ... ], "...": "..."}
}
```

- `power` decodes the Pi firmware's `get_throttled` flags. `under_voltage_now: true`
  means the power supply is too weak *right now*; the `_since_boot` flags mean it
  happened at some point since the last boot.
- `signal_dbm`: around −30 to −67 is good, −67 to −75 fair, below −75 weak.
- `sd_writes` counts everything written to the SD card by all programs, from the kernel's
  disk counters. `per_day_since_app_start_mb` appears 10 minutes after the slideshow starts.
- `preparation` shows how photos were prepared for the TV: `fast` = ready-made photos
  decoded straight to screen size, `full` = rotated/scaled/framed, `disk` = loaded from a
  saved copy, `memory_hits` = shown instantly from RAM (e.g. ⏮).
- `watchdog` is `null` when the Wi-Fi watchdog isn't running. `state` is one of
  `ok`, `failing`, `recovering`, `waiting` (wants to reboot but its safety rules
  say not yet), `unknown`, `starting`. `events` lists its last 10 actions, newest first.

---

## Search & similar photos

Search works with image vectors (embeddings) from the **SigLIP 2** model
(`google/siglip2-base-patch16-224`, 768 numbers per photo). The Pi never runs the model:
- Photo vectors are computed on a PC by [`tools/embed/embed.py`](tools/embed/README.md) and uploaded.
- Search text is turned into a vector by the client. The web GUI does this in the browser.
- The Pi only stores vectors and compares them.

Vectors belong to a file's **SHA-1 fingerprint**, not its name, so renaming a photo keeps its
vector. The Pi computes fingerprints itself in the background.
Scores are cosine similarities. Only compare them within one search: a "good" score
differs from query to query, so sort by score instead of using a fixed threshold.

### `GET /api/photos/{name}/similar`: photos most like this one

Query: `offset`, `limit` (default 60, max 500), `filter` (`all|enabled|hidden`), `min_score`.
The photo itself is left out. Answers `409` if the photo has no vector yet.

```bash
curl "http://192.168.1.29/api/photos/IMG_0042.jpg/similar?limit=5"
# {"version": 12, "total": 6647, "offset": 0, "limit": 5, "model": "google/siglip2-base-patch16-224",
#  "photos": [{"name": "IMG_0043.jpg", ..., "score": 0.9412}, ...]}
```

### `POST /api/search`: search with a text vector

Body: `{"vector": [768 numbers], "model": "google/siglip2-base-patch16-224", "limit": 60,
"offset": 0, "filter": "all"}`. The answer has the same shape as `similar`.

To make the vector yourself (Python, `transformers`), use the same model and preparation as the GUI:

```python
inputs = processor(text=[text.lower()], padding="max_length", max_length=64, return_tensors="pt")
v = model.get_text_features(**inputs)        # then L2-normalize
```

`python tools/embed/embed.py --pi http://192.168.1.29 --query "pies na śniegu"` does exactly this
and prints the best matches. The model is multilingual, so queries can be in Polish.

### `PUT /api/playlist`: play only these photos

Body: `{"names": [...], "label": "snow"}`. Starts on the TV with the first photo and lasts until
`DELETE /api/playlist` or a restart. Shuffle, interval and ⏮/⏭ work as usual within the
selection, and hidden photos are skipped. `GET /api/status` shows it as
`"selection": {"label": "snow", "count": 50}`, or `null` when all photos play.

### `GET /api/varied/check?count=16`: how varied is varied shuffle?

Draws `count` photos (4–40) as plain shuffle would and as varied shuffle would, using the same
rules as the player, and includes the photos recently shown on the TV. For each photo,
`prev` is its similarity to the photo before it and `closest` its highest similarity to the
12 before it. Each sequence also has its averages, and `typical_pair` is the average
similarity of two random photos, for scale. Shown on the Statistics tab.

### Photos not searchable yet, and the PC helper

`GET /api/status` includes `"search": {"photos", "searchable", "unsearchable", "has_vectors",
"fingerprinting", "helper": {"online", "here", "state", "done", "total", "message", "requested"}}`.
`here` is true when the browser asking is on the computer that runs the helper.

| | |
|---|---|
| `POST /api/vectors/run` | ask the helper to add the missing vectors now (`409` if it isn't running) |
| `POST /api/vectors/helper?wait=25` | used by `embed.py --helper`: reports `{"state", "done", "total", "message"}`, waits up to `wait` s, answers `{"run": true}` when the button was pressed |

### People

Faces are found and grouped on a PC (`tools/embed`); the frame stores the result and your edits.

| | |
|---|---|
| `GET /api/people` (`?ignored=1` to include ignored) | `{"people": [{"id", "name", "ignored", "photos", "faces", "cover"}], "summary": {...}}`, named first |
| `GET /api/people/{id}` / `PATCH` | one person; `{"name": "Mama"}` or `{"ignored": true}` |
| `POST /api/people/{id}/merge` | `{"into": "<id>"}`: same person; the faces move over |
| `GET /api/people/{id}/photos?offset=&limit=` | that person's photos (photo objects). `&names=1` adds all names, for `PUT /api/playlist` |
| `GET /api/people/{id}/faces?offset=&limit=` | their faces, clearest first: `{"id", "photo", "crop"}` |
| `GET /api/people/faces/{face}` | the face picture (JPEG) |
| `DELETE /api/people/faces/{face}` | "not this person": removes the face from its group for good |

`GET /api/photos/{name}` includes `"people": [{"id", "name"}]`, and search accepts
`"person": "<id>"` (`&person=` for `similar`). `GET /api/status` has
`search.people = {"people", "named", "faces", "todo"}`.

Used by the PC tool: `GET /api/people/todo`, `GET /api/people/export`, `POST /api/people/import`,
`PUT /api/people/crops`.

### Dates, camera and time of day

These filters work on `GET /api/photos`, `POST /api/search` (as body fields), `GET
/api/photos/{name}/similar` and `GET /api/people/{id}/photos`, and can be combined:

| Parameter | Example | Meaning |
|---|---|---|
| `from`, `to` | `2005`, `2005-07`, `2005-07-08` | date range from the file name (inclusive) |
| `onthisday` | `1` (today) or `07-08` | same month and day in any year |
| `month` | `7` | that month in any year |
| `camera` | `Canon EOS 350D DIGITAL` | exact camera name, as listed by `/api/meta` |
| `daytime` | `morning`, `afternoon`, `evening`, `night` | hour taken (5–12, 12–17, 17–22, 22–5); API only |
| `person` | `p18736dd122` | only this person's photos (`GET /api/photos` too) |

`GET /api/photos?...&names=1` also returns all matching names (for `PUT /api/playlist`).

`GET /api/meta`: photos per year, cameras with counts, photos per time of day, and how many
photos have had their EXIF read: `{"years": [{"year", "photos"}], "undated", "cameras": [{"name", "photos"}],
"daytimes": [...], "exif": {"read", "photos", "reading"}}`.

`GET /api/photos/{name}` includes `"meta": {"date": {"year", "month", "day"}, "camera", "hour", "daytime"}`.

`POST /api/photos/{name}/thumb` remakes the thumbnail. Thumbnail links carry `&t=` which
changes when a thumbnail is remade, so browsers don't keep a broken copy.

### Map

`GET /api/map`: the whole map in one response (~1 MB for 10,000 photos, cached on the frame):
`names`, `xy` (2 numbers per photo, about −1…1), `xyz` (3 per photo), `slot` (position in
the atlas, −1 = not made yet), `k` and `knn` (k neighbour indices per photo, into `names`),
`missing` (photos with no position yet) and `atlas`: `{"cell": 64, "grid": 16, "page": 1024,
"pages": [links]}`. Slot s is on page s ÷ 256, at column s mod 16, row (s mod 256) ÷ 16.

`GET /api/map/progress`: `{"made", "photos", "pages", "building"}`, cheap, for watching the
atlas being made. `GET /api/map/atlas/{n}.jpg`: an atlas page. Used by the PC tool: `GET /api/vectors/file`
(all vectors), `GET` and `PUT /api/map/layout`.

### Vector store (used by the PC tool)

| | |
|---|---|
| `GET /api/vectors` | `model`, `dim`, `vectors`, `photos`, `fingerprinted`, `fingerprinting`, `with_vector`, `missing`, `search_available` (false without numpy) |
| `GET /api/vectors/missing?limit=1000` | `{"missing": [{"name", "sha1", "size"}], "status": {...}}`: photos with a fingerprint but no vector |
| `PUT /api/vectors?model=...&dim=768` | binary body of records: `SHA-1 (20 bytes) \| scale (float32 LE) \| 768 × int8`, the vector being int8 × scale. Same SHA-1 = replaced. A different model answers `409` unless `&replace=1` |
| `DELETE /api/vectors` | drop all vectors (e.g. before switching models) |

Vectors of deleted photos are dropped the next time vectors are uploaded. Until then they are
kept, so a photo deleted and uploaded again gets its vector back at once.

---

## Writing a reliable upload script

The frame is a Raspberry Pi Zero, a single slow CPU on Wi-Fi. A good script:

1. **Checks before uploading.** `GET /api/photos/{name}`:
   - `404`: upload it.
   - `200` and same `size` as your local file: it's already there, skip.
   - `200` with a different `size`: the photo changed. Upload with `overwrite=1`.

   Do the check with the name the frame will store (lowercase extension, see the
   [cleaning rules](#post-apiphotosname-upload-one-file-recommended)). `stored_name()`
   in the example script does that.
2. **Uploads one file at a time.** Parallel uploads don't make it faster, just slower
   for the slideshow.
3. **Retries connection errors and `5xx`, but not `4xx`.** A `4xx` means the frame
   looked at the file and said no (not an image, too big, wrong type); retrying won't
   help. Wait a few seconds between retries: after a restart the frame needs ~10 s to
   come back, after a reboot ~3 minutes.
4. **Re-checks before each retry.** If the connection dropped *after* the upload
   arrived, the photo is already there; uploading again without `overwrite=1` would
   create `name-1.jpg`.
5. **Converts HEIC to JPEG** first, and doesn't bother sending huge originals. The
   frame shows 1920×1080, so anything bigger is only stored, not seen.

The example script does all of this:

```bash
python3 examples/upload_folder.py ./photos --host 192.168.1.29
```

```
uploaded  beach.jpg
replaced  mom+dad.jpg
error     notes.png  -> error 400: notes.png is not a readable image
done: 1 error, 37 skipped, 1 replaced, 1 uploaded
```

The exit code is `0` if everything is on the frame and `1` if anything failed, so it
works from cron or Task Scheduler.

### Minimal versions

**curl / bash**, upload only what's missing (no retries, so failures are just reported; run it again later to pick them up):

```bash
FRAME=http://192.168.1.29
command -v python3 >/dev/null || { echo "needs python3 (used to URL-encode names)"; exit 1; }
for f in ~/Pictures/frame/*.jpg; do
  name=$(basename "$f")
  enc=$(python3 -c 'import sys,urllib.parse;print(urllib.parse.quote(sys.argv[1],safe=""))' "$name")
  if [ "$(curl -s -o /dev/null -w '%{http_code}' "$FRAME/api/photos/$enc")" = 404 ]; then
    curl -sf -X POST --data-binary @"$f" "$FRAME/api/photos?name=$enc" >/dev/null \
      && echo "uploaded $name" || echo "FAILED $name"
  fi
done
```

**Python** (with `requests`):

```python
import requests, urllib.parse
FRAME = "http://192.168.1.29"
q = lambda name: urllib.parse.quote(name, safe="")

def upload(path, name):
    r = requests.get(f"{FRAME}/api/photos/{q(name)}", timeout=30)
    if r.status_code == 200:
        return r.json()["name"]                         # already there
    with open(path, "rb") as f:
        r = requests.post(f"{FRAME}/api/photos", params={"name": name}, data=f, timeout=120)
    r.raise_for_status()                                # 4xx/5xx -> exception with the frame's message in r.text
    return r.json()["uploaded"][0]["name"]              # the name it was stored under
```

(`requests` encodes `params` correctly by itself.)

**PowerShell:**

```powershell
$frame = "http://192.168.1.29"
Get-ChildItem C:\Photos\Frame -Include *.jpg,*.jpeg,*.png -Recurse | ForEach-Object {
  $file = $_                      # (inside catch {}, $_ is the error, not the file)
  $enc = [uri]::EscapeDataString($file.Name)
  try { Invoke-RestMethod "$frame/api/photos/$enc" | Out-Null }       # exists -> skip
  catch {
    Invoke-RestMethod -Method Post -InFile $file.FullName -ContentType "application/octet-stream" "$frame/api/photos?name=$enc" | Out-Null
    "uploaded $($file.Name)"
  }
}
```

### Alternative: copy files directly

If your script has SSH access to the Pi, it can also copy files straight into the
photo folder (`scp`/`rsync` to `/foto`) and then call `POST /api/rescan`. The frame
picks them up the same way, and `rsync` handles "only what changed" for you.
